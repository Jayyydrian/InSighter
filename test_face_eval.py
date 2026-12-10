import ast
import contextlib
from collections import Counter
import io
import json
import socket
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import face_eval


_FACE_EVAL_ALLOWED_SIDE_EFFECT_CALLS = {
    "Path.mkdir",
    "Path.open",
    "file.write",
    "os.close",
    "os.dup",
    "os.dup2",
    "os.environ.get",
    "os.environ.setdefault",
    "os.open",
    "print",
    "contextlib.redirect_stderr",
    "contextlib.redirect_stdout",
    "logging.disable",
    "warnings.catch_warnings",
    "warnings.simplefilter",
}


def _qualified_call_name(node, aliases):
    if isinstance(node, ast.Attribute):
        prefix = _qualified_call_name(node.value, aliases)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    if isinstance(node, ast.Name):
        return aliases.get(node.id, node.id)
    return ""


def _face_eval_side_effect_violations(source):
    sensitive_modules = {
        "aiohttp",
        "contextlib",
        "ftplib",
        "http",
        "httpx",
        "logging",
        "os",
        "pickle",
        "requests",
        "shutil",
        "smtplib",
        "socket",
        "subprocess",
        "tempfile",
        "urllib",
        "warnings",
        "websocket",
    }
    sensitive_functions = {
        "__import__",
        "close",
        "create_connection",
        "create_server",
        "dump",
        "dup",
        "dup2",
        "eval",
        "exec",
        "getaddrinfo",
        "imwrite",
        "mkdir",
        "mkdtemp",
        "mkstemp",
        "NamedTemporaryFile",
        "open",
        "Popen",
        "print",
        "redirect_stderr",
        "redirect_stdout",
        "remove",
        "rename",
        "replace",
        "rmdir",
        "rmtree",
        "run",
        "socket",
        "socketpair",
        "system",
        "TemporaryDirectory",
        "TemporaryFile",
        "touch",
        "unlink",
        "write",
        "write_bytes",
        "write_text",
    }
    tree = ast.parse(source)
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for imported in node.names:
                aliases[imported.asname or imported.name.split(".")[0]] = (
                    imported.name
                )
        elif isinstance(node, ast.ImportFrom) and node.module:
            for imported in node.names:
                aliases[imported.asname or imported.name] = (
                    f"{node.module}.{imported.name}"
                )

    violations = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _qualified_call_name(node.func, aliases)
        root = name.split(".", 1)[0]
        leaf = name.rsplit(".", 1)[-1]
        if root not in sensitive_modules and leaf not in sensitive_functions:
            continue
        if leaf in {"open", "mkdir"} and root not in {"os", "tempfile"}:
            name = f"Path.{leaf}"
        elif leaf == "write":
            name = "file.write"
        if name not in _FACE_EVAL_ALLOWED_SIDE_EFFECT_CALLS:
            violations.append(f"{node.lineno}:{name}")
    return violations


def _assert_face_eval_side_effects_allowed(source):
    violations = _face_eval_side_effect_violations(source)
    if violations:
        raise AssertionError(
            "Unapproved face evaluator side-effect call(s): "
            + ", ".join(violations)
        )


def _assert_no_canary_leaks(output, canaries):
    leaked = [canary for canary in canaries if canary in output]
    if leaked:
        raise AssertionError("Canary marker leaked into evaluator output.")


class FaceEvaluationAuditTests(unittest.TestCase):
    def test_ast_side_effect_audit_accepts_only_named_allowlist_calls(self):
        source = Path(face_eval.__file__).read_text(encoding="utf-8")
        _assert_face_eval_side_effects_allowed(source)

    def test_ast_side_effect_audit_fails_when_forbidden_call_is_added(self):
        source = Path(face_eval.__file__).read_text(encoding="utf-8")
        mutant = source + "\nimport os\nos.system('forbidden')\n"

        with self.assertRaisesRegex(
            AssertionError,
            r"Unapproved face evaluator side-effect call\(s\): .*os\.system",
        ):
            _assert_face_eval_side_effects_allowed(mutant)

    def test_canary_assertion_rejects_an_injected_leak(self):
        with self.assertRaisesRegex(AssertionError, "Canary marker leaked"):
            _assert_no_canary_leaks(
                "status=complete CANARY_FOLDER_PARTICIPANT_00",
                ["CANARY_FOLDER_PARTICIPANT_"],
            )

    def test_cli_canary_run_changes_only_output_and_sanitizes_all_paths(self):
        import hashlib
        import os
        import random
        import struct
        import zlib

        def png_chunk(kind, data):
            return (
                struct.pack(">I", len(data))
                + kind
                + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
            )

        def generated_png(seed):
            generator = random.Random(seed)
            rows = []
            for _ in range(16):
                rows.append(b"\x00" + bytes(generator.randrange(256) for _ in range(48)))
            header = struct.pack(">IIBBBBB", 16, 16, 8, 2, 0, 0, 0)
            return (
                b"\x89PNG\r\n\x1a\n"
                + png_chunk(b"IHDR", header)
                + png_chunk(b"IDAT", zlib.compress(b"".join(rows)))
                + png_chunk(b"IEND", b"")
            )

        def snapshot(root):
            return {
                path.relative_to(root).as_posix(): hashlib.sha256(
                    path.read_bytes()
                ).hexdigest()
                for path in root.rglob("*")
                if path.is_file() and not path.is_symlink()
            }

        with tempfile.TemporaryDirectory(prefix="face-eval-canary-") as directory:
            root = Path(directory)
            data = root / "synthetic-data"
            workdir = root / "cwd"
            temporary = root / "temp"
            profile = root / "profile"
            for folder in (data, workdir, temporary, profile):
                folder.mkdir()
            (profile / "AppData" / "Local").mkdir(parents=True)
            (profile / "AppData" / "Roaming").mkdir(parents=True)

            sessions = {}
            groups = {}
            canaries = [
                "CANARY_FOLDER_PARTICIPANT_",
                "CANARY_FILENAME_CAPTURE_",
                "CANARY_GROUP_LABEL_",
                "CANARY_SESSION_LABEL_",
                "CANARY_NETWORK_HOST",
            ]
            for participant_index in range(10):
                participant = f"CANARY_FOLDER_PARTICIPANT_{participant_index:02}"
                participant_dir = data / participant
                participant_dir.mkdir()
                sessions[participant] = {}
                groups[participant] = (
                    f"CANARY_GROUP_LABEL_{participant_index // 5}"
                )
                for image_index in range(10):
                    filename = f"CANARY_FILENAME_CAPTURE_{image_index:02}.png"
                    (participant_dir / filename).write_bytes(
                        generated_png(participant_index * 100 + image_index)
                    )
                    sessions[participant][filename] = (
                        f"CANARY_SESSION_LABEL_{image_index // 2}"
                    )

            session_file = root / "sessions.json"
            group_file = root / "groups.json"
            invalid_group_file = root / "invalid-groups.json"
            session_file.write_text(json.dumps(sessions), encoding="utf-8")
            group_file.write_text(json.dumps(groups), encoding="utf-8")
            invalid_group_file.write_text(
                json.dumps(
                    {
                        "CANARY_FOLDER_PARTICIPANT_UNKNOWN":
                            "CANARY_GROUP_LABEL_INVALID"
                    }
                ),
                encoding="utf-8",
            )
            output = root / "result.json"

            child_env = os.environ.copy()
            child_env["USERPROFILE"] = str(profile)
            child_env["LOCALAPPDATA"] = str(profile / "AppData" / "Local")
            child_env["APPDATA"] = str(profile / "AppData" / "Roaming")
            child_env["TEMP"] = str(temporary)
            child_env["TMP"] = str(temporary)
            child_env["PYTHONDONTWRITEBYTECODE"] = "1"
            child_env["PYTHONPATH"] = str(face_eval.REPO_ROOT)
            script = str(Path(face_eval.__file__).resolve())

            before = snapshot(root)
            success = subprocess.run(
                [
                    sys.executable,
                    script,
                    "--data",
                    str(data),
                    "--out",
                    str(output),
                    "--groups",
                    str(group_file),
                    "--sessions",
                    str(session_file),
                    "--seed",
                    "2026",
                    "--validate-split",
                ],
                cwd=workdir,
                env=child_env,
                capture_output=True,
                text=True,
                check=False,
            )
            after_success = snapshot(root)

            failed = subprocess.run(
                [
                    sys.executable,
                    script,
                    "--data",
                    str(data),
                    "--groups",
                    str(invalid_group_file),
                    "--sessions",
                    str(session_file),
                    "--seed",
                    "2026",
                    "--check-plan",
                ],
                cwd=workdir,
                env=child_env,
                capture_output=True,
                text=True,
                check=False,
            )

            network_args = [
                "--data",
                str(data),
                "--groups",
                str(group_file),
                "--sessions",
                str(session_file),
                "--seed",
                "2026",
                "--check-plan",
            ]
            network_code = (
                "import socket\n"
                "from scripts import face_eval\n"
                "face_eval._check_plan = lambda _args: socket.getaddrinfo("
                + repr(canaries[-1])
                + ", 443)\n"
                "raise SystemExit(face_eval.main("
                + repr(network_args)
                + "))\n"
            )
            network = subprocess.run(
                [sys.executable, "-c", network_code],
                cwd=workdir,
                env=child_env,
                capture_output=True,
                text=True,
                check=False,
            )
            after_all = snapshot(root)

            output_json = output.read_text(encoding="utf-8")
            all_cli_output = (
                success.stdout
                + success.stderr
                + failed.stdout
                + failed.stderr
                + network.stdout
                + network.stderr
                + output_json
            )
            self.assertEqual(success.returncode, 0, success.stderr)
            self.assertIn('"status": "split_validated"', success.stdout)
            self.assertEqual(failed.returncode, 2)
            self.assertIn('"invalid_group_map":1', failed.stderr)
            self.assertEqual(network.returncode, 2)
            self.assertEqual(network.stdout, "")
            self.assertIn('"network_attempt":1', network.stderr)
            self.assertEqual(
                set(after_success) - set(before),
                {output.relative_to(root).as_posix()},
            )
            self.assertEqual(
                {
                    path: digest
                    for path, digest in after_success.items()
                    if path != output.relative_to(root).as_posix()
                },
                before,
            )
            self.assertEqual(after_all, after_success)
            _assert_no_canary_leaks(all_cli_output, canaries)


