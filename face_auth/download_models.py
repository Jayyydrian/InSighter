"""Explicit, checksum-verified model downloads; never called by app startup."""

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
from urllib.request import urlopen
import zipfile


PROJECT_ROOT = Path(__file__).resolve().parents[1]
BUFFALO_URL = (
    "https://github.com/deepinsight/insightface/releases/download/"
    "model-zoo/buffalo_l.zip"
)
BUFFALO_SHA256 = (
    "80ffe37d8a5940d59a7384c201a2a38d4741f2f3c51eef46ebb28218a7b0ca2f"
)
BUFFALO_SIZE = 288_621_354

AURAFACE_REVISION = "af6d057c9b0ec4071d4c49c80e3539258798b609"
AURAFACE_URL = (
    "https://huggingface.co/fal/AuraFace-v1/resolve/"
    f"{AURAFACE_REVISION}/glintr100.onnx"
)
AURAFACE_SHA256 = (
    "a7933ea5330113b01c9b60351d8f4c33003f145d8470ac5f0e52ee2effe25c60"
)
AURAFACE_SIZE = 260_694_151

YUNET_REVISION = "48b10fa505aeb51fbd127fc60a5c660040e823b7"
YUNET_URL = (
    "https://media.githubusercontent.com/media/opencv/opencv_zoo/"
    f"{YUNET_REVISION}/models/face_detection_yunet/"
    "face_detection_yunet_2026may.onnx"
)
YUNET_SHA256 = (
    "ebafce4e3c118d6554634be5c27ab333b4c047a9a8c3faf1d7cf93101c22f0f0"
)
YUNET_SIZE = 229_738

BUFFALO_FILES = frozenset(
    {
        "1k3d68.onnx",
        "2d106det.onnx",
        "det_10g.onnx",
        "genderage.onnx",
        "w600k_r50.onnx",
    }
)


@dataclass(frozen=True)
class Artifact:
    model_id: str
    version: str
    filename: str
    url: str
    sha256: str
    size: int
    license_notice: str


ARTIFACTS = {
    "buffalo_l": Artifact(
        model_id="buffalo_l",
        version="model-zoo-2026-09-03",
        filename="buffalo_l.zip",
        url=BUFFALO_URL,
        sha256=BUFFALO_SHA256,
        size=BUFFALO_SIZE,
        license_notice=(
            "InsightFace buffalo_l pretrained model: non-commercial research "
            "use only."
        ),
    ),
    "auraface": Artifact(
        model_id="auraface",
        version=f"AuraFace@{AURAFACE_REVISION}",
        filename="glintr100.onnx",
        url=AURAFACE_URL,
        sha256=AURAFACE_SHA256,
        size=AURAFACE_SIZE,
        license_notice="AuraFace-v1 weights: Apache License 2.0.",
    ),
    "yunet": Artifact(
        model_id="yunet",
        version=f"YuNet@{YUNET_REVISION}",
        filename="face_detection_yunet_2026may.onnx",
        url=YUNET_URL,
        sha256=YUNET_SHA256,
        size=YUNET_SIZE,
        license_notice="OpenCV Zoo YuNet weights: MIT License.",
    ),
}


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _download_verified(
    artifact: Artifact,
    destination: Path,
    opener=None,
) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    digest = hashlib.sha256()
    byte_count = 0
    open_url = urlopen if opener is None else opener
    try:
        with tempfile.NamedTemporaryFile(
            prefix=f".{destination.name}.",
            suffix=".download",
            dir=destination.parent,
            delete=False,
        ) as output:
            temporary_path = Path(output.name)
            response = open_url(artifact.url, timeout=60)
            with response:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    output.write(chunk)
                    digest.update(chunk)
                    byte_count += len(chunk)

        actual_sha256 = digest.hexdigest()
        print(
            f"Computed {artifact.filename}: size={byte_count}, "
            f"sha256={actual_sha256}"
        )
        if byte_count != artifact.size or actual_sha256 != artifact.sha256:
            raise ValueError(
                f"Integrity check failed for {artifact.filename}: "
                f"size={byte_count}, sha256={actual_sha256}."
            )
        os.replace(temporary_path, destination)
        temporary_path = None
        return destination
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _write_manifest(destination: Path, manifest: dict[str, object]) -> None:
    temporary = destination.with_name(destination.name + ".tmp")
    temporary.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, destination)


