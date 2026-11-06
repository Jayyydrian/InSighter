import hashlib
import io
import math
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

import database
from face_auth.crypto import (
    decrypt_embedding,
    derive_face_template_key,
    encrypt_embedding,
    require_face_key,
)
from face_auth.download_models import (
    ARTIFACTS,
    PROJECT_ROOT,
    Artifact,
    _download_verified,
    download_models,
)
from face_auth.errors import (
    FaceDependenciesMissing,
    FaceTemplateIntegrityError,
    ModelAssetsMissing,
    ModelMismatchError,
    MissingThresholdError,
)
from face_auth.matching import (
    EMBEDDING_DIMENSION,
    ThresholdRegistry,
    cosine_similarity,
    match_template,
    normalize_embedding,
)
from face_auth.parity import ComparisonPair, compare_provider_embeddings
from face_auth.providers import (
    CPU_PROVIDER,
    CUDA_PROVIDER,
    create_with_provider_fallback,
    select_providers,
)
from face_auth.recognizers import (
    AURAFACE_MODEL_ID,
    AURAFACE_SHA256,
    BUFFALO_ARCHIVE_SHA256,
    AuraFaceYuNetRecognizer,
    InsightFaceBuffaloRecognizer,
    _require_module,
    _preload_cuda_dlls,
    _validate_auraface_session,
)
from face_auth.store import FaceTemplateStore
from face_auth.types import ModelMetadata, StoredTemplate
from scripts.rotate_face_key import rotate_face_key


MODEL_SHA256 = "a" * 64
CPU_MODEL = ModelMetadata(
    "auraface_yunet", "test-version", MODEL_SHA256, CPU_PROVIDER
)
GPU_MODEL = ModelMetadata(
    "auraface_yunet", "test-version", MODEL_SHA256, CUDA_PROVIDER
)
FACE_KEY = "test-dedicated-face-key-at-least-thirty-two-bytes"


def _basis(index=0):
    vector = np.zeros(EMBEDDING_DIMENSION, dtype=np.float32)
    vector[index] = np.float32(1)
    return tuple(float(value) for value in vector)


class EmbeddingMatchingTests(unittest.TestCase):
    def test_normalize_embedding_returns_unit_float32_values(self):
        source = [0.0] * EMBEDDING_DIMENSION
        source[0] = 3.0
        source[1] = 4.0

        normalized = normalize_embedding(source)

        self.assertAlmostEqual(math.sqrt(sum(value * value for value in normalized)), 1.0)
        self.assertAlmostEqual(normalized[0], 0.6)
        self.assertAlmostEqual(normalized[1], 0.8)
        self.assertTrue(all(isinstance(value, float) for value in normalized))

    def test_cosine_similarity_uses_normalized_embeddings(self):
        left = [0.0] * EMBEDDING_DIMENSION
        right = [0.0] * EMBEDDING_DIMENSION
        left[0] = 2.0
        right[0] = 5.0

        self.assertEqual(cosine_similarity(left, right), 1.0)

    def test_cosine_similarity_rejects_float32_norm_overflow(self):
        oversized = [0.0] * EMBEDDING_DIMENSION
        oversized[0] = 3e38

        with self.assertRaisesRegex(ValueError, "finite"):
            cosine_similarity(oversized, oversized)

    def test_embedding_dimension_and_finite_values_are_required(self):
        with self.assertRaisesRegex(ValueError, "exactly 512"):
            normalize_embedding([1.0, 0.0])

        invalid = [0.0] * EMBEDDING_DIMENSION
        invalid[4] = float("nan")
        with self.assertRaisesRegex(ValueError, "finite"):
            normalize_embedding(invalid)

    def test_zero_embedding_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "positive finite norm"):
            normalize_embedding([0.0] * EMBEDDING_DIMENSION)

    def test_thresholds_are_model_and_provider_specific(self):
        thresholds = ThresholdRegistry(
            {
                ("auraface_yunet", CPU_PROVIDER): 0.7,
                ("auraface_yunet", CUDA_PROVIDER): 0.8,
            }
        )

        self.assertEqual(thresholds.get("auraface_yunet", CPU_PROVIDER), 0.7)
        self.assertEqual(thresholds.get("auraface_yunet", CUDA_PROVIDER), 0.8)
        with self.assertRaises(MissingThresholdError):
            thresholds.get("buffalo_l", CPU_PROVIDER)

    def test_thresholds_reject_invalid_values(self):
        for value in (-0.01, 1.01, float("nan"), float("inf"), True):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    ThresholdRegistry({("model", CPU_PROVIDER): value})

    def test_matching_allows_enrollment_and_verification_across_providers(self):
        template = StoredTemplate(15, _basis(), CPU_MODEL)
        thresholds = ThresholdRegistry(
            {("auraface_yunet", CUDA_PROVIDER): 0.99}
        )

        result = match_template(_basis(), template, GPU_MODEL, thresholds)

        self.assertTrue(result.matched)
        self.assertEqual(result.score, 1.0)
        self.assertEqual(result.threshold, 0.99)

    def test_matching_refuses_a_different_model_fingerprint(self):
        template = StoredTemplate(15, _basis(), CPU_MODEL)
        different_model = ModelMetadata(
            CPU_MODEL.model_id,
            CPU_MODEL.version,
            "b" * 64,
            CUDA_PROVIDER,
        )

        with self.assertRaises(ModelMismatchError):
            match_template(
                _basis(),
                template,
                different_model,
                ThresholdRegistry({("auraface_yunet", CUDA_PROVIDER): 0.99}),
            )

    def test_model_metadata_requires_a_sha256_fingerprint(self):
        with self.assertRaisesRegex(ValueError, "64 lowercase"):
            ModelMetadata("model", "version", "not-a-hash", CPU_PROVIDER)


