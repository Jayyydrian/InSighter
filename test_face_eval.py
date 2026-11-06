import contextlib
from collections import Counter
import io
import socket
import tempfile
import unittest
from pathlib import Path

from scripts import face_eval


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
            with self.assertRaisesRegex(ValueError, "output_matches_group_map"):
                face_eval.validate_group_map_location(group_map, data, group_map)
            with self.assertRaisesRegex(ValueError, "invalid_group_map"):
                face_eval._read_group_map(group_map, {"person-2"})

    def test_group_metrics_emit_only_group_labels_and_aggregate_counts(self):
        heldout = {
            "person-1": [{"embedding": (0.99, 0.1)}],
            "person-2": [{"embedding": (0.1, 0.99)}],
        }
        templates = {
            "person-1": (1.0, 0.0),
            "person-2": (0.0, 1.0),
        }
        result = face_eval._group_metrics(
            heldout,
            templates,
            0.5,
            {"person-1": "group-a", "person-2": "group-b"},
            {
                "person-1": {"decoded_images": 6, "no_face_detected": 2},
                "person-2": {"decoded_images": 6, "no_face_detected": 1},
            },
        )
        self.assertEqual(set(result), {"group-a", "group-b"})
        self.assertEqual(result["group-a"]["participant_count"], 1)
        self.assertEqual(result["group-a"]["detection_counts"]["no_face_detected"], 2)
        self.assertNotIn("person-1", repr(result))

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
        self.assertEqual(rates["far_wilson_95_ci"]["confidence"], 0.95)
        self.assertEqual(rates["frr_wilson_95_ci"]["confidence"], 0.95)
        self.assertGreater(rates["far_wilson_95_ci"]["upper"], 0)
        eer = face_eval._eer_report([0.8] * 10, [0.2] * 10)
        self.assertEqual(eer["genuine_pair_count"], 10)
        self.assertEqual(eer["impostor_pair_count"], 10)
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
        for person_index, person in enumerate(("person-a", "person-b")):
            people[person] = [
                {
                    "content_hash": f"{person}-{index}",
                    "embedding": (
                        (1.0, 0.0)
                        if person_index == 0
                        else (0.0, 1.0)
                    ),
                    "yaw": float(index),
                    "split": "calibration" if index < 5 else "heldout",
                }
                for index in range(6)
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
        self.assertEqual(threshold["minimum_resolvable_far"], 0.1)
        self.assertIsNone(threshold["threshold"])
        self.assertIsNotNone(threshold["highest_calibration_impostor_score"])
        self.assertIsNotNone(threshold["highest_heldout_impostor_score"])
        self.assertEqual(result["photo_allocation"]["template_source_photo_count"], 8)
        self.assertEqual(result["photo_allocation"]["heldout_probe_photo_count"], 2)
        self.assertEqual(result["photo_allocation"]["template_probe_overlap_count"], 0)
        self.assertNotIn("person-a", repr(result["photo_allocation"]))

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

    def test_duplicate_photo_hashes_are_kept_in_one_split(self):
        hashes = [f"image-{index}" for index in range(6)]
        split = face_eval._split_image_hashes(hashes + [hashes[0]])
        self.assertEqual(split[hashes[0]], split[hashes[0]])
        self.assertEqual(sum(value == "calibration" for value in split.values()), 5)
        self.assertEqual(sum(value == "heldout" for value in split.values()), 1)
        self.assertEqual(
            face_eval._split_image_hashes(["duplicate"] * 6),
            {"duplicate": "ineligible"},
        )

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
