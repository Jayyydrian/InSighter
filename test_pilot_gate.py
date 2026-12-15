import hashlib
import io
import json
from pathlib import Path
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
            self.control,
            self.data,
            self.output,
            self.models,
        ):
            folder.mkdir(parents=True, exist_ok=True)
        self.evaluator = self.repo / "scripts" / "face_eval.py"
        self.evaluator.write_text("synthetic evaluator\n", encoding="utf-8")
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
        self.authorization = {
            "status": "active",
            "protocol_version": "0.1",
            "partner_approval_reference": "CANARY_APPROVAL_REF",
            "dpo_review_reference": "CANARY_DPO_REF",
            "approval_date": date.today().isoformat(),
            "retention_until": (date.today() + timedelta(days=30)).isoformat(),
            "approved_evaluator_sha256": hashlib.sha256(
                self.evaluator.read_bytes()
            ).hexdigest(),
            "model_root_files": model_hashes,
        }
        self._write_authorization()
        self.acl_status = "restricted"
        self.removable = False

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
            ("evaluator_hash_mismatch", {"approved_evaluator_sha256": "0" * 64}),
        )
        for category, update in cases:
            with self.subTest(category=category, update=update):
                original = self.authorization.copy()
                self.authorization.update(update)
                self._write_authorization()
                self._assert_category(category)
                self.authorization = original
                self._write_authorization()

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
        allowed, parsed = pilot_gate._parse_icacls(
            f"{current}:(OI)(CI)(F)\n",
            current,
            "S-1-5-21-1",
        )
        self.assertTrue(parsed)
        self.assertTrue(allowed)

        allowed, parsed = pilot_gate._parse_icacls(
            r"C:\PILOT_DATA TESTHOST\pilot-user:(OI)(CI)(F)"
            + "\n"
            + r"    TESTHOST\pilot-user:(I)(F)",
            current,
            "S-1-5-21-1",
            path_prefix=r"C:\PILOT_DATA",
        )
        self.assertTrue(parsed)
        self.assertTrue(allowed)

        allowed, parsed = pilot_gate._parse_icacls(
            f"{current}:(R)\nBUILTIN\\Users:(RX)\n",
            current,
            "S-1-5-21-1",
        )
        self.assertFalse(parsed)
        self.assertFalse(allowed)
        allowed, parsed = pilot_gate._parse_icacls(
            r"TESTHOST\pilot-user:(F)" + "\n" + r"TESTHOST\unresolved:(R)",
            current,
            "S-1-5-21-1",
            principal_sid_lookup=lambda principal: (
                "S-1-5-21-1" if principal == current else None
            ),
        )
        self.assertFalse(parsed)
        self.assertFalse(allowed)

        allowed, parsed = pilot_gate._parse_icacls(
            "TESTHOST\\pilot-user:(F)\nTESTHOST\\other-user:(R)",
            current,
            "S-1-5-21-1",
            principal_sid_lookup=lambda principal: (
                "S-1-5-21-1" if principal == current else "S-1-5-21-2"
            ),
        )
        self.assertTrue(parsed)
        self.assertFalse(allowed)
        self.assertEqual(
            pilot_gate._parse_icacls("Successfully processed 1 files", current, "S-1"),
            (False, False),
        )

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
            patch.object(pilot_gate, "_data_acl_status", return_value="restricted"),
            patch.object(pilot_gate, "_drive_is_removable", return_value=False),
            patch.object(pilot_gate, "REPO_ROOT", self.repo),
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