class TemplateEncryptionTests(unittest.TestCase):
    def setUp(self):
        self.face_login_environment = patch.dict(
            os.environ,
            {"INSIGHTER_FACE_LOGIN": "1"},
        )
        self.face_login_environment.start()

    def tearDown(self):
        self.face_login_environment.stop()

    def test_template_key_is_stable_and_derived_from_the_face_key(self):
        derived = derive_face_template_key(FACE_KEY)

        self.assertEqual(derived, derive_face_template_key(FACE_KEY))
        self.assertEqual(len(derived), 32)
        self.assertNotEqual(derived, FACE_KEY.encode("utf-8"))
        with self.assertRaises(ValueError):
            derive_face_template_key(b"short")

    def test_face_key_is_independent_of_signing_key_rotation(self):
        source = [0.0] * EMBEDDING_DIMENSION
        source[0] = 1.0
        with patch.dict(
            os.environ,
            {
                "INSIGHTER_FACE_KEY": FACE_KEY,
                "INSIGHTER_SECRET_KEY": "first-signing-key-not-used-for-face-data",
            },
        ):
            ciphertext = encrypt_embedding(2, tuple(source), CPU_MODEL, require_face_key())

        with patch.dict(
            os.environ,
            {
                "INSIGHTER_FACE_KEY": FACE_KEY,
                "INSIGHTER_SECRET_KEY": "rotated-signing-key-not-used-for-face-data",
            },
        ):
            result = decrypt_embedding(
                2,
                ciphertext,
                CPU_MODEL,
                require_face_key(),
            )

        self.assertEqual(cosine_similarity(result, source), 1.0)

    def test_missing_face_key_never_falls_back_to_signing_key(self):
        with patch.dict(
            os.environ,
            {"INSIGHTER_SECRET_KEY": "signing-key-that-must-not-be-used"},
            clear=True,
        ):
            with self.assertRaisesRegex(
                RuntimeError,
                "Set INSIGHTER_FACE_KEY when INSIGHTER_FACE_LOGIN=1",
            ):
                require_face_key()

    def test_face_key_rotation_script_backs_up_and_reencrypts_templates(self):
        original_database_path = database.DB_PATH
        with tempfile.TemporaryDirectory(prefix="face-key-rotation-test-") as directory:
            database_path = Path(directory) / "throwaway.sqlite3"
            backup_path = Path(directory) / "throwaway.sqlite3.backup"
            database.DB_PATH = str(database_path)
            try:
                store = FaceTemplateStore(database.connect)
                store.save(42, _basis(), CPU_MODEL, FACE_KEY)

                result_backup, count = rotate_face_key(
                    FACE_KEY,
                    "new-dedicated-face-key-at-least-thirty-two-bytes",
                    backup_path=backup_path,
                )

                self.assertEqual(result_backup, backup_path)
                self.assertTrue(backup_path.is_file())
                self.assertEqual(count, 1)
                rotated = store.load(
                    42,
                    CPU_MODEL,
                    "new-dedicated-face-key-at-least-thirty-two-bytes",
                )
                self.assertIsNotNone(rotated)
                self.assertEqual(cosine_similarity(rotated.embedding, _basis()), 1.0)

                backup_store = FaceTemplateStore(
                    lambda: sqlite3.connect(backup_path)
                )
                original = backup_store.load(42, CPU_MODEL, FACE_KEY)
                self.assertIsNotNone(original)
                self.assertEqual(cosine_similarity(original.embedding, _basis()), 1.0)
                with self.assertRaises(FaceTemplateIntegrityError):
                    store.load(42, CPU_MODEL, FACE_KEY)
            finally:
                database.DB_PATH = original_database_path

    def test_encrypted_embedding_round_trips_as_float32(self):
        source = [0.0] * EMBEDDING_DIMENSION
        source[0] = 3.0
        source[1] = 4.0
        encrypted = encrypt_embedding(2, tuple(source), CPU_MODEL, FACE_KEY)

        result = decrypt_embedding(2, encrypted, CPU_MODEL, FACE_KEY)

        self.assertAlmostEqual(result[0], 0.6)
        self.assertAlmostEqual(result[1], 0.8)
        self.assertTrue(encrypted.startswith(b"ISFT\x01"))
        self.assertNotIn(np.asarray(result, dtype=np.float32).tobytes(), encrypted)

    def test_encryption_uses_a_fresh_nonce(self):
        embedding = _basis()

        first = encrypt_embedding(2, embedding, CPU_MODEL, FACE_KEY)
        second = encrypt_embedding(2, embedding, CPU_MODEL, FACE_KEY)

        self.assertNotEqual(first, second)

    def test_decryption_rejects_wrong_key_user_and_model(self):
        encrypted = encrypt_embedding(2, _basis(), CPU_MODEL, FACE_KEY)
        different_model = ModelMetadata(
            CPU_MODEL.model_id, "different-version", CPU_MODEL.sha256, CPU_PROVIDER
        )

        for user_id, model, key in (
            (2, CPU_MODEL, "another-dedicated-face-key-at-least-32-bytes"),
            (3, CPU_MODEL, FACE_KEY),
            (2, different_model, FACE_KEY),
        ):
            with self.subTest(user_id=user_id, model=model.version):
                with self.assertRaisesRegex(
                    FaceTemplateIntegrityError,
                    "INSIGHTER_FACE_KEY may be wrong or changed"
                    if key != FACE_KEY
                    else "could not be decrypted",
                ):
                    decrypt_embedding(user_id, encrypted, model, key)

    def test_template_store_persists_only_encrypted_embeddings(self):
        with tempfile.TemporaryDirectory(prefix="face-template-test-") as directory:
            database_path = Path(directory) / "templates.sqlite3"

            def connect():
                return sqlite3.connect(database_path)

            store = FaceTemplateStore(connect)
            store.save(7, _basis(), CPU_MODEL, FACE_KEY)
            loaded = store.load(7, GPU_MODEL, FACE_KEY)

            self.assertIsNotNone(loaded)
            self.assertEqual(loaded.user_id, 7)
            self.assertEqual(loaded.model.provider, CPU_PROVIDER)
            self.assertEqual(cosine_similarity(loaded.embedding, _basis()), 1.0)

            connection = connect()
            try:
                row = connection.execute(
                    "SELECT ciphertext FROM face_templates WHERE user_id = ?",
                    (7,),
                ).fetchone()
                columns = {
                    item[1]
                    for item in connection.execute(
                        "PRAGMA table_info(face_templates)"
                    )
                }
            finally:
                connection.close()

            self.assertNotIn("username", columns)
            self.assertNotIn("embedding", columns)
            self.assertNotIn(np.asarray(_basis(), dtype=np.float32).tobytes(), row[0])
            self.assertEqual(
                {path.name for path in Path(directory).iterdir()},
                {"templates.sqlite3"},
            )

    def test_template_store_refuses_a_different_model_and_supports_delete(self):
        with tempfile.TemporaryDirectory(prefix="face-template-test-") as directory:
            database_path = Path(directory) / "templates.sqlite3"
            store = FaceTemplateStore(lambda: sqlite3.connect(database_path))
            store.save(9, _basis(), CPU_MODEL, FACE_KEY)
            mismatch = ModelMetadata(
                CPU_MODEL.model_id,
                "new-version",
                CPU_MODEL.sha256,
                CUDA_PROVIDER,
            )

            with self.assertRaises(ModelMismatchError):
                store.load(9, mismatch, FACE_KEY)
            self.assertTrue(store.delete(9))
            self.assertFalse(store.delete(9))
            self.assertIsNone(store.load(9, CPU_MODEL, FACE_KEY))


