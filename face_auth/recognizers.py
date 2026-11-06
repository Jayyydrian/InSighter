"""Lazy adapters for the buffalo_l reference and AuraFace/YuNet stacks."""

from abc import ABC, abstractmethod
from dataclasses import dataclass
import hashlib
import importlib
import json
import logging
from pathlib import Path
from typing import Any, Sequence

import numpy as np

from .errors import FaceDependenciesMissing, ModelAssetsMissing
from .matching import normalize_embedding
from .providers import (
    CPU_PROVIDER,
    CUDA_PROVIDER,
    create_with_provider_fallback,
)
from .types import Embedding, ModelMetadata


logger = logging.getLogger(__name__)

BUFFALO_MODEL_ID = "buffalo_l"
BUFFALO_MODEL_VERSION = "model-zoo-2026-09-03"
BUFFALO_ARCHIVE_SHA256 = (
    "80ffe37d8a5940d59a7384c201a2a38d4741f2f3c51eef46ebb28218a7b0ca2f"
)
BUFFALO_REQUIRED_FILES = frozenset(
    {
        "1k3d68.onnx",
        "2d106det.onnx",
        "det_10g.onnx",
        "genderage.onnx",
        "w600k_r50.onnx",
    }
)

AURAFACE_MODEL_ID = "auraface_yunet"
AURAFACE_REVISION = "af6d057c9b0ec4071d4c49c80e3539258798b609"
AURAFACE_SHA256 = (
    "a7933ea5330113b01c9b60351d8f4c33003f145d8470ac5f0e52ee2effe25c60"
)
YUNET_REVISION = "48b10fa505aeb51fbd127fc60a5c660040e823b7"
YUNET_SHA256 = (
    "ebafce4e3c118d6554634be5c27ab333b4c047a9a8c3faf1d7cf93101c22f0f0"
)
_AURAFACE_COMPOSITE_SHA256 = hashlib.sha256(
    f"{AURAFACE_SHA256}:{YUNET_SHA256}".encode("ascii")
).hexdigest()

DEFAULT_PROVIDERS = (CUDA_PROVIDER, CPU_PROVIDER)
_ARCFACE_TEMPLATE = np.asarray(
    (
        (38.2946, 51.6963),
        (73.5318, 51.5014),
        (56.0252, 71.7366),
        (41.5493, 92.3655),
        (70.7299, 92.2041),
    ),
    dtype=np.float32,
)


@dataclass(frozen=True)
class AlignedFace:
    image: Any
    landmarks: Any


class FaceRecognizer(ABC):
    """Interface shared by detection/alignment and embedding implementations."""

    metadata: ModelMetadata

    @abstractmethod
    def detect_align(self, image: Any) -> tuple[Any, ...]:
        raise NotImplementedError

    @abstractmethod
    def embed(self, aligned_face: Any) -> Embedding:
        raise NotImplementedError