def _extract_buffalo_bundle(archive_path: Path, root: Path) -> Path:
    models_dir = root / "models"
    target_dir = models_dir / "buffalo_l"
    if target_dir.exists():
        raise FileExistsError(
            f"Refusing to overwrite existing model directory {target_dir}."
        )
    models_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(
        prefix=".buffalo_l-stage-",
        dir=models_dir,
    ) as staging_name:
        staging = Path(staging_name)
        hashes: dict[str, str] = {}
        with zipfile.ZipFile(archive_path) as bundle:
            for member in bundle.infolist():
                member_path = Path(member.filename.replace("\\", "/"))
                if (
                    member_path.is_absolute()
                    or ".." in member_path.parts
                    or stat.S_ISLNK(member.external_attr >> 16)
                ):
                    raise ValueError("The buffalo_l archive contains an unsafe path.")
                if member.is_dir() or member_path.suffix.lower() != ".onnx":
                    continue
                filename = member_path.name
                if filename not in BUFFALO_FILES or filename in hashes:
                    raise ValueError(
                        "The buffalo_l archive contains an unexpected model file."
                    )
                destination = staging / filename
                digest = hashlib.sha256()
                with bundle.open(member) as source, destination.open("wb") as output:
                    for block in iter(lambda: source.read(1024 * 1024), b""):
                        output.write(block)
                        digest.update(block)
                hashes[filename] = digest.hexdigest()

        if set(hashes) != BUFFALO_FILES:
            raise ValueError("The buffalo_l archive is missing required model files.")
        _write_manifest(
            staging / ".face_auth_manifest.json",
            {
                "model_id": "buffalo_l",
                "version": ARTIFACTS["buffalo_l"].version,
                "archive_sha256": BUFFALO_SHA256,
                "files": hashes,
            },
        )
        os.replace(staging, target_dir)
    return target_dir


def _ensure_root_outside_repository(root: Path) -> Path:
    resolved = root.expanduser().resolve()
    if resolved == PROJECT_ROOT or PROJECT_ROOT in resolved.parents:
        raise ValueError("Model downloads must be stored outside the repository.")
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def download_models(
    model_names: tuple[str, ...],
    root: str | Path,
    *,
    accept_licenses: bool,
    opener=None,
) -> tuple[Path, ...]:
    if not accept_licenses:
        raise ValueError("Read and accept the model licence notices before downloading.")
    if not model_names or len(set(model_names)) != len(model_names):
        raise ValueError("Choose one or more distinct model names.")
    if any(
        name not in {"buffalo_l", "auraface", "yunet", "auraface_yunet"}
        for name in model_names
    ):
        raise ValueError(
            "Supported model names are buffalo_l, auraface, yunet, and "
            "auraface_yunet."
        )

    resolved_root = _ensure_root_outside_repository(Path(root))
    installed_directories: list[Path] = []
    for model_name in model_names:
        if model_name == "buffalo_l":
            selected = (ARTIFACTS["buffalo_l"],)
        elif model_name == "auraface":
            selected = (ARTIFACTS["auraface"],)
        elif model_name == "yunet":
            selected = (ARTIFACTS["yunet"],)
        else:
            selected = (ARTIFACTS["auraface"], ARTIFACTS["yunet"])
        for artifact in selected:
            print(
                f"{artifact.license_notice}\n"
                f"Source: {artifact.url}\n"
                f"Expected SHA-256: {artifact.sha256}"
            )

        if model_name == "buffalo_l":
            artifact = ARTIFACTS["buffalo_l"]
            with tempfile.TemporaryDirectory(
                prefix=".insighter-model-download-",
                dir=resolved_root,
            ) as temporary_name:
                temporary_dir = Path(temporary_name)
                archive_path = _download_verified(
                    artifact,
                    temporary_dir / artifact.filename,
                    opener,
                )
                model_dir = _extract_buffalo_bundle(archive_path, resolved_root)
                print(f"Installed model files at {model_dir}")
                installed_directories.append(model_dir)
            continue

        destinations_by_model = {
            "auraface": (
                ARTIFACTS["auraface"],
                resolved_root / "models" / "auraface" / "glintr100.onnx",
            ),
            "yunet": (
                ARTIFACTS["yunet"],
                resolved_root
                / "models"
                / "yunet"
                / "face_detection_yunet_2026may.onnx",
            ),
        }
        selected_names = (
            ("auraface", "yunet")
            if model_name == "auraface_yunet"
            else (model_name,)
        )
        destinations = tuple(destinations_by_model[name] for name in selected_names)
        for artifact, destination in destinations:
            if destination.exists():
                if (
                    destination.stat().st_size != artifact.size
                    or _sha256_file(destination) != artifact.sha256
                ):
                    raise FileExistsError(
                        f"Refusing to overwrite invalid model artifact {destination}."
                    )
                print(f"Already verified {destination}")
                installed_directories.append(destination.parent)
                continue
            _download_verified(artifact, destination, opener)
            _write_manifest(
                destination.parent / ".face_auth_manifest.json",
                {
                    "model_id": artifact.model_id,
                    "version": artifact.version,
                    "url": artifact.url,
                    "sha256": artifact.sha256,
                },
            )
            print(
                f"Installed verified artifact at {destination}"
            )
            installed_directories.append(destination.parent)
    return tuple(installed_directories)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--models",
        nargs="+",
        required=True,
        choices=("buffalo_l", "auraface", "yunet", "auraface_yunet"),
    )
    parser.add_argument(
        "--root",
        required=True,
        type=Path,
        help="Model root outside the repository; files go under ROOT/models/.",
    )
    parser.add_argument(
        "--accept-licenses",
        action="store_true",
        help="Confirm that the model licence notices were reviewed.",
    )
    arguments = parser.parse_args()
    download_models(
        tuple(arguments.models),
        arguments.root,
        accept_licenses=arguments.accept_licenses,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