class ProviderSelectionTests(unittest.TestCase):
    def test_cuda_provider_preloads_runtime_dlls_from_site_packages(self):
        runtime = SimpleNamespace(preload_dlls=Mock())

        _preload_cuda_dlls(runtime, (CUDA_PROVIDER, CPU_PROVIDER))

        runtime.preload_dlls.assert_called_once_with(directory="")

    def test_cpu_provider_does_not_preload_cuda_dlls(self):
        runtime = SimpleNamespace(preload_dlls=Mock())

        _preload_cuda_dlls(runtime, (CPU_PROVIDER,))

        runtime.preload_dlls.assert_not_called()

    def test_missing_cuda_preloader_fails_explicitly(self):
        with self.assertRaisesRegex(RuntimeError, "does not expose"):
            _preload_cuda_dlls(SimpleNamespace(), (CUDA_PROVIDER, CPU_PROVIDER))

    def test_unavailable_cuda_is_an_explicit_cpu_fallback(self):
        with self.assertLogs("face_auth.providers", level="WARNING") as logs:
            selected = select_providers(
                (CUDA_PROVIDER, CPU_PROVIDER),
                (CPU_PROVIDER,),
            )

        self.assertEqual(selected, (CPU_PROVIDER,))
        self.assertIn("CUDAExecutionProvider is unavailable", logs.output[0])

    def test_cuda_initialization_exception_retries_on_cpu_with_warning(self):
        calls = []

        def factory(providers):
            calls.append(tuple(providers))
            if providers[0] == CUDA_PROVIDER:
                raise RuntimeError("synthetic CUDA initialization failure")
            return {"provider": providers[0]}

        with self.assertLogs("face_auth.providers", level="WARNING") as logs:
            result, provider = create_with_provider_fallback(
                factory,
                (CUDA_PROVIDER, CPU_PROVIDER),
                (CUDA_PROVIDER, CPU_PROVIDER),
                lambda instance: instance["provider"],
            )

        self.assertEqual(calls, [(CUDA_PROVIDER, CPU_PROVIDER), (CPU_PROVIDER,)])
        self.assertEqual(result["provider"], CPU_PROVIDER)
        self.assertEqual(provider, CPU_PROVIDER)
        self.assertTrue(any("retrying on CPU" in line for line in logs.output))

    def test_runtime_cpu_fallback_is_not_silent(self):
        with self.assertLogs("face_auth.providers", level="WARNING") as logs:
            instance, provider = create_with_provider_fallback(
                lambda providers: {
                    "provider": CPU_PROVIDER
                    if CUDA_PROVIDER in providers
                    else providers[0]
                },
                (CUDA_PROVIDER, CPU_PROVIDER),
                (CUDA_PROVIDER, CPU_PROVIDER),
                lambda value: value["provider"],
            )

        self.assertEqual(instance["provider"], CPU_PROVIDER)
        self.assertEqual(provider, CPU_PROVIDER)
        self.assertTrue(any("fell back to CPU" in line for line in logs.output))

    def test_invalid_provider_configuration_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "CPUExecutionProvider"):
            select_providers((CUDA_PROVIDER,), (CUDA_PROVIDER, CPU_PROVIDER))
        with self.assertRaisesRegex(ValueError, "Providers must explicitly"):
            select_providers(("UnknownExecutionProvider", CPU_PROVIDER), ())