class FaceEvaluationSafetyTests(unittest.TestCase):
    def test_network_guard_rejects_socket_creation(self):
        original_socket = socket.socket
        original_getaddrinfo = socket.getaddrinfo
        original_create_connection = socket.create_connection
        original_create_server = getattr(socket, "create_server", None)
        original_socketpair = getattr(socket, "socketpair", None)
        original_has_ipv6 = socket.has_ipv6
        original_attempts = face_eval._NETWORK_ATTEMPTS
        try:
            face_eval._NETWORK_ATTEMPTS = 0
            face_eval.install_network_guard()
            with self.assertRaises(face_eval.NetworkAccessBlocked):
                socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            with self.assertRaises(face_eval.NetworkAccessBlocked):
                socket.getaddrinfo("example.invalid", 443)
            with self.assertRaises(face_eval.NetworkAccessBlocked):
                socket.create_connection(("example.invalid", 443))
            if hasattr(socket, "socketpair"):
                with self.assertRaises(face_eval.NetworkAccessBlocked):
                    socket.socketpair()
            with self.assertRaises(face_eval.NetworkAccessBlocked):
                face_eval._ensure_no_network_attempts()
            self.assertEqual(
                face_eval._NETWORK_ATTEMPTS,
                4 if original_socketpair is not None else 3,
            )
        finally:
            socket.socket = original_socket
            socket.getaddrinfo = original_getaddrinfo
            socket.create_connection = original_create_connection
            if original_create_server is not None:
                socket.create_server = original_create_server
            if original_socketpair is not None:
                socket.socketpair = original_socketpair
            socket.has_ipv6 = original_has_ipv6
            face_eval._NETWORK_ATTEMPTS = original_attempts

    def test_output_must_be_outside_repository_and_data_directory(self):
        with tempfile.TemporaryDirectory(prefix="face-eval-data-") as directory:
            data = Path(directory) / "data"
            data.mkdir()
            with self.assertRaisesRegex(ValueError, "output_inside_data"):
                face_eval.validate_locations(data, data / "results.json")

        with self.assertRaisesRegex(ValueError, "output_inside_repository"):
            face_eval.validate_locations(
                Path(tempfile.gettempdir()),
                face_eval.REPO_ROOT / "evaluation.json",
            )
        with self.assertRaisesRegex(ValueError, "output_at_drive_root"):
            face_eval.validate_locations(
                Path(tempfile.gettempdir()),
                Path("C:/results.json"),
            )

    def test_too_few_people_is_reported_without_identifiers(self):
        import json

        with tempfile.TemporaryDirectory(prefix="face-eval-small-cohort-") as directory:
            root = Path(directory)
            data = root / "data"
            data.mkdir()
            (data / "private-participant").mkdir()
            output = root / "result.json"
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                result = face_eval.main(
                    [
                        "--data",
                        str(data),
                        "--out",
                        str(output),
                        "--seed",
                        "7",
                        "--min-people",
                        "2",
                    ]
                )

            self.assertEqual(result, 2)
            self.assertEqual(
                json.loads(output.read_text(encoding="utf-8")),
                {"errors": {"too_few_people_minimum_10": 1}},
            )
            self.assertNotIn("private-participant", stderr.getvalue())

    def test_cli_rejects_result_file_at_drive_root_without_writing_there(self):
        with tempfile.TemporaryDirectory(prefix="face-eval-root-") as directory:
            data = Path(directory) / "data"
            data.mkdir()
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                result = face_eval.main(
                    [
                        "--data",
                        str(data),
                        "--out",
                        "C:/results.json",
                        "--min-people",
                        "2",
                    ]
                )
        self.assertEqual(result, 2)
        self.assertEqual(
            stderr.getvalue(),
            '{"errors":{"output_at_drive_root":1}}\n',
        )

    def test_group_map_is_external_and_must_not_be_the_output(self):
        with tempfile.TemporaryDirectory(prefix="face-eval-groups-") as directory:
            root = Path(directory)
            data = root / "data"
            data.mkdir()
            group_map = root / "groups.json"
            group_map.write_text('{"person-1":"group-a"}', encoding="utf-8")
            output = root / "result.json"
            self.assertEqual(
                face_eval.validate_group_map_location(group_map, data, output),
                group_map.resolve(),
            )
            group_map.write_text(
                '{"person-1":"private-category"}',
                encoding="utf-8",
            )
            safe_groups = face_eval._read_group_map(group_map, {"person-1"})
            self.assertEqual(safe_groups, {"person-1": "group_1"})
            self.assertNotIn("private-category", repr(safe_groups))
            with self.assertRaisesRegex(ValueError, "output_matches_group_map"):
                face_eval.validate_group_map_location(group_map, data, group_map)
            with self.assertRaisesRegex(ValueError, "invalid_group_map"):
                face_eval._read_group_map(group_map, {"person-2"})

    def test_group_metrics_emit_only_group_labels_and_aggregate_counts(self):
        people = [f"person-{index}" for index in range(5)]
        heldout = {person: [{"embedding": (0.99, 0.1)}] for person in people}
        templates = {person: (1.0, 0.0) for person in people}
        result = face_eval._group_metrics(
            heldout,
            templates,
            0.5,
            {person: "private-label" for person in people},
            {
                person: {"decoded_images": 6, "no_face_detected": 2}
                for person in people
            },
        )
        self.assertEqual(result["group_1"]["participant_count"], 5)
        self.assertEqual(result["group_1"]["detection_counts"]["no_face_detected"], 10)
        self.assertNotIn("private-label", repr(result))

    def test_group_minimum_counts_only_heldout_participants(self):
        people = [f"private-person-{index}" for index in range(5)]
        heldout = {people[0]: [{"embedding": (1.0, 0.0)}]}
        templates = {person: (1.0, 0.0) for person in people}
        result = face_eval._group_metrics(
            heldout,
            templates,
            0.5,
            {person: "private-label" for person in people},
            {person: {"decoded_images": 1} for person in people},
            min_group_size=5,
        )

        self.assertNotIn("group_1", result)
        self.assertEqual(
            result["suppressed_small_group"],
            {"group_count": 1, "participant_count": 1},
        )

    def test_failure_report_contains_category_only_not_exception_text(self):
        with tempfile.TemporaryDirectory(prefix="face-eval-out-") as directory:
            output = Path(directory) / "result.json"
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                face_eval._write_failure(output, "invalid_input")
            self.assertEqual(output.read_text(encoding="utf-8"), '{"errors":{"invalid_input":1}}\n')
            self.assertEqual(stderr.getvalue(), '{"errors":{"invalid_input":1}}\n')
            self.assertNotIn(directory, output.read_text(encoding="utf-8"))

    def test_argument_errors_do_not_echo_paths_or_identifiers(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as raised:
                face_eval.main(
                    [
                        "--data",
                        "private-person-P01",
                        "--out",
                        "private-result.json",
                        "--unknown",
                        "private-image.jpg",
                    ]
                )
        self.assertEqual(raised.exception.code, 2)
        self.assertEqual(
            stderr.getvalue(),
            '{"errors":{"invalid_arguments":1}}\n',
        )


class FaceEvaluationHardeningTests(unittest.TestCase):
    def test_existing_output_requires_overwrite_and_failure_never_clobbers(self):
        with tempfile.TemporaryDirectory(prefix="face-eval-overwrite-") as directory:
            root = Path(directory)
            data = root / "data"
            data.mkdir()
            output = root / "result.json"
            output.write_text("keep-existing", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "output_exists"):
                face_eval.validate_locations(data, output)
            self.assertEqual(
                face_eval.validate_locations(data, output, overwrite=True),
                (data.resolve(), output.resolve()),
            )
            face_eval._write_failure(output, "invalid_input")
            self.assertEqual(output.read_text(encoding="utf-8"), "keep-existing")

    def test_cli_preserves_existing_output_and_overwrites_only_when_requested(self):
        payload = {
            "counts": {"people": 2, "images": 1},
            "errors": {},
            "generated": True,
        }
        with tempfile.TemporaryDirectory(prefix="face-eval-cli-overwrite-") as directory:
            root = Path(directory)
            data = root / "data"
            data.mkdir()
            output = root / "result.json"
            output.write_text("original", encoding="utf-8")
            stderr = io.StringIO()
            with (
                patch.object(face_eval, "_run", return_value=(output, payload)),
                contextlib.redirect_stderr(stderr),
            ):
                refused = face_eval.main(
                    ["--data", str(data), "--out", str(output)]
                )
            self.assertEqual(refused, 2)
            self.assertEqual(output.read_text(encoding="utf-8"), "original")
            self.assertIn("output_exists", stderr.getvalue())

            with patch.object(
                face_eval,
                "_run",
                return_value=(output, payload),
            ):
                accepted = face_eval.main(
                    [
                        "--data",
                        str(data),
                        "--out",
                        str(output),
                        "--overwrite",
                    ]
                )
            self.assertEqual(accepted, 0)
            self.assertEqual(
                output.read_text(encoding="utf-8"),
                '{"counts":{"images":1,"people":2},"errors":{},"generated":true}\n',
            )

    def test_small_groups_are_suppressed_and_cannot_be_deanonymized(self):
        heldout = {}
        templates = {}
        mapping = {}
        detections = {}
        for index in range(9):
            person = f"private-person-{index}"
            group = "private-small-cohort" if index < 4 else "private-large-cohort"
            mapping[person] = group
            heldout[person] = [{"embedding": (1.0, 0.0)}]
            templates[person] = (1.0, 0.0)
            detections[person] = {"decoded_images": 1, "no_face_detected": 0}

        result = face_eval._group_metrics(
            heldout,
            templates,
            0.5,
            mapping,
            detections,
            min_group_size=5,
        )
        self.assertIn("group_1", result)
        self.assertNotIn("group_2", result)
        self.assertEqual(
            result["suppressed_small_group"],
            {"group_count": 1, "participant_count": 4},
        )
        self.assertNotIn("private-small-cohort", repr(result))
        self.assertNotIn("private-large-cohort", repr(result))
        with self.assertRaisesRegex(ValueError, "invalid_min_group_size"):
            face_eval.validate_min_group_size(4)

    def test_cross_participant_exact_duplicates_are_excluded_from_all_splits(self):
        source = self.synthetic_participant_images()
        duplicate_hash = source["participant-00"][0]["content_hash"]
        source["participant-01"][0]["content_hash"] = duplicate_hash

        plan, counts = face_eval._build_split_plan(source, 19)

        self.assertEqual(counts["cross_participant_duplicate"], 2)
        self.assertTrue(
            all(
                record["content_hash"] != duplicate_hash
                for records in plan.values()
                for record in records.values()
            )
        )

    def test_eer_is_suppressed_below_thirty_genuine_pairs(self):
        report = face_eval._eer_report([0.9] * 29, [0.1] * 40)
        self.assertIsNone(report["value"])
        self.assertEqual(report["genuine_pair_count"], 29)
        self.assertEqual(report["impostor_pair_count"], 40)
        self.assertTrue(report["warning"])

    def test_non_finite_values_become_null_and_are_counted(self):
        import math

        payload = {
            "score": math.nan,
            "nested": [math.inf, {"value": -math.inf}],
        }
        sanitized, count = face_eval._sanitize_non_finite(payload)
        self.assertEqual(count, 3)
        self.assertEqual(
            sanitized,
            {"score": None, "nested": [None, {"value": None}]},
        )
        self.assertEqual(
            face_eval._serialize_payload(payload),
            '{"errors":{"non_finite_value":3},"nested":[null,{"value":null}],"score":null}\n',
        )

    def test_model_root_inside_repository_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "model_root_inside_repository"):
            face_eval.validate_model_root(face_eval.REPO_ROOT / "models")

    def test_model_load_failure_is_classified_without_exposing_details(self):
        def fail_loading(*_args, **_kwargs):
            raise OSError("private model path")

        with self.assertRaises(face_eval.ModelLoadFailure) as raised:
            face_eval._load_model(
                fail_loading,
                Path("C:/private/models"),
                "CPUExecutionProvider",
            )

        self.assertEqual(
            face_eval._classify_exception(raised.exception),
            "model_load_failed",
        )
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            face_eval._write_failure(
                None,
                face_eval._classify_exception(raised.exception),
            )
        self.assertEqual(stderr.getvalue(), '{"errors":{"model_load_failed":1}}\n')
        self.assertNotIn("private", stderr.getvalue())

    def test_synthetic_timing_is_disabled_by_default(self):
        parser = face_eval._build_argument_parser()
        args = parser.parse_args(["--data", "data", "--out", "result.json"])
        self.assertFalse(args.include_synthetic_timing)
        enabled = parser.parse_args(
            [
                "--data",
                "data",
                "--out",
                "result.json",
                "--include-synthetic-timing",
            ]
        )
        self.assertTrue(enabled.include_synthetic_timing)
        with patch.object(
            face_eval,
            "_generated_stage_timing",
            side_effect=AssertionError("synthetic timing should be opt-in"),
        ):
            self.assertIsNone(
                face_eval._include_synthetic_timing(
                    args,
                    {},
                    object(),
                    object(),
                    Counter(),
                )
            )

    def test_identity_disjoint_calibration_option_requires_twenty_people(self):
        from argparse import Namespace

        with self.assertRaisesRegex(
            ValueError,
            "insufficient_identity_disjoint_calibration_cohort",
        ):
            face_eval._calibration_fraction(Namespace(identity_disjoint_calibration=True), 19)
        self.assertEqual(
            face_eval._calibration_fraction(
                Namespace(identity_disjoint_calibration=True),
                20,
            ),
            0.5,
        )
        self.assertEqual(
            face_eval._calibration_fraction(
                Namespace(identity_disjoint_calibration=False),
                19,
            ),
            face_eval.CALIBRATION_PARTICIPANT_FRACTION,
        )

    def test_calibration_template_scoring_uses_shared_template_builder(self):
        import numpy as np

        templates_data = {
            "participant-a": [
                {
                    "embedding": (1.0, float(index + 1)),
                    "yaw": float(index),
                    "content_hash": f"template-{index}",
                }
                for index in range(5)
            ]
        }
        queries = {
            "participant-a": [
                {"embedding": (1.0, 0.5)},
            ]
        }
        built = face_eval._templates(templates_data, np, "averaged_four")
        self.assertEqual(
            face_eval._calibration_scores(queries, built),
            face_eval._pair_scores(queries, built),
        )

    def test_no_face_errors_are_reported_separately_per_model(self):
        result = face_eval._per_model_error_summary(
            Counter({"auraface_yunet": 3, "buffalo_l": 1})
        )
        self.assertEqual(
            result,
            {
                "auraface_yunet": {"no_face_detected": 3},
                "buffalo_l": {"no_face_detected": 1},
            },
        )

    def test_runbook_documents_labels_and_firewall_boundary(self):
        runbook = (
            Path(__file__).parent / "docs" / "face_eval_runbook.md"
        ).read_text(encoding="utf-8")
        self.assertIn("Python-level only", runbook)
        self.assertIn("New-NetFirewallRule", runbook)
        self.assertIn("must not be names or participant codes", runbook)

    def test_face_eval_camera_dependency_imports_without_pyqt6(self):
        import importlib.abc
        import subprocess
        import sys

        code = (
            "import importlib.abc, sys\n"
            "class BlockPyQt(importlib.abc.MetaPathFinder):\n"
            " def find_spec(self, fullname, path=None, target=None):\n"
            "  if fullname == 'PyQt6' or fullname.startswith('PyQt6.'):\n"
            "   raise AssertionError('PyQt6 import attempted')\n"
            "sys.meta_path.insert(0, BlockPyQt())\n"
            "import scripts.face_eval\n"
            "import desktop_app.face_camera\n"
        )
        completed = subprocess.run(
            [sys.executable, "-c", code],
            cwd=face_eval.REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)

    @staticmethod
    def synthetic_participant_images(count=10):
        return FaceEvaluationInputTests.synthetic_participant_images(count)


