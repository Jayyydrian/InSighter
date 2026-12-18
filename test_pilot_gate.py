import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from datetime import date, timedelta
from contextlib import redirect_stdout
from unittest.mock import patch

from scripts import pilot_gate


class PilotGateTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="PILOT_CANARY_ROOT_")
        self.root = Path(self.temporary.name)
        self.repo = self.root / "PILOT_CANARY_REPO"
        self.control = self.root / "PILOT_CANARY_CONTROL"
        self.data = self.root / "PILOT_CANARY_DATA"
        self.output = self.root / "PILOT_CANARY_OUTPUT"
        self.models = self.root / "PILOT_CANARY_MODELS"
        for folder in (
            self.repo / "scripts",
            self.repo / "desktop_app",
            self.repo / "face_auth",
            self.control,
            self.data,
            self.output,
            self.models,
        ):
            folder.mkdir(parents=True, exist_ok=True)
        self.source_paths = sorted(pilot_gate.FIXED_SOURCE_FILES | {"face_auth/__init__.py"})
        for relative_name in self.source_paths:
            source = self.repo / Path(relative_name)
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(f"synthetic source: {relative_name}\n".encode())
        self.participant_codes = {f"P-CAFE{index:04X}" for index in range(10)}
        self.images = {}
        self.sessions = {}
        for participant_index, code in enumerate(sorted(self.participant_codes)):
            participant = self.data / code
            participant.mkdir()
            names = set()
            session_map = {}
            for image_index in range(6):
                name = f"CANARY_FRAME_{image_index:02}.jpg"
                (participant / name).write_bytes(b"synthetic-image-placeholder")
                names.add(name)
                session_map[name] = (
                    "CANARY_SESSION_A" if image_index < 3 else "CANARY_SESSION_B"
                )
            self.images[code] = names
            self.sessions[code] = session_map

        model_hashes = {}
        for relative_name in sorted(pilot_gate.REQUIRED_MODEL_FILES):
            model_file = self.models / Path(relative_name)
            model_file.parent.mkdir(parents=True, exist_ok=True)
            model_file.write_bytes(("synthetic-model:" + relative_name).encode())
            model_hashes[relative_name] = hashlib.sha256(
                model_file.read_bytes()
            ).hexdigest()

        (self.control / "sessions.json").write_text(
            json.dumps(self.sessions), encoding="utf-8"
        )
        self.register = {
            "participants": [
                {
                    "code": code,
                    "consent_date": date.today().isoformat(),
                    "form_version": "0.1",
                    "withdrawn": False,
                }
                for code in sorted(self.participant_codes)
            ]
        }
        (self.control / "consent-register.json").write_text(
            json.dumps(self.register), encoding="utf-8"
        )
        self.approval_document = self.control / "partner-approval.pdf"
        self.dpo_document = self.control / "dpo-review.pdf"
        self.approval_document.write_bytes(b"synthetic approval document")
        self.dpo_document.write_bytes(b"synthetic DPO review document")
        self.authorization = {
            "status": "active",
            "protocol_version": "0.1",
            "partner_approval_reference": "CANARY_APPROVAL_REF",
            "dpo_review_reference": "CANARY_DPO_REF",
            "approval_date": date.today().isoformat(),
            "retention_until": (date.today() + timedelta(days=30)).isoformat(),
            "approved_git_commit": "a" * 40,
            "approved_source_files": [
                {
                    "path": relative_name,
                    "sha256": pilot_gate._sha256_lf(self.repo / relative_name),
                }
                for relative_name in self.source_paths
            ],
            "approval_document_sha256": hashlib.sha256(
                self.approval_document.read_bytes()
            ).hexdigest(),
            "dpo_review_document_sha256": hashlib.sha256(
                self.dpo_document.read_bytes()
            ).hexdigest(),
            "model_root_files": model_hashes,
        }
        self._write_authorization()
        self.acl_status = "restricted"
        self.removable = False
        self.git_status = ""

    def _git_runner(self, command, **kwargs):
        if command[1:3] == ["rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(command, 0, "a" * 40 + "\n", "")
        if command[1:3] == ["ls-files", "--error-unmatch"]:
            return subprocess.CompletedProcess(
                command, 0, "\n".join(self.source_paths), ""
            )
        if command[1:3] == ["status", "--porcelain"]:
            return subprocess.CompletedProcess(command, 0, self.git_status, "")
        return subprocess.CompletedProcess(command, 1, "", "")

    def tearDown(self):
        self.temporary.cleanup()

    def _write_authorization(self):
        (self.control / "authorization.json").write_text(
            json.dumps(self.authorization), encoding="utf-8"
        )

    def _evaluate(self):
        return pilot_gate.evaluate_gate(
            self.control,
            self.data,
            self.output,
            self.models,
            repo_root=self.repo,
            acl_check=lambda _path: self.acl_status,
            removable_check=lambda _path: self.removable,
            git_runner=self._git_runner,
        )

    def _assert_category(self, category):
        _, errors = self._evaluate()
        self.assertIn(category, errors)

    def test_complete_generated_authorization_passes(self):
        counts, errors = self._evaluate()
        self.assertEqual(errors, {})
        self.assertEqual(counts, {"participants": 10, "photos": 60})

    def test_authorization_and_approval_fail_closed(self):
        cases = (
            ("authorization_not_active", {"status": "suspended"}),
            ("approval_references_incomplete", {"partner_approval_reference": "<TODO>"}),
            ("approval_references_incomplete", {"protocol_version": "0.2"}),
            (
                "retention_expired_or_invalid",
                {"retention_until": (date.today() - timedelta(days=1)).isoformat()},
            ),
            ("git_commit_mismatch", {"approved_git_commit": "b" * 40}),
            (
                "approval_document_hash_mismatch",
                {"approval_document_sha256": "0" * 64},
            ),
        )
        for category, update in cases:
            with self.subTest(category=category, update=update):
                original = self.authorization.copy()
                self.authorization.update(update)
                self._write_authorization()
                self._assert_category(category)
                self.authorization = original
                self._write_authorization()

    def test_source_hashes_normalize_crlf_and_reject_each_changed_file(self):
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            lf_copy = Path(directory) / "lf.py"
            crlf_copy = Path(directory) / "crlf.py"
            lf_copy.write_bytes(b"line one\nline two\n")
            crlf_copy.write_bytes(b"line one\r\nline two\r\n")
            self.assertEqual(
                pilot_gate._sha256_lf(lf_copy),
                pilot_gate._sha256_lf(crlf_copy),
            )
        for relative_name in self.source_paths:
            path = self.repo / relative_name
            original = path.read_bytes()
            with self.subTest(path=relative_name):
                path.write_bytes(original + b"changed")
                self._assert_category("source_file_hash_mismatch")
                path.write_bytes(original)

    def test_source_manifest_requires_clean_tracked_set_and_rejects_extra_files(self):
        self.git_status = " M scripts/face_eval.py"
        self._assert_category("source_files_modified")
        self.git_status = ""

        extra_file = self.repo / "face_auth" / "CANARY_EXTRA.py"
        extra_file.write_text("synthetic extra module\n", encoding="utf-8")
        _, errors = self._evaluate()
        self.assertIn("source_manifest_mismatch", errors)
        extra_file.unlink()

    def test_source_manifest_must_list_exact_files(self):
        self.authorization["approved_source_files"].pop()
        self._write_authorization()
        self._assert_category("source_manifest_mismatch")

    def test_approval_documents_must_match_recorded_hashes(self):
        self.approval_document.write_bytes(b"changed synthetic approval document")
        self._assert_category("approval_document_hash_mismatch")

    def test_model_hashes_must_match_for_both_model_stacks(self):
        model_file = self.models / "models" / "auraface" / "glintr100.onnx"
        model_file.write_bytes(b"tampered synthetic model")
        self._assert_category("model_hash_mismatch")
        del self.authorization["model_root_files"][
            "models/yunet/face_detection_yunet_2026may.onnx"
        ]
        self._write_authorization()
        self._assert_category("model_hash_manifest_invalid")

    def test_consent_withdrawal_missing_entry_and_unexpected_entry_fail(self):
        self.register["participants"][0]["withdrawn"] = True
        (self.control / "consent-register.json").write_text(
            json.dumps(self.register), encoding="utf-8"
        )
        self._assert_category("withdrawn_consent")

        self.register["participants"][0]["withdrawn"] = False
        self.register["participants"].pop()
        (self.control / "consent-register.json").write_text(
            json.dumps(self.register), encoding="utf-8"
        )
        self._assert_category("missing_consent_entry")

        extra = {
            "code": "P-BEEF0000",
            "consent_date": date.today().isoformat(),
            "form_version": "0.1",
            "withdrawn": False,
        }
        self.register["participants"].append(extra)
        (self.control / "consent-register.json").write_text(
            json.dumps(self.register), encoding="utf-8"
        )
        self._assert_category("consent_entry_without_folder")

    def test_session_manifest_requires_every_image_and_two_sessions(self):
        self.sessions[next(iter(self.sessions))].pop(
            next(iter(self.images[next(iter(self.images))]))
        )
        (self.control / "sessions.json").write_text(
            json.dumps(self.sessions), encoding="utf-8"
        )
        self._assert_category("invalid_session_manifest")

        code = next(iter(self.sessions))
        for filename in self.images[code]:
            self.sessions[code][filename] = "CANARY_ONE_SESSION"
        (self.control / "sessions.json").write_text(
            json.dumps(self.sessions), encoding="utf-8"
        )
        self._assert_category("insufficient_sessions_per_participant")

    def test_acl_must_be_verified_and_restricted(self):
        self.acl_status = "unverified"
        self._assert_category("data_acl_unverified")
        self.acl_status = "not_restricted"
        self._assert_category("data_acl_not_restricted")

    def test_location_sync_removable_and_non_image_checks_fail(self):
        self.removable = True
        self._assert_category("removable_data_drive")
        self.removable = False

        (self.data / "CANARY_METADATA.txt").write_text("not an image", encoding="utf-8")
        self._assert_category("non_image_file")
        (self.data / "CANARY_METADATA.txt").unlink()

        original_root = pilot_gate._is_sync_root
        with patch.object(pilot_gate, "_is_sync_root", return_value=True):
            self._assert_category("synced_data_location")
        with patch.object(pilot_gate, "_is_sync_root", wraps=original_root):
            _, errors = pilot_gate.evaluate_gate(
                self.control,
                self.data,
                self.data / "inside-output",
                self.models,
                repo_root=self.repo,
                acl_check=lambda _path: self.acl_status,
                removable_check=lambda _path: False,
            )
        self.assertIn("invalid_output_location", errors)

        _, errors = pilot_gate.evaluate_gate(
            self.control,
            self.repo / "scripts",
            self.output,
            self.models,
            repo_root=self.repo,
            acl_check=lambda _path: "restricted",
            removable_check=lambda _path: False,
        )
        self.assertIn("invalid_data_location", errors)

    def test_control_output_and_model_locations_must_be_separate(self):
        (self.repo / "control").mkdir()
        (self.repo / "models").mkdir()
        cases = (
            (
                self.repo / "control",
                self.data,
                self.output,
                self.models,
                "invalid_control_location",
            ),
            (
                self.data,
                self.data,
                self.output,
                self.models,
                "control_data_not_separate",
            ),
            (
                self.control,
                self.data,
                self.repo / "output",
                self.models,
                "invalid_output_location",
            ),
            (
                self.control,
                self.data,
                self.output,
                self.repo / "models",
                "invalid_model_root",
            ),
        )
        for control, data, output, models, category in cases:
            with self.subTest(category=category):
                _, errors = pilot_gate.evaluate_gate(
                    control,
                    data,
                    output,
                    models,
                    repo_root=self.repo,
                    acl_check=lambda _path: "restricted",
                    removable_check=lambda _path: False,
                )
                self.assertIn(category, errors)

    def test_invalid_participant_folder_is_rejected(self):
        (self.data / "CANARY_INVALID_CODE").mkdir()
        _, errors = self._evaluate()
        self.assertIn("invalid_participant_code", errors)

    def test_icacls_parser_rejects_other_principals_and_unreadable_acl(self):
        current = r"TESTHOST\pilot-user"
        status, counts = pilot_gate._parse_icacls(
            f"{current}:(OI)(CI)(F)\n", current
        )
        self.assertEqual(status, "PASS")
        self.assertEqual(counts["principals"], 1)

        for output, expected in (
            (
                f"{current}:(OI)(CI)(F)\nEveryone:(RX)\n",
                "FAIL",
            ),
            (f"{current}:(I)(F)\n", "FAIL"),
            ("", "UNVERIFIED"),
            ("Access is denied.\n", "UNVERIFIED"),
            ("Erfolgreich verarbeitete Dateien: 1\n", "UNVERIFIED"),
        ):
            with self.subTest(expected=expected):
                status, _ = pilot_gate._parse_icacls(output, current)
                self.assertEqual(status, expected)

        status, counts = pilot_gate._parse_icacls(
            f"{current}:(OI)(CI)(F)\nDOMAIN\\other:(RX)\n", current
        )
        self.assertEqual(status, "FAIL")
        self.assertEqual(counts["unexpected"], 1)

        status, _ = pilot_gate._parse_icacls(
            f"{current}:(OI)(CI)(R)\n", r"TESTHOST\another-user"
        )
        self.assertEqual(status, "FAIL")

    def test_check_acl_command_prints_only_status_and_counts(self):
        output = io.StringIO()
        with (
            patch.object(
                pilot_gate,
                "_data_acl_check",
                return_value=(
                    "PASS",
                    {"entries": 2, "principals": 1, "inherited": 0, "unexpected": 0},
                ),
            ),
            redirect_stdout(output),
        ):
            result = pilot_gate.main(["--check-acl", str(self.data)])
        self.assertEqual(result, 0)
        self.assertEqual(
            output.getvalue().strip(),
            "PASS entries=2 principals=1 inherited=0 unexpected=0",
        )
        self.assertNotIn("PILOT_CANARY", output.getvalue())

    def test_optional_expected_principal_must_match_current_user(self):
        current = r"TESTHOST\pilot-user"

        def fake_run(command, **kwargs):
            if command[0] == "whoami":
                return subprocess.CompletedProcess(
                    command, 0, f'"{current}","S-1-5-21-1"\n', ""
                )
            if command[0] == "icacls":
                return subprocess.CompletedProcess(
                    command, 0, f"{current}:(OI)(CI)(F)\n", ""
                )
            raise AssertionError("Unexpected subprocess command")

        with patch.object(pilot_gate.subprocess, "run", side_effect=fake_run):
            status, counts = pilot_gate._data_acl_check(self.data, current)
        self.assertEqual(status, "PASS")
        self.assertEqual(counts["principals"], 1)

        with patch.object(pilot_gate.subprocess, "run", side_effect=fake_run):
            status, counts = pilot_gate._data_acl_check(
                self.data, r"TESTHOST\another-user"
            )
        self.assertEqual(status, "FAIL")
        self.assertEqual(counts["unexpected"], 1)

    def test_cli_prints_counts_only_and_rejects_bypass_argument(self):
        identity_markers = [
            "PILOT_CANARY",
            "CANARY_APPROVAL_REF",
            "CANARY_DPO_REF",
            "CANARY_SESSION_A",
            "CANARY_FRAME_",
            *self.participant_codes,
        ]
        arguments = [
            "--control-folder",
            str(self.control),
            "--data-folder",
            str(self.data),
            "--output-folder",
            str(self.output),
            "--model-root",
            str(self.models),
        ]
        output = io.StringIO()
        with (
            patch.object(
                pilot_gate,
                "_data_acl_check",
                return_value=("PASS", {"entries": 1, "principals": 1}),
            ),
            patch.object(pilot_gate, "_drive_is_removable", return_value=False),
            patch.object(pilot_gate, "REPO_ROOT", self.repo),
            patch.object(pilot_gate.subprocess, "run", side_effect=self._git_runner),
            redirect_stdout(output),
        ):
            result = pilot_gate.main(arguments)
        self.assertEqual(result, 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["counts"], {"participants": 10, "photos": 60})
        self.assertEqual(payload["errors"], {})
        for marker in identity_markers:
            self.assertNotIn(marker, output.getvalue())

        bypass_output = io.StringIO()
        with redirect_stdout(bypass_output):
            bypass_result = pilot_gate.main(arguments + ["--bypass"])
        self.assertEqual(bypass_result, 2)
        self.assertIn('"invalid_arguments":1', bypass_output.getvalue())
        for marker in identity_markers:
            self.assertNotIn(marker, bypass_output.getvalue())


if __name__ == "__main__":
    unittest.main()