class ProviderParityTests(unittest.TestCase):
    def test_parity_reports_embedding_differences_and_decision_flips(self):
        reference = np.zeros((2, EMBEDDING_DIMENSION), dtype=np.float32)
        candidate = np.zeros_like(reference)
        reference[0, 0] = 1.0
        reference[1, :2] = (0.6, 0.8)
        candidate[0, 0] = 1.0
        second_x = np.float32(0.601)
        candidate[1, :2] = (
            second_x,
            np.sqrt(np.float32(1.0) - second_x * second_x),
        )

        report = compare_provider_embeddings(
            reference,
            candidate,
            (ComparisonPair(0, 1),),
            reference_threshold=0.6,
            candidate_threshold=0.602,
        )

        self.assertEqual(report.count, 2)
        self.assertGreaterEqual(report.min_cosine_similarity, 0.999)
        self.assertGreaterEqual(report.mean_cosine_similarity, 0.999)
        self.assertGreater(report.max_absolute_difference, 0)
        self.assertEqual(len(report.decision_flips), 1)
        self.assertTrue(report.decision_flips[0].reference_match)
        self.assertFalse(report.decision_flips[0].candidate_match)

    def test_parity_requires_matching_nonempty_batches(self):
        with self.assertRaisesRegex(ValueError, "same non-zero number"):
            compare_provider_embeddings((), (), (), 0.5, 0.5)
        with self.assertRaisesRegex(ValueError, "same non-zero number"):
            compare_provider_embeddings((_basis(),), (), (), 0.5, 0.5)

    def test_parity_rejects_out_of_range_comparison_indices(self):
        with self.assertRaisesRegex(IndexError, "outside the embedding batch"):
            compare_provider_embeddings(
                (_basis(),),
                (_basis(),),
                (ComparisonPair(0, 1),),
                0.5,
                0.5,
            )