def _read_manifest(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ModelAssetsMissing(
            f"Model manifest is missing or invalid at {path}."
        ) from exc
    if not isinstance(value, dict):
        raise ModelAssetsMissing(f"Model manifest at {path} must be an object.")
    return value


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
    except OSError as exc:
        raise ModelAssetsMissing(f"Could not read model artifact {path}.") from exc
    return digest.hexdigest()


def _verify_buffalo_bundle(model_root: Path) -> Path:
    model_dir = model_root / "models" / BUFFALO_MODEL_ID
    manifest_path = model_dir / ".face_auth_manifest.json"
    manifest = _read_manifest(manifest_path)
    if (
        manifest.get("model_id") != BUFFALO_MODEL_ID
        or manifest.get("archive_sha256") != BUFFALO_ARCHIVE_SHA256
    ):
        raise ModelAssetsMissing(
            "The buffalo_l bundle does not match the pinned official archive."
        )
    file_hashes = manifest.get("files")
    if not isinstance(file_hashes, dict) or set(file_hashes) != BUFFALO_REQUIRED_FILES:
        raise ModelAssetsMissing("The buffalo_l bundle has an incomplete file manifest.")
    for filename, expected_hash in file_hashes.items():
        path = model_dir / filename
        if not path.is_file() or _sha256_file(path) != expected_hash:
            raise ModelAssetsMissing(
                f"The buffalo_l model artifact {filename} is missing or changed."
            )
    return model_dir


def _require_module(name: str) -> Any:
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        raise FaceDependenciesMissing(
            f"Face inference requires the optional package {name!r}."
        ) from exc


def _analysis_provider(analysis: Any) -> str:
    recognition = getattr(analysis, "models", {}).get("recognition")
    session = getattr(recognition, "session", None)
    if session is None:
        raise RuntimeError("The buffalo_l recognition session was not initialized.")
    providers = session.get_providers()
    if not providers:
        raise RuntimeError("The buffalo_l recognition session has no active provider.")
    return providers[0]


def _preload_cuda_dlls(onnxruntime: Any, providers: Sequence[str]) -> None:
    if CUDA_PROVIDER not in providers:
        return
    preload = getattr(onnxruntime, "preload_dlls", None)
    if not callable(preload):
        raise RuntimeError(
            "The CUDA runtime does not expose ONNX Runtime DLL preloading."
        )
    preload(directory="")


def _prepare_buffalo_analysis(
    model_dir: Path,
    root: Path,
    providers: Sequence[str],
) -> Any:
    _preload_cuda_dlls(_require_module("onnxruntime"), providers)
    face_analysis = _require_module("insightface.app").FaceAnalysis
    analysis = face_analysis(
        name=str(model_dir),
        root=str(root),
        allowed_modules=["detection", "recognition"],
        providers=list(providers),
    )
    analysis.prepare(
        ctx_id=0 if providers[0] == CUDA_PROVIDER else -1,
        det_size=(640, 640),
    )
    return analysis


class InsightFaceBuffaloRecognizer(FaceRecognizer):
    """Non-commercial reference adapter; model assets must be preinstalled."""

    def __init__(
        self,
        model_root: str | Path,
        providers: Sequence[str] = DEFAULT_PROVIDERS,
    ):
        root = Path(model_root).expanduser().resolve()
        model_dir = _verify_buffalo_bundle(root)
        onnxruntime = _require_module("onnxruntime")

        self.analysis, self.metadata_provider = create_with_provider_fallback(
            lambda selected: _prepare_buffalo_analysis(model_dir, root, selected),
            providers,
            onnxruntime.get_available_providers(),
            _analysis_provider,
        )
        self.metadata = ModelMetadata(
            model_id=BUFFALO_MODEL_ID,
            version=BUFFALO_MODEL_VERSION,
            sha256=BUFFALO_ARCHIVE_SHA256,
            provider=self.metadata_provider,
        )

    def detect_align(self, image: Any) -> tuple[Any, ...]:
        if image is None:
            raise ValueError("An image frame is required.")
        return tuple(self.analysis.get(image))

    def embed(self, aligned_face: Any) -> Embedding:
        embedding = getattr(aligned_face, "normed_embedding", None)
        if embedding is None:
            raise ValueError("The detected face has no recognition embedding.")
        return normalize_embedding(embedding)


def _verify_single_model(path: Path, expected_sha256: str) -> None:
    if not path.is_file() or _sha256_file(path) != expected_sha256:
        raise ModelAssetsMissing(
            f"Model artifact {path} is missing or does not match its pinned SHA-256."
        )


def _create_onnx_session(
    path: Path,
    providers: Sequence[str],
) -> Any:
    onnxruntime = _require_module("onnxruntime")
    _preload_cuda_dlls(onnxruntime, providers)
    options = onnxruntime.SessionOptions()
    options.graph_optimization_level = (
        onnxruntime.GraphOptimizationLevel.ORT_DISABLE_ALL
    )
    options.execution_mode = onnxruntime.ExecutionMode.ORT_SEQUENTIAL
    return onnxruntime.InferenceSession(
        str(path),
        sess_options=options,
        providers=list(providers),
    )


def _active_session_provider(session: Any) -> str:
    providers = session.get_providers()
    if not providers:
        raise RuntimeError("The ONNX Runtime session has no active provider.")
    return providers[0]


def _validate_auraface_session(session: Any) -> tuple[Any, str]:
    inputs = session.get_inputs()
    outputs = session.get_outputs()
    if len(inputs) != 1 or len(outputs) != 1:
        raise RuntimeError("AuraFace must expose exactly one input and one output.")

    input_metadata = inputs[0]
    input_shape = tuple(input_metadata.shape)
    dynamic_batch = (
        input_shape
        and (input_shape[0] is None or isinstance(input_shape[0], str))
    )
    if (
        input_metadata.type != "tensor(float)"
        or len(input_shape) != 4
        or (input_shape[0] != 1 and not dynamic_batch)
        or input_shape[1:] != (3, 112, 112)
    ):
        raise RuntimeError("AuraFace input must be float32 NCHW with shape 1x3x112x112.")

    output_metadata = outputs[0]
    output_shape = tuple(output_metadata.shape)
    dynamic_output_batch = (
        output_shape
        and (output_shape[0] is None or isinstance(output_shape[0], str))
    )
    if (
        output_metadata.type != "tensor(float)"
        or len(output_shape) != 2
        or (output_shape[0] != 1 and not dynamic_output_batch)
        or output_shape[1] != 512
        or not output_metadata.name
    ):
        raise RuntimeError("AuraFace output must be a float32 1x512 embedding.")
    return input_metadata, output_metadata.name


class AuraFaceYuNetRecognizer(FaceRecognizer):
    """Apache-2.0 AuraFace recognizer with the MIT-licensed YuNet detector."""

    def __init__(
        self,
        model_root: str | Path,
        providers: Sequence[str] = DEFAULT_PROVIDERS,
    ):
        root = Path(model_root).expanduser().resolve()
        self.recognition_path = root / "models" / "auraface" / "glintr100.onnx"
        self.detector_path = (
            root / "models" / "yunet" / "face_detection_yunet_2026may.onnx"
        )
        _verify_single_model(self.recognition_path, AURAFACE_SHA256)
        _verify_single_model(self.detector_path, YUNET_SHA256)

        cv2 = _require_module("cv2")
        onnxruntime = _require_module("onnxruntime")
        self.detector = cv2.FaceDetectorYN.create(
            str(self.detector_path),
            "",
            (320, 320),
        )
        if self.detector is None:
            raise RuntimeError("YuNet detector initialization failed.")

        self.session, self.metadata_provider = create_with_provider_fallback(
            lambda selected: _create_onnx_session(self.recognition_path, selected),
            providers,
            onnxruntime.get_available_providers(),
            _active_session_provider,
        )
        self.cv2 = cv2
        self.input, self.output_name = _validate_auraface_session(self.session)
        self.metadata = ModelMetadata(
            model_id=AURAFACE_MODEL_ID,
            version=f"AuraFace@{AURAFACE_REVISION}+YuNet@{YUNET_REVISION}",
            sha256=_AURAFACE_COMPOSITE_SHA256,
            provider=self.metadata_provider,
        )

    def detect_align(self, image: Any) -> tuple[AlignedFace, ...]:
        if image is None or not hasattr(image, "shape") or len(image.shape) < 2:
            raise ValueError("A BGR image frame is required.")
        height, width = image.shape[:2]
        self.detector.setInputSize((int(width), int(height)))
        _, faces = self.detector.detect(image)
        if faces is None:
            return ()

        aligned: list[AlignedFace] = []
        for face in faces:
            landmarks = np.asarray(face[4:14], dtype=np.float32).reshape(5, 2)
            transform, _ = self.cv2.estimateAffinePartial2D(
                landmarks,
                _ARCFACE_TEMPLATE,
                method=self.cv2.LMEDS,
            )
            if transform is None:
                raise RuntimeError("YuNet landmarks could not be aligned.")
            crop = self.cv2.warpAffine(
                image,
                transform,
                (112, 112),
                flags=self.cv2.INTER_LINEAR,
                borderMode=self.cv2.BORDER_CONSTANT,
                borderValue=0,
            )
            aligned.append(AlignedFace(crop, landmarks))
        return tuple(aligned)

    def embed(self, aligned_face: AlignedFace) -> Embedding:
        image = np.asarray(aligned_face.image)
        if image.shape != (112, 112, 3):
            raise ValueError("Aligned faces must be 112 by 112 BGR images.")
        rgb = self.cv2.cvtColor(image, self.cv2.COLOR_BGR2RGB)
        tensor = np.ascontiguousarray(
            ((rgb.astype(np.float32) - np.float32(127.5)) / np.float32(127.5))
            .transpose(2, 0, 1)[None, ...],
            dtype=np.float32,
        )
        output = self.session.run(
            [self.output_name],
            {self.input.name: tensor},
        )[0]
        return normalize_embedding(np.asarray(output, dtype=np.float32).reshape(-1))