class FaceEvaluationMetricsTests(unittest.TestCase):
    def test_threshold_uses_calibration_impostors_and_returns_no_value_without_pairs(self):
        self.assertIsNone(face_eval._choose_threshold([]))
        self.assertIsNone(face_eval._choose_threshold([0.9, 0.8, 0.7]))
        self.assertIsNone(face_eval._choose_threshold([0.9] * 999))
        self.assertGreater(face_eval._choose_threshold([0.9] * 1000), 0.9)

    def test_far_frr_wilson_intervals_and_eer_small_sample_warning(self):
        rates = face_eval._rates([0.8] * 10, [0.2] * 10, 0.5)
        self.assertEqual(rates["false_accepts"], 0)
        self.assertEqual(rates["false_rejects"], 0)
        self.assertEqual(rates["gar"], 1)
        self.assertEqual(rates["far_wilson_95_ci"]["confidence"], 0.95)
        self.assertEqual(rates["frr_wilson_95_ci"]["confidence"], 0.95)
        self.assertGreater(rates["far_wilson_95_ci"]["upper"], 0)
        eer = face_eval._eer_report([0.8] * 10, [0.2] * 10)
        self.assertEqual(eer["genuine_pair_count"], 10)
        self.assertEqual(eer["impostor_pair_count"], 10)
        self.assertIsNone(eer["value"])
        self.assertIsNotNone(eer["warning"])

    def test_detector_recall_has_binomial_wilson_interval(self):
        recall = face_eval._detection_recall(9, 10)
        self.assertEqual(recall["recall"], 0.9)
        self.assertEqual(recall["wilson_95_ci"]["confidence"], 0.95)
        self.assertLess(recall["wilson_95_ci"]["lower"], 0.9)
        self.assertGreater(recall["wilson_95_ci"]["upper"], 0.9)

    def test_detected_face_counts_even_when_embedding_fails(self):
        import numpy as np

        class Detector:
            def setInputSize(self, _size):
                return None

            def detect(self, _image):
                face = np.asarray(
                    [[10, 10, 90, 90, 0.99, 30, 35, 70, 35, 50, 55, 35, 75, 65, 75]],
                    dtype=np.float32,
                )
                return None, face

        class Cv2:
            LMEDS = 4
            INTER_LINEAR = 1
            BORDER_CONSTANT = 0

            @staticmethod
            def estimateAffinePartial2D(_source, _target, method):
                return np.eye(2, 3), None

            @staticmethod
            def warpAffine(_image, _matrix, size, **_kwargs):
                return np.zeros((size[1], size[0], 3), dtype=np.uint8)

        class Recognizer:
            detector = Detector()
            cv2 = Cv2()

            @staticmethod
            def embed(_aligned):
                raise RuntimeError("synthetic embedding failure")

        detections = []
        with self.assertRaisesRegex(RuntimeError, "synthetic embedding failure"):
            face_eval._analyze_auraface(
                Recognizer(),
                np.zeros((480, 640, 3), dtype=np.uint8),
                np,
                {"detect": [], "align": [], "embed": []},
                lambda: detections.append(True),
            )
        self.assertEqual(detections, [True])

    def test_scoring_reports_unresolvable_threshold_and_photo_allocation(self):
        import numpy as np

        people = {}
        for person_index, person in enumerate(
            ("calibration-a", "calibration-b", "heldout-a", "heldout-b")
        ):
            cohort = "calibration" if person.startswith("calibration") else "heldout"
            people[person] = [
                {
                    "content_hash": f"{person}-{index}",
                    "embedding": (
                        (1.0, 0.0) if person_index % 2 == 0 else (0.0, 1.0)
                    ),
                    "yaw": float(index),
                    "split": f"{cohort}_template",
                    "session": f"{person}-template-session",
                }
                for index in range(4)
            ] + [
                {
                    "content_hash": f"{person}-probe",
                    "embedding": (
                        (1.0, 0.0) if person_index % 2 == 0 else (0.0, 1.0)
                    ),
                    "yaw": 0.0,
                    "split": f"{cohort}_probe",
                    "session": f"{person}-probe-session",
                }
            ]
        result = face_eval._make_templates_and_scores(
            {"model": people},
            np,
        )["model"]["averaged_four"]
        threshold = result["threshold_at_far_1e-3"]
        self.assertEqual(
            threshold["status"],
            "threshold not resolvable at this sample size",
        )
        self.assertEqual(threshold["minimum_resolvable_far"], 0.5)
        self.assertIsNone(threshold["threshold"])
        self.assertEqual(result["counts"]["heldout_genuine_pairs"], 2)
        self.assertEqual(result["counts"]["heldout_impostor_pairs"], 2)
        self.assertEqual(result["counts"]["heldout_distinct_participant_pairs"], 1)
        self.assertEqual(result["photo_allocation"]["template_source_photo_count"], 8)
        self.assertEqual(result["photo_allocation"]["heldout_probe_photo_count"], 2)
        self.assertEqual(result["photo_allocation"]["template_probe_overlap_count"], 0)
        self.assertNotIn("heldout-a", repr(result["photo_allocation"]))

    def test_latency_summary_reports_sample_count_median_and_p95(self):
        result = face_eval._latency_summary([float(value) for value in range(1, 31)])
        self.assertEqual(result["count"], 30)
        self.assertEqual(result["warm_median_seconds"], 16.0)
        self.assertEqual(result["p95_seconds"], 29.0)

    def test_generated_timing_keeps_paths_detect_only_and_defers_floor(self):
        import numpy as np

        class Detector:
            def setInputSize(self, _size):
                return None

            def detect(self, _frame):
                return None, None

        class Cv2:
            LMEDS = 4
            INTER_LINEAR = 1
            BORDER_CONSTANT = 0

            @staticmethod
            def estimateAffinePartial2D(_source, _target, method):
                return np.eye(2, 3), None

            @staticmethod
            def warpAffine(_image, _matrix, size, **_kwargs):
                return np.zeros((size[1], size[0], 3), dtype=np.uint8)

        class Recognizer:
            detector = Detector()
            cv2 = Cv2()

            def embed(self, _aligned):
                return (1.0,)

        result = face_eval._generated_stage_timing(
            {"auraface_yunet": Recognizer()},
            None,
            np,
            Counter(),
        )
        timing = result["models"]["auraface_yunet"]
        self.assertEqual(timing["detect_only"]["count"], 150)
        self.assertEqual(timing["align_only"]["count"], 30)
        self.assertEqual(timing["embed_only"]["count"], 30)
        self.assertIsNone(result["minimum_login_floor_recommendation_seconds"])
        for label in ("unknown", "inactive", "admin", "locked", "eligible"):
            path = timing["outcome_paths"][label]
            self.assertEqual(path["sample_count"], 30)
            self.assertEqual(path["stages_run"], ["detect"])
            self.assertFalse(path["embedding_ran"])
        self.assertEqual(
            timing["outcome_paths"]["eligible"]["response_when_no_face"],
            "face_detection_failed",
        )