class OptionalRecognizerAndDownloadTests(unittest.TestCase):
    def test_recognizer_module_import_does_not_import_optional_face_packages(self):
        import face_auth.recognizers as recognizers

        self.assertTrue(hasattr(recognizers, "InsightFaceBuffaloRecognizer"))
        self.assertTrue(hasattr(recognizers, "AuraFaceYuNetRecognizer"))

    def test_missing_optional_dependency_is_reported_explicitly(self):
        with patch(
            "face_auth.recognizers.importlib.import_module",
            side_effect=ImportError("synthetic missing package"),
        ):
            with self.assertRaises(FaceDependenciesMissing):
                _require_module("insightface.app")

    def test_missing_buffalo_assets_fail_before_faceanalysis_can_load(self):
        with tempfile.TemporaryDirectory(prefix="face-no-auto-download-") as directory:
            with patch(
                "face_auth.recognizers._prepare_buffalo_analysis"
            ) as factory:
                with self.assertRaises(ModelAssetsMissing):
                    InsightFaceBuffaloRecognizer(
                        directory,
                        providers=(CPU_PROVIDER,),
                    )

        factory.assert_not_called()

    def test_model_artifacts_have_pinned_external_sha256_sources(self):
        self.assertEqual(len(BUFFALO_ARCHIVE_SHA256), 64)
        self.assertEqual(len(AURAFACE_SHA256), 64)
        self.assertEqual(ARTIFACTS["buffalo_l"].sha256, BUFFALO_ARCHIVE_SHA256)
        self.assertEqual(ARTIFACTS["auraface"].sha256, AURAFACE_SHA256)
        self.assertEqual(AURAFACE_MODEL_ID, "auraface_yunet")
        self.assertIn("huggingface.co/fal/AuraFace-v1", ARTIFACTS["auraface"].url)
        self.assertNotIn("scrfd", ARTIFACTS["auraface"].filename.lower())

    def test_auraface_session_requires_expected_float32_tensor_shapes(self):
        session = SimpleNamespace(
            get_inputs=lambda: [
                SimpleNamespace(
                    name="input",
                    type="tensor(float)",
                    shape=["batch", 3, 112, 112],
                )
            ],
            get_outputs=lambda: [
                SimpleNamespace(
                    name="embedding",
                    type="tensor(float)",
                    shape=["batch", 512],
                )
            ],
        )

        input_metadata, output_name = _validate_auraface_session(session)

        self.assertEqual(input_metadata.name, "input")
        self.assertEqual(output_name, "embedding")

    def test_auraface_session_rejects_wrong_embedding_shape(self):
        session = SimpleNamespace(
            get_inputs=lambda: [
                SimpleNamespace(
                    name="input",
                    type="tensor(float)",
                    shape=[1, 3, 112, 112],
                )
            ],
            get_outputs=lambda: [
                SimpleNamespace(
                    name="embedding",
                    type="tensor(float)",
                    shape=[1, 256],
                )
            ],
        )

        with self.assertRaisesRegex(RuntimeError, "float32 1x512"):
            _validate_auraface_session(session)

    def test_auraface_recognizer_verifies_model_files_before_loading_runtime(self):
        with tempfile.TemporaryDirectory(prefix="face-model-validation-") as directory:
            with patch(
                "face_auth.recognizers._require_module"
            ) as require_module:
                with self.assertRaises(ModelAssetsMissing):
                    AuraFaceYuNetRecognizer(directory)

        require_module.assert_not_called()

    def test_verified_downloader_accepts_only_the_expected_sha256(self):
        payload = b"synthetic model-artifact test bytes"
        artifact = Artifact(
            "test",
            "test-version",
            "artifact.onnx",
            "https://example.invalid/artifact.onnx",
            hashlib.sha256(payload).hexdigest(),
            len(payload),
            "test-only licence",
        )

        class FakeResponse(io.BytesIO):
            pass

        with tempfile.TemporaryDirectory(prefix="face-download-test-") as directory:
            destination = Path(directory) / artifact.filename
            output = io.StringIO()
            with redirect_stdout(output):
                result = _download_verified(
                    artifact,
                    destination,
                    opener=Mock(
                        side_effect=(FakeResponse(payload), FakeResponse(payload))
                    ),
                )
            self.assertEqual(result.read_bytes(), payload)
            self.assertIn(hashlib.sha256(payload).hexdigest(), output.getvalue())

            broken = Artifact(
                artifact.model_id,
                artifact.version,
                artifact.filename,
                artifact.url,
                "0" * 64,
                artifact.size,
                artifact.license_notice,
            )
            other_destination = Path(directory) / "broken.onnx"
            output = io.StringIO()
            with self.assertRaisesRegex(ValueError, "Integrity check failed"):
                with redirect_stdout(output):
                    _download_verified(
                        broken,
                        other_destination,
                        opener=Mock(
                            side_effect=(FakeResponse(payload), FakeResponse(payload))
                        ),
                    )
            self.assertIn(hashlib.sha256(payload).hexdigest(), output.getvalue())
            self.assertFalse(other_destination.exists())
            self.assertEqual(
                {path.name for path in Path(directory).iterdir()},
                {"artifact.onnx"},
            )

    def test_download_requires_license_acceptance_and_rejects_repo_paths(self):
        with tempfile.TemporaryDirectory(prefix="face-download-test-") as directory:
            root = Path(directory) / "not-created"
            with self.assertRaisesRegex(ValueError, "licence notices"):
                download_models(
                    ("buffalo_l",),
                    root,
                    accept_licenses=False,
                )
            self.assertFalse(root.exists())

        with self.assertRaisesRegex(ValueError, "outside the repository"):
            download_models(
                ("buffalo_l",),
                PROJECT_ROOT,
                accept_licenses=True,
            )

    def test_combined_download_reports_all_installed_model_directories(self):
        with tempfile.TemporaryDirectory(prefix="face-download-test-") as directory:
            root = Path(directory) / "models-root"
            with (
                patch(
                    "face_auth.download_models._download_verified",
                    side_effect=lambda *args: args[1],
                ),
                patch(
                    "face_auth.download_models._extract_buffalo_bundle",
                    return_value=root / "models" / "buffalo_l",
                ),
                patch("face_auth.download_models._write_manifest"),
                patch(
                    "face_auth.download_models._sha256_file",
                    return_value="a" * 64,
                ),
                redirect_stdout(io.StringIO()),
            ):
                installed = download_models(
                    ("buffalo_l", "auraface_yunet"),
                    root,
                    accept_licenses=True,
                )

        self.assertEqual(
            installed,
            (
                root / "models" / "buffalo_l",
                root / "models" / "auraface",
                root / "models" / "yunet",
            ),
        )

    def test_yunet_download_does_not_select_auraface(self):
        with tempfile.TemporaryDirectory(prefix="face-download-test-") as directory:
            root = Path(directory) / "models-root"
            downloaded = []

            def record_download(artifact, destination, opener=None):
                downloaded.append((artifact.model_id, destination))
                return destination

            with (
                patch(
                    "face_auth.download_models._download_verified",
                    side_effect=record_download,
                ),
                patch("face_auth.download_models._write_manifest"),
                redirect_stdout(io.StringIO()),
            ):
                installed = download_models(
                    ("yunet",),
                    root,
                    accept_licenses=True,
                )

        self.assertEqual(
            downloaded,
            [
                (
                    "yunet",
                    root
                    / "models"
                    / "yunet"
                    / "face_detection_yunet_2026may.onnx",
                )
            ],
        )
        self.assertEqual(installed, (root / "models" / "yunet",))


if __name__ == "__main__":
    unittest.main()