class FaceEvaluationInputTests(unittest.TestCase):
    def test_layout_summary_emits_only_aggregate_photo_counts(self):
        with tempfile.TemporaryDirectory(prefix="face-eval-layout-") as directory:
            root = Path(directory)
            for person in ("private-P01", "private-P02"):
                folder = root / person
                folder.mkdir()
                for index in range(6):
                    (folder / f"photo-{index}.jpg").write_bytes(b"test")
            people, summary, errors = face_eval._layout_summary(root, 2)

        self.assertEqual(len(people), 2)
        self.assertEqual(summary, {"min": 6, "median": 6, "max": 6})
        self.assertEqual(errors, 0)
        self.assertNotIn("private-P01", repr(summary))

    def test_templates_and_probes_are_disjoint_and_broken_split_is_rejected(self):
        calibration = {
            "participant": [
                {"content_hash": f"cal-{index}", "yaw": float(index)}
                for index in range(5)
            ]
        }
        heldout = {
            "participant": [
                {"content_hash": "probe-1", "yaw": 0.0}
            ]
        }
        allocation = face_eval._photo_allocation(
            calibration,
            heldout,
            "averaged_four",
        )
        self.assertEqual(allocation["template_source_photo_count"], 4)
        self.assertEqual(allocation["heldout_probe_photo_count"], 1)
        self.assertEqual(allocation["template_probe_overlap_count"], 0)
        with self.assertRaisesRegex(ValueError, "calibration_probe_photo_overlap"):
            face_eval._assert_disjoint_photo_sets(
                {"same-photo-hash"},
                {"same-photo-hash"},
            )

    def test_identity_and_session_split_is_seeded_and_disjoint(self):
        source = self.synthetic_participant_images()
        plan, counts = face_eval._build_split_plan(source, 9281)
        repeat, _ = face_eval._build_split_plan(source, 9281)
        self.assertEqual(plan, repeat)
        self.assertEqual(counts["calibration_participants"], 8)
        self.assertEqual(counts["heldout_participants"], 2)
        calibration = {
            person for person, records in plan.items()
            if any(item["split"].startswith("calibration_") for item in records.values())
        }
        heldout = {
            person for person, records in plan.items()
            if any(item["split"].startswith("heldout_") for item in records.values())
        }
        self.assertFalse(calibration & heldout)
        for records in plan.values():
            template_sessions = {
                session
                for record in records.values()
                if record["split"].endswith("_template")
                for session in record["source_sessions"]
            }
            probe_sessions = {
                session
                for record in records.values()
                if record["split"].endswith("_probe")
                for session in record["source_sessions"]
            }
            self.assertFalse(template_sessions & probe_sessions)
            self.assertGreaterEqual(
                sum(record["split"].endswith("_template") for record in records.values()),
                4,
            )
            self.assertGreaterEqual(
                sum(record["split"].endswith("_probe") for record in records.values()),
                1,
            )

    def test_smallest_session_is_the_probe_component(self):
        import hashlib

        source = {}
        for person_index in range(10):
            participant = f"participant-{person_index:02}"
            source[participant] = [
                {
                    "filename": f"image-{image_index}.png",
                    "content_hash": f"{participant}-{image_index}",
                    "perceptual_hash": int.from_bytes(
                        hashlib.sha256(
                            f"{participant}-{image_index}".encode("utf-8")
                        ).digest(),
                        "big",
                    ),
                    "session": (
                        f"{participant}-session-0"
                        if image_index < 4
                        else f"{participant}-session-1"
                    ),
                }
                for image_index in range(6)
            ]

        plan, _ = face_eval._build_split_plan(source, 9281)

        for records in plan.values():
            probe_images = [
                record
                for record in records.values()
                if record["split"].endswith("_probe")
            ]
            template_images = [
                record
                for record in records.values()
                if record["split"].endswith("_template")
            ]
            self.assertEqual(len(probe_images), 2)
            self.assertEqual(len(template_images), 4)

    def test_near_duplicate_groups_do_not_cross_session_splits(self):
        source = self.synthetic_participant_images()
        first = source["participant-00"][0]
        second = source["participant-00"][2]
        second["perceptual_hash"] = first["perceptual_hash"]
        second["session"] = "participant-00-session-1"
        plan, counts = face_eval._build_split_plan(source, 17)
        self.assertGreaterEqual(counts["near_duplicate_groups"], 1)
        records = list(plan["participant-00"].values())
        grouped = next(
            record for record in records
            if len(record["source_sessions"]) > 1
        )
        self.assertIn(
            grouped["split"],
            {
                "calibration_template",
                "calibration_probe",
                "heldout_template",
                "heldout_probe",
            },
        )
        self.assertEqual(len(grouped["source_sessions"]), 2)

    def test_split_rejects_small_cohort_and_cross_identity_duplicates(self):
        with self.assertRaisesRegex(ValueError, "too_few_people_minimum_10"):
            face_eval._build_split_plan(
                self.synthetic_participant_images(count=9),
                3,
            )
        with self.assertRaisesRegex(ValueError, "invalid_split_dataset"):
            face_eval._build_split_plan(self.synthetic_participant_images(), -1)
        source = self.synthetic_participant_images()
        source["participant-01"][0]["content_hash"] = source["participant-00"][0][
            "content_hash"
        ]
        plan, counts = face_eval._build_split_plan(source, 3)
        self.assertEqual(counts["cross_participant_duplicate"], 2)
        duplicate_hash = (
            source["participant-00"][0]["content_hash"]
        )
        self.assertTrue(
            all(
                record["content_hash"] != duplicate_hash
                for records in plan.values()
                for record in records.values()
            )
        )
        source = self.synthetic_participant_images()
        source["participant-01"][0]["perceptual_hash"] = source[
            "participant-00"
        ][0]["perceptual_hash"]
        affected_hashes = {
            source["participant-00"][0]["content_hash"],
            source["participant-01"][0]["content_hash"],
        }
        plan, counts = face_eval._build_split_plan(source, 3)
        self.assertEqual(counts["cross_participant_near_duplicate"], 2)
        self.assertTrue(
            all(
                record["content_hash"] not in affected_hashes
                for records in plan.values()
                for record in records.values()
            )
        )
        source = self.synthetic_participant_images()
        for records in source.values():
            for record in records:
                record["session"] = "single-session"
        with self.assertRaisesRegex(ValueError, "too_few_people_minimum_10"):
            face_eval._build_split_plan(source, 3)

    def test_within_person_burst_excludes_participant_when_too_few_images_remain(self):
        source = self.synthetic_participant_images(count=11)
        for record in source["participant-00"]:
            record["perceptual_hash"] = 0

        plan, counts = face_eval._build_split_plan(source, 3)

        self.assertNotIn("participant-00", plan)
        self.assertEqual(
            counts["insufficient_images_after_near_duplicate_grouping"],
            1,
        )
        self.assertEqual(counts["participants_after_exclusion"], 10)

    def test_dct_hash_groups_a_generated_burst_not_shared_room_identities(self):
        import cv2
        import numpy as np

        background = np.full((128, 128, 3), 205, dtype=np.uint8)
        cv2.rectangle(background, (8, 8), (120, 60), (185, 190, 195), -1)

        def generated_face(identity, brightness=1.0, noise=0.0):
            image = background.copy()
            width = 34 if identity == 0 else 47
            eye_gap = 17 if identity == 0 else 27
            cv2.ellipse(
                image,
                (64, 68),
                (width, 47),
                identity * 2,
                0,
                360,
                (184, 194, 201),
                -1,
                cv2.LINE_AA,
            )
            for eye_x in (64 - eye_gap, 64 + eye_gap):
                cv2.ellipse(
                    image,
                    (eye_x, 58 + identity * 4),
                    (5, 3),
                    0,
                    0,
                    360,
                    (45, 48, 50),
                    -1,
                    cv2.LINE_AA,
                )
            cv2.line(
                image,
                (64, 62),
                (60 + identity * 3, 80),
                (90, 95, 98),
                3,
                cv2.LINE_AA,
            )
            cv2.ellipse(
                image,
                (64, 94),
                (11 + identity * 5, 4),
                0,
                0,
                180,
                (70, 55, 56),
                3,
                cv2.LINE_AA,
            )
            generated_noise = np.random.default_rng(2026 + identity).normal(
                0,
                noise,
                image.shape,
            )
            return np.clip(
                image.astype(np.float32) * brightness + generated_noise,
                0,
                255,
            ).astype(np.uint8)

        burst_frame = generated_face(0)
        burst_frame_variant = generated_face(0, brightness=1.01, noise=0.5)
        other_identity = generated_face(1, brightness=1.01, noise=0.5)
        burst_hash = face_eval._perceptual_hash(burst_frame, cv2, np)
        variant_hash = face_eval._perceptual_hash(burst_frame_variant, cv2, np)
        other_hash = face_eval._perceptual_hash(other_identity, cv2, np)

        self.assertLessEqual(
            face_eval._hamming_distance(burst_hash, variant_hash),
            face_eval.NEAR_DUPLICATE_HAMMING_DISTANCE,
        )
        self.assertGreater(
            face_eval._hamming_distance(burst_hash, other_hash),
            face_eval.NEAR_DUPLICATE_HAMMING_DISTANCE,
        )

    def test_perceptual_hash_is_deterministic_16_by_16_dct_hash(self):
        import numpy as np

        class Cv2Stub:
            COLOR_BGR2GRAY = 1
            INTER_AREA = 2

            @staticmethod
            def cvtColor(image, _conversion):
                return image

            @staticmethod
            def resize(image, _size, interpolation):
                if interpolation != Cv2Stub.INTER_AREA:
                    raise AssertionError("unexpected interpolation")
                return np.arange(1024, dtype=np.float32).reshape(32, 32)

            @staticmethod
            def dct(image):
                return image

        image = np.zeros((4, 4, 3), dtype=np.uint8)
        actual = face_eval._perceptual_hash(image, Cv2Stub, np)
        coefficients = np.arange(1024, dtype=np.float32).reshape(32, 32)[:16, :16]
        flattened = coefficients.reshape(-1)
        median = np.median(flattened[1:])
        bits = flattened > median
        bits[0] = False
        expected = sum(int(value) << index for index, value in enumerate(bits))
        self.assertEqual(actual, expected)
        self.assertEqual(
            face_eval._hamming_distance(
                0,
                (1 << face_eval.NEAR_DUPLICATE_HAMMING_DISTANCE) - 1,
            ),
            face_eval.NEAR_DUPLICATE_HAMMING_DISTANCE,
        )

    def test_cluster_bootstrap_reports_aggregate_far_frr_and_gar_intervals(self):
        rows = []
        for query_person, template_person in (
            ("person-a", "person-a"),
            ("person-a", "person-b"),
            ("person-b", "person-a"),
            ("person-b", "person-b"),
        ):
            for session in ("session-1", "session-2"):
                rows.append(
                    {
                        "query_person": query_person,
                        "query_session": session,
                        "template_person": template_person,
                        "genuine": query_person == template_person,
                        "score": 0.9 if query_person == template_person else 0.2,
                    }
                )
        result = face_eval._cluster_bootstrap_metrics(rows, 0.5, 28)
        self.assertEqual(
            result,
            face_eval._cluster_bootstrap_metrics(rows, 0.5, 28),
        )
        self.assertGreater(result["replicates"], 0)
        self.assertLessEqual(result["replicates"], face_eval.CLUSTER_BOOTSTRAP_REPLICATES)
        self.assertEqual(result["far_95_ci"]["confidence"], 0.95)
        self.assertEqual(result["frr_95_ci"]["confidence"], 0.95)
        self.assertEqual(result["gar_95_ci"]["lower"], 1 - result["frr_95_ci"]["upper"])
        self.assertNotIn("person-a", repr(result))

    def test_validate_split_cli_uses_only_synthetic_images_and_sanitized_output(self):
        import numpy as np
        import hashlib
        import json
        import sys
        from types import SimpleNamespace
        from unittest.mock import patch

        with tempfile.TemporaryDirectory(prefix="face-eval-synthetic-") as directory:
            root = Path(directory)
            data = root / "synthetic-data"
            data.mkdir()
            manifest = {}
            rng = np.random.default_rng(108)
            for participant_index in range(10):
                participant = f"synthetic-person-{participant_index:02}"
                folder = data / participant
                folder.mkdir()
                manifest[participant] = {}
                for image_index in range(10):
                    filename = f"capture-{image_index:02}.png"
                    content = rng.bytes(128)
                    (folder / filename).write_bytes(content)
                    manifest[participant][filename] = (
                        f"capture-session-{image_index // 2}"
                    )
            manifest_path = root / "sessions.json"
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            output = root / "result.json"
            stdout = io.StringIO()
            stderr = io.StringIO()
            with (
                contextlib.redirect_stdout(stdout),
                contextlib.redirect_stderr(stderr),
                patch.dict(sys.modules, {"cv2": SimpleNamespace(setNumThreads=lambda _n: None)}),
                patch.object(
                    face_eval,
                    "_decode_image",
                    side_effect=lambda content, _suffix, _cv2, _np: content,
                ),
                patch.object(
                    face_eval,
                    "_perceptual_hash",
                    side_effect=lambda content, _cv2, _np: int.from_bytes(
                        hashlib.sha256(content).digest()[:8],
                        "big",
                    ),
                ),
            ):
                result = face_eval.main(
                    [
                        "--data",
                        str(data),
                        "--sessions",
                        str(manifest_path),
                        "--seed",
                        "2026",
                        "--validate-split",
                        "--out",
                        str(output),
                    ]
                )

            payload = json.loads(output.read_text(encoding="utf-8"))
            original_manifest = manifest_path.read_text(encoding="utf-8")
            collision_stderr = io.StringIO()
            with contextlib.redirect_stderr(collision_stderr):
                collision_result = face_eval.main(
                    [
                        "--data",
                        str(data),
                        "--sessions",
                        str(manifest_path),
                        "--seed",
                        "2026",
                        "--validate-split",
                        "--out",
                        str(manifest_path),
                    ]
                )
            self.assertEqual(collision_result, 2)
            self.assertEqual(
                collision_stderr.getvalue(),
                '{"errors":{"output_matches_session_manifest":1}}\n',
            )
            self.assertEqual(
                manifest_path.read_text(encoding="utf-8"),
                original_manifest,
            )
        self.assertEqual(result, 0)
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(payload["status"], "split_validated")
        self.assertFalse(payload["face_inference_performed"])
        self.assertEqual(payload["counts"]["participants"], 10)
        self.assertEqual(payload["counts"]["source_images"], 100)
        self.assertEqual(
            payload["split"]["mode"],
            "seeded_identity_disjoint_80_20",
        )
        self.assertIn(
            "80% calibration and 20% held-out",
            payload["split"]["participant_allocation"],
        )
        self.assertEqual(
            payload["counts"]["unique_images_after_near_duplicate_grouping"],
            100,
        )
        self.assertNotIn("synthetic-person-", repr(payload))
        self.assertNotIn("capture-session-", repr(payload))

    def test_protocol_text_matches_the_selected_cohort_mode(self):
        for fraction, expected in (
            (face_eval.CALIBRATION_PARTICIPANT_FRACTION, "80% calibration and 20% held-out"),
            (face_eval.IDENTITY_DISJOINT_CALIBRATION_FRACTION, "50% calibration and 50% held-out"),
        ):
            protocol = face_eval._protocol_descriptions(fraction)
            self.assertIn(expected, protocol["participant_allocation"])

    def test_subprocess_cli_restores_stdout_and_stderr_after_check_plan(self):
        with tempfile.TemporaryDirectory(prefix="face-eval-cli-streams-") as directory:
            root = Path(directory)
            data = root / "generated-data"
            data.mkdir()
            sessions = {}
            png_header = (
                b"\x89PNG\r\n\x1a\n"
                + struct.pack(">I", 13)
                + b"IHDR"
                + struct.pack(">II", 16, 16)
            )
            for participant_index in range(10):
                participant = f"synthetic-person-{participant_index:02}"
                folder = data / participant
                folder.mkdir()
                sessions[participant] = {}
                for image_index in range(6):
                    filename = f"generated-{image_index:02}.png"
                    (folder / filename).write_bytes(png_header)
                    sessions[participant][filename] = (
                        f"capture-{image_index // 3}"
                    )
            sessions_path = root / "sessions.json"
            sessions_path.write_text(json.dumps(sessions), encoding="utf-8")
            code = (
                "from unittest.mock import patch; "
                "from scripts import face_eval; "
                "args = ['--data', r'"
                + str(data)
                + "', '--sessions', r'"
                + str(sessions_path)
                + "', '--seed', '7', '--check-plan']; "
                "guard = patch.object(face_eval, '_load_model', side_effect=AssertionError('model loaded')); "
                "guard.start(); "
                "first = face_eval.main(args); "
                "second = face_eval.main(args[:-2] + ['-1', '--check-plan']); "
                "guard.stop(); "
                "raise SystemExit(0 if first == 0 and second == 2 else 1)"
            )
            result = subprocess.run(
                [sys.executable, "-c", code],
                capture_output=True,
                text=True,
                check=False,
            )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('"status":"plan_validated"', result.stdout)
        self.assertIn('"split_seed_required":1', result.stderr)
        self.assertNotIn("synthetic-person-", result.stdout + result.stderr)
        self.assertNotIn(str(root), result.stdout + result.stderr)

    @staticmethod
    def synthetic_participant_images(count=10):
        import hashlib

        result = {}
        for person_index in range(count):
            person = f"participant-{person_index:02}"
            result[person] = [
                {
                    "filename": f"image-{image_index}.jpg",
                    "content_hash": f"{person}-{image_index}",
                    "perceptual_hash": int.from_bytes(
                        hashlib.sha256(
                            f"{person}-{image_index}".encode("utf-8")
                        ).digest()[:8],
                        "big",
                    ),
                    "session": f"{person}-session-{image_index // 2}",
                }
                for image_index in range(10)
            ]
        return result

    def test_check_layout_prints_counts_without_identifiers_or_paths(self):
        with tempfile.TemporaryDirectory(prefix="face-eval-check-") as directory:
            root = Path(directory)
            for person in ("private-P01", "private-P02"):
                folder = root / person
                folder.mkdir()
                for index in range(6):
                    (folder / f"private-photo-{index}.jpg").write_bytes(b"test")
            stdout = io.StringIO()
            stderr = io.StringIO()
            with (
                contextlib.redirect_stdout(stdout),
                contextlib.redirect_stderr(stderr),
            ):
                result = face_eval.main(
                    ["--data", str(root), "--check-layout", "--min-people", "2"]
                )

        self.assertEqual(result, 0)
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(
            stdout.getvalue(),
            '{"layout_errors":0,"people":2,"photos_per_person":{"max":6,"median":6.0,"min":6}}\n',
        )
        self.assertNotIn(str(root), stdout.getvalue())
        self.assertNotIn("private-P01", stdout.getvalue())

    def test_preprocessing_downscales_and_encodes_jpeg_quality_90(self):
        import numpy as np

        class Cv2Stub:
            INTER_AREA = 3
            IMWRITE_JPEG_QUALITY = 1
            IMREAD_COLOR = 1

            def __init__(self):
                self.resize_size = None
                self.encode_args = None
                self.decoded = None

            def resize(self, _image, size, interpolation):
                self.resize_size = (size, interpolation)
                return np.zeros((size[1], size[0], 3), dtype=np.uint8)

            def imencode(self, extension, image, params):
                self.encode_args = (extension, image.shape, params)
                self.encoded_image = image
                return True, self

            def imdecode(self, data, _mode):
                return self.encoded_image

            @staticmethod
            def tobytes():
                return b"jpeg-data"

        cv2 = Cv2Stub()
        image = np.zeros((720, 1280, 3), dtype=np.uint8)
        result = face_eval._preprocess_camera_frame(image, cv2, np)

        self.assertEqual(result.shape, (360, 640, 3))
        self.assertEqual(cv2.resize_size, ((640, 360), cv2.INTER_AREA))
        self.assertEqual(
            cv2.encode_args,
            (".jpg", (360, 640, 3), [cv2.IMWRITE_JPEG_QUALITY, 90]),
        )

    def test_offline_flags_are_set_for_model_libraries(self):
        import os
        from unittest.mock import patch

        with patch.dict(os.environ, {}, clear=False):
            face_eval._set_offline_flags()
            for name, value in face_eval.OFFLINE_ENVIRONMENT.items():
                self.assertEqual(os.environ[name], value)

    def test_zero_false_accept_rule_of_three_is_based_on_pair_count(self):
        result = face_eval._statistical_power(
            {
                "example_model": {
                    "averaged_four": {
                        "counts": {"heldout_impostor_pairs": 30},
                        "threshold_at_far_1e-3": {
                            "heldout_impostor_pairs_at_or_above_threshold": 0
                        },
                    },
                    "single_frontal": {
                        "counts": {"heldout_impostor_pairs": 30},
                        "threshold_at_far_1e-3": {
                            "heldout_impostor_pairs_at_or_above_threshold": 1
                        },
                    },
                },
                "empty_model": {
                    "averaged_four": {
                        "counts": {"heldout_impostor_pairs": 0},
                        "threshold_at_far_1e-3": {
                            "heldout_impostor_pairs_at_or_above_threshold": None
                        },
                    },
                    "single_frontal": {
                        "counts": {"heldout_impostor_pairs": 0},
                        "threshold_at_far_1e-3": {
                            "heldout_impostor_pairs_at_or_above_threshold": None
                        },
                    },
                }
            }
        )
        self.assertEqual(
            result["by_model_and_strategy"]["example_model"]["averaged_four"][
                "rule_of_three_upper_far_if_zero_false_accepts"
            ],
            0.1,
        )
        self.assertIsNone(
            result["by_model_and_strategy"]["example_model"]["single_frontal"][
                "rule_of_three_upper_far_if_zero_false_accepts"
            ]
        )
        self.assertIsNone(
            result["by_model_and_strategy"]["empty_model"]["averaged_four"][
                "rule_of_three_upper_far_if_zero_false_accepts"
            ]
        )


if __name__ == "__main__":
    unittest.main()
