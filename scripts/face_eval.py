#!/usr/bin/env python3
"""Offline aggregate-only CPU evaluation for the face-login proof of concept."""

from __future__ import annotations

import argparse
import contextlib
from collections import Counter
from collections.abc import Callable, Iterator
import hashlib
import io
import json
import logging
import math
import os
from pathlib import Path
import random
import socket
import statistics
import sys
import time
from contextlib import contextmanager
from typing import Any
import warnings


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
SUPPORTED_SUFFIXES = frozenset({".jpg", ".jpeg", ".png"})
MAX_IMAGE_BYTES = 25 * 1024 * 1024
MAX_IMAGE_HEADER_BYTES = 1024 * 1024
MAX_IMAGE_PIXELS = 20_000_000
MIN_PHOTOS_PER_PERSON = 6
MIN_EVALUATION_PARTICIPANTS = 10
MIN_IDENTITY_DISJOINT_CALIBRATION_PARTICIPANTS = 20
CALIBRATION_PARTICIPANT_FRACTION = 0.8
IDENTITY_DISJOINT_CALIBRATION_FRACTION = 0.5
NEAR_DUPLICATE_HAMMING_DISTANCE = 12
CLUSTER_BOOTSTRAP_REPLICATES = 500
MIN_GROUP_SIZE = 5
FACE_MODEL_ROOT_ENV = "INSIGHTER_FACE_MODEL_ROOT"
TARGET_FAR = 1e-3
MIN_GENUINE_PAIRS_FOR_EER_HEADLINE = 30
WILSON_Z_95 = 1.959963984540054
OFFLINE_ENVIRONMENT = {
    "HF_HUB_OFFLINE": "1",
    "TRANSFORMERS_OFFLINE": "1",
    "HF_DATASETS_OFFLINE": "1",
    "HF_HUB_DISABLE_TELEMETRY": "1",
    "INSIGHTFACE_OFFLINE": "1",
}
_NETWORK_ATTEMPTS = 0


class NetworkAccessBlocked(RuntimeError):
    """Raised when any code attempts to create a network socket."""


class ModelLoadFailure(RuntimeError):
    """Raised when a recognizer cannot be initialized."""


class _SafeArgumentParser(argparse.ArgumentParser):
    def error(self, _message: str) -> None:
        _write_failure(None, "invalid_arguments")
        raise SystemExit(2)


def _deny_network(*_args: Any, **_kwargs: Any) -> None:
    global _NETWORK_ATTEMPTS
    _NETWORK_ATTEMPTS += 1
    raise NetworkAccessBlocked("Network access is disabled during face evaluation.")


def install_network_guard() -> None:
    global _NETWORK_ATTEMPTS
    _NETWORK_ATTEMPTS = 0
    original_socket = socket.socket
    # urllib3 otherwise probes IPv6 with a local bind during import.
    socket.has_ipv6 = False

    class GuardedSocket(original_socket):
        def __new__(cls, *_args: Any, **_kwargs: Any) -> Any:
            return _deny_network()

    socket.socket = GuardedSocket
    socket.getaddrinfo = _deny_network
    socket.create_connection = _deny_network
    if hasattr(socket, "create_server"):
        socket.create_server = _deny_network
    if hasattr(socket, "socketpair"):
        socket.socketpair = _deny_network


@contextmanager
def _network_guard() -> Iterator[None]:
    global _NETWORK_ATTEMPTS
    originals = {
        "socket": socket.socket,
        "getaddrinfo": socket.getaddrinfo,
        "create_connection": socket.create_connection,
        "has_ipv6": socket.has_ipv6,
        "network_attempts": _NETWORK_ATTEMPTS,
    }
    if hasattr(socket, "create_server"):
        originals["create_server"] = socket.create_server
    if hasattr(socket, "socketpair"):
        originals["socketpair"] = socket.socketpair
    install_network_guard()
    try:
        yield
    finally:
        socket.socket = originals["socket"]
        socket.getaddrinfo = originals["getaddrinfo"]
        socket.create_connection = originals["create_connection"]
        socket.has_ipv6 = originals["has_ipv6"]
        if "create_server" in originals:
            socket.create_server = originals["create_server"]
        if "socketpair" in originals:
            socket.socketpair = originals["socketpair"]
        _NETWORK_ATTEMPTS = originals["network_attempts"]


def _ensure_no_network_attempts() -> None:
    if _NETWORK_ATTEMPTS:
        raise NetworkAccessBlocked("A network socket was attempted during evaluation.")


def _inside(path: Path, parent: Path) -> bool:
    return path == parent or parent in path.parents


def validate_locations(
    data: Path,
    output: Path,
    *,
    overwrite: bool = False,
) -> tuple[Path, Path]:
    resolved_data = data.expanduser().resolve()
    resolved_output = output.expanduser().resolve()
    if not resolved_data.is_dir() or _inside(resolved_data, REPO_ROOT):
        raise ValueError("invalid_data_location")
    if _inside(resolved_output, REPO_ROOT):
        raise ValueError("output_inside_repository")
    if _inside(resolved_output, resolved_data):
        raise ValueError("output_inside_data")
    if resolved_output.parent == Path(resolved_output.anchor):
        raise ValueError("output_at_drive_root")
    if resolved_output.exists() and not resolved_output.is_file():
        raise ValueError("invalid_output_location")
    if resolved_output.exists() and not overwrite:
        raise ValueError("output_exists")
    return resolved_data, resolved_output


def validate_model_root(model_root: Path) -> Path:
    resolved = model_root.expanduser().resolve()
    if _inside(resolved, REPO_ROOT):
        raise ValueError("model_root_inside_repository")
    return resolved


def validate_min_group_size(value: int) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < MIN_GROUP_SIZE
    ):
        raise ValueError("invalid_min_group_size")
    return value


def _sanitize_non_finite(value: Any) -> tuple[Any, int]:
    if isinstance(value, float) and not math.isfinite(value):
        return None, 1
    if isinstance(value, dict):
        sanitized: dict[Any, Any] = {}
        count = 0
        for key, item in value.items():
            sanitized_item, item_count = _sanitize_non_finite(item)
            sanitized[key] = sanitized_item
            count += item_count
        return sanitized, count
    if isinstance(value, list):
        sanitized_list = []
        count = 0
        for item in value:
            sanitized_item, item_count = _sanitize_non_finite(item)
            sanitized_list.append(sanitized_item)
            count += item_count
        return sanitized_list, count
    if isinstance(value, tuple):
        sanitized_items = []
        count = 0
        for item in value:
            sanitized_item, item_count = _sanitize_non_finite(item)
            sanitized_items.append(sanitized_item)
            count += item_count
        return tuple(sanitized_items), count
    return value, 0


def _serialize_payload(payload: dict[str, Any]) -> str:
    sanitized, count = _sanitize_non_finite(payload)
    if count:
        errors = sanitized.setdefault("errors", {})
        errors["non_finite_value"] = errors.get("non_finite_value", 0) + count
    return json.dumps(
        sanitized,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ) + "\n"


def _write_result(output: Path, payload: dict[str, Any], *, overwrite: bool) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    mode = "w" if overwrite else "x"
    try:
        with output.open(mode, encoding="utf-8") as result_file:
            result_file.write(_serialize_payload(payload))
    except FileExistsError as exc:
        raise ValueError("output_exists") from exc


def validate_group_map_location(
    group_map: Path | None,
    data: Path,
    output: Path | None,
) -> Path | None:
    if group_map is None:
        return None
    resolved_group_map = group_map.expanduser().resolve()
    if (
        not resolved_group_map.is_file()
        or _inside(resolved_group_map, REPO_ROOT)
        or _inside(resolved_group_map, data)
    ):
        raise ValueError("invalid_group_map_location")
    if output is not None and resolved_group_map == output:
        raise ValueError("output_matches_group_map")
    return resolved_group_map


def validate_session_manifest_location(
    manifest: Path | None,
    data: Path,
    output: Path | None = None,
) -> Path:
    if manifest is None:
        raise ValueError("session_manifest_required")
    resolved_manifest = manifest.expanduser().resolve()
    if (
        not resolved_manifest.is_file()
        or _inside(resolved_manifest, REPO_ROOT)
        or _inside(resolved_manifest, data)
        or (output is not None and resolved_manifest == output)
    ):
        raise ValueError("invalid_session_manifest_location")
    return resolved_manifest


def _read_session_manifest(
    path: Path,
    participant_images: dict[str, set[str]],
) -> dict[str, dict[str, str]]:
    try:
        mapping = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid_session_manifest") from exc
    if not isinstance(mapping, dict) or set(mapping) != set(participant_images):
        raise ValueError("invalid_session_manifest")
    result: dict[str, dict[str, str]] = {}
    for participant, expected_images in participant_images.items():
        sessions = mapping.get(participant)
        if (
            not isinstance(sessions, dict)
            or set(sessions) != expected_images
            or any(
                not isinstance(label, str)
                or not label.strip()
                or len(label) > 128
                or any(ord(character) < 32 for character in label)
                for label in sessions.values()
            )
        ):
            raise ValueError("invalid_session_manifest")
        result[participant] = {
            image: label.strip() for image, label in sessions.items()
        }
    return result


def _hamming_distance(left: int, right: int) -> int:
    return (left ^ right).bit_count()


def _perceptual_hash(image: Any, cv2: Any, np: Any) -> int:
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    resized = cv2.resize(gray, (32, 32), interpolation=cv2.INTER_AREA)
    coefficients = np.asarray(cv2.dct(resized.astype(np.float32)))[:16, :16]
    flattened = coefficients.reshape(-1)
    median = np.median(flattened[1:])
    bits = flattened > median
    bits[0] = False
    return sum(int(bit) << index for index, bit in enumerate(bits))


def _build_split_plan(
    participant_images: dict[str, list[dict[str, Any]]],
    seed: int,
    calibration_fraction: float = CALIBRATION_PARTICIPANT_FRACTION,
    minimum_participants: int | None = None,
) -> tuple[dict[str, dict[str, dict[str, Any]]], dict[str, int]]:
    minimum_participants = max(
        minimum_participants or 0,
        (
            MIN_IDENTITY_DISJOINT_CALIBRATION_PARTICIPANTS
            if calibration_fraction == IDENTITY_DISJOINT_CALIBRATION_FRACTION
            else MIN_EVALUATION_PARTICIPANTS
        ),
    )
    if (
        isinstance(seed, bool)
        or not isinstance(seed, int)
        or seed < 0
        or not math.isfinite(calibration_fraction)
        or not 0 < calibration_fraction < 1
    ):
        raise ValueError("invalid_split_dataset")
    if len(participant_images) < minimum_participants:
        raise ValueError(f"too_few_people_minimum_{minimum_participants}")

    exact_hash_owners: dict[str, set[str]] = {}
    exact_hash_counts: Counter[str] = Counter()
    for participant, images in participant_images.items():
        for image in images:
            exact_hash_owners.setdefault(image["content_hash"], set()).add(participant)
            exact_hash_counts[image["content_hash"]] += 1
    cross_participant_hashes = {
        content_hash
        for content_hash, owners in exact_hash_owners.items()
        if len(owners) > 1
    }
    cross_participant_duplicate_count = sum(
        exact_hash_counts[content_hash]
        for content_hash in cross_participant_hashes
    )
    filtered_images = {
        participant: [
            image
            for image in images
            if image["content_hash"] not in cross_participant_hashes
        ]
        for participant, images in participant_images.items()
    }
    all_images = [
        (participant, image)
        for participant, images in filtered_images.items()
        for image in images
    ]
    near_duplicate_hashes: set[str] = set()
    for left_index, (left_person, left_image) in enumerate(all_images):
        for right_person, right_image in all_images[left_index + 1 :]:
            if (
                left_person != right_person
                and _hamming_distance(
                    left_image["perceptual_hash"],
                    right_image["perceptual_hash"],
                ) <= NEAR_DUPLICATE_HAMMING_DISTANCE
            ):
                near_duplicate_hashes.add(left_image["content_hash"])
                near_duplicate_hashes.add(right_image["content_hash"])
    cross_participant_near_duplicate_count = sum(
        image["content_hash"] in near_duplicate_hashes
        for images in filtered_images.values()
        for image in images
    )
    filtered_images = {
        participant: [
            image
            for image in images
            if image["content_hash"] not in near_duplicate_hashes
        ]
        for participant, images in filtered_images.items()
    }

    errors: Counter[str] = Counter()
    errors["cross_participant_duplicate"] = cross_participant_duplicate_count
    errors["cross_participant_near_duplicate"] = (
        cross_participant_near_duplicate_count
    )
    prepared: dict[str, dict[str, dict[str, Any]]] = {}
    duplicate_group_count = 0
    for participant in sorted(filtered_images):
        images = filtered_images[participant]
        if len(images) < MIN_PHOTOS_PER_PERSON:
            errors["insufficient_images_after_near_duplicate_grouping"] += 1
            continue
        parent = list(range(len(images)))

        def find(index: int) -> int:
            while parent[index] != index:
                parent[index] = parent[parent[index]]
                index = parent[index]
            return index

        def union(left: int, right: int) -> None:
            left_root = find(left)
            right_root = find(right)
            if left_root != right_root:
                parent[right_root] = left_root

        for left in range(len(images)):
            for right in range(left + 1, len(images)):
                if _hamming_distance(
                    images[left]["perceptual_hash"],
                    images[right]["perceptual_hash"],
                ) <= NEAR_DUPLICATE_HAMMING_DISTANCE or (
                    images[left]["content_hash"] == images[right]["content_hash"]
                ):
                    union(left, right)

        grouped_indices: dict[int, list[int]] = {}
        for index in range(len(images)):
            grouped_indices.setdefault(find(index), []).append(index)
        duplicate_group_count += sum(
            len(indices) > 1 for indices in grouped_indices.values()
        )
        representatives: list[dict[str, Any]] = []
        for indices in grouped_indices.values():
            representative = min(
                (images[index] for index in indices),
                key=lambda image: (image["content_hash"], image["filename"]),
            ).copy()
            representative["source_sessions"] = sorted(
                {images[index]["session"] for index in indices}
            )
            representatives.append(representative)

        if len(representatives) < MIN_PHOTOS_PER_PERSON:
            errors["insufficient_images_after_near_duplicate_grouping"] += 1
            continue

        session_labels = sorted(
            {session for image in representatives for session in image["source_sessions"]}
        )
        session_parent = {label: label for label in session_labels}

        def find_session(label: str) -> str:
            while session_parent[label] != label:
                session_parent[label] = session_parent[session_parent[label]]
                label = session_parent[label]
            return label

        for image in representatives:
            labels = image["source_sessions"]
            for label in labels[1:]:
                first_root = find_session(labels[0])
                other_root = find_session(label)
                if first_root != other_root:
                    session_parent[other_root] = first_root

        session_components: dict[str, set[str]] = {}
        for label in session_labels:
            session_components.setdefault(find_session(label), set()).add(label)
        components = list(session_components.values())
        if len(components) < 2:
            errors["insufficient_separated_sessions"] += 1
            continue

        def probe_component_key(component: set[str]) -> tuple[int, bytes]:
            image_count = sum(
                set(image["source_sessions"]).issubset(component)
                for image in representatives
            )
            tie_breaker = hashlib.sha256(
                f"session-probe:{seed}:{participant}:"
                f"{'|'.join(sorted(component))}".encode("utf-8")
            ).digest()
            return image_count, tie_breaker

        probe_component = min(components, key=probe_component_key)
        component_for_session = {
            session: component_index
            for component_index, component in enumerate(components)
            for session in component
        }
        template_images = [
            image
            for image in representatives
            if not set(image["source_sessions"]).issubset(probe_component)
        ]
        probe_images = [
            image
            for image in representatives
            if set(image["source_sessions"]).issubset(probe_component)
        ]
        if len(template_images) < 4 or not probe_images:
            errors["insufficient_images_after_near_duplicate_grouping"] += 1
            continue

        person_plan: dict[str, dict[str, Any]] = {}
        for image in representatives:
            image_sessions = image["source_sessions"]
            component_ids = {component_for_session[label] for label in image_sessions}
            if len(component_ids) != 1:
                raise ValueError("duplicate_group_crosses_session_split")
            side = (
                "probe"
                if components[next(iter(component_ids))] == probe_component
                else "template"
            )
            image["split_side"] = side
            person_plan[image["filename"]] = image
        prepared[participant] = person_plan

    participant_names = sorted(prepared)
    if len(participant_names) < minimum_participants:
        raise ValueError(f"too_few_people_minimum_{minimum_participants}")
    participant_names.sort(
        key=lambda participant: hashlib.sha256(
            f"participant-split:{seed}:{participant}".encode("utf-8")
        ).digest()
    )
    calibration_count = math.floor(len(participant_names) * calibration_fraction)
    if calibration_count < 2 or len(participant_names) - calibration_count < 2:
        raise ValueError("invalid_cohort_sizes")
    cohort_by_participant = {
        participant: (
            "calibration" if index < calibration_count else "heldout"
        )
        for index, participant in enumerate(participant_names)
    }
    plan: dict[str, dict[str, dict[str, Any]]] = {}
    for participant, records in prepared.items():
        cohort = cohort_by_participant[participant]
        for image in records.values():
            image["split"] = f"{cohort}_{image.pop('split_side')}"
        plan[participant] = records

    return plan, {
        "calibration_participants": calibration_count,
        "heldout_participants": len(participant_names) - calibration_count,
        "participants_after_exclusion": len(participant_names),
        "calibration_fraction": calibration_fraction,
        "near_duplicate_groups": duplicate_group_count,
        **errors,
    }


def _calibration_fraction(args: argparse.Namespace, participant_count: int) -> float:
    if not getattr(args, "identity_disjoint_calibration", False):
        return CALIBRATION_PARTICIPANT_FRACTION
    if participant_count < MIN_IDENTITY_DISJOINT_CALIBRATION_PARTICIPANTS:
        raise ValueError("insufficient_identity_disjoint_calibration_cohort")
    return IDENTITY_DISJOINT_CALIBRATION_FRACTION


def _required_participants(args: argparse.Namespace) -> int:
    return max(
        MIN_EVALUATION_PARTICIPANTS,
        getattr(args, "min_people", MIN_EVALUATION_PARTICIPANTS),
        (
            MIN_IDENTITY_DISJOINT_CALIBRATION_PARTICIPANTS
            if getattr(args, "identity_disjoint_calibration", False)
            else 0
        ),
    )


def _collect_split_plan(
    people_dirs: list[Path],
    manifest_path: Path,
    seed: int,
    cv2: Any,
    np: Any,
    calibration_fraction: float = CALIBRATION_PARTICIPANT_FRACTION,
    minimum_participants: int | None = None,
) -> tuple[
    dict[str, dict[str, Path]],
    dict[str, dict[str, dict[str, Any]]],
    dict[str, int],
]:
    image_paths = {
        person.name: sorted(
            (
                path
                for path in person.iterdir()
                if path.is_file()
                and not path.is_symlink()
                and path.suffix.lower() in SUPPORTED_SUFFIXES
            ),
            key=lambda path: path.name.casefold(),
        )
        for person in people_dirs
    }
    sessions_by_person = _read_session_manifest(
        manifest_path,
        {
            person: {path.name for path in paths}
            for person, paths in image_paths.items()
        },
    )
    preflight_images: dict[str, list[dict[str, Any]]] = {}
    for participant, paths in image_paths.items():
        participant_records: list[dict[str, Any]] = []
        for path in paths:
            image = None
            try:
                content = path.read_bytes()
                if len(content) > MAX_IMAGE_BYTES:
                    raise ValueError("invalid_image_size")
                image = _decode_image(content, path.suffix, cv2, np)
                participant_records.append(
                    {
                        "filename": path.name,
                        "content_hash": hashlib.sha256(content).hexdigest(),
                        "perceptual_hash": _perceptual_hash(image, cv2, np),
                        "session": sessions_by_person[participant][path.name],
                    }
                )
            except Exception as exc:
                if isinstance(exc, NetworkAccessBlocked):
                    raise
                raise ValueError("invalid_split_image") from exc
            finally:
                content = None
                image = None
        preflight_images[participant] = participant_records
    plan, summary = _build_split_plan(
        preflight_images,
        seed,
        calibration_fraction,
        minimum_participants,
    )
    paths_by_person = {
        person: {path.name: path for path in paths}
        for person, paths in image_paths.items()
    }
    return paths_by_person, plan, summary


def _read_group_map(
    path: Path | None,
    participant_directories: set[str],
) -> dict[str, str] | None:
    if path is None:
        return None
    try:
        mapping = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid_group_map") from exc
    if (
        not isinstance(mapping, dict)
        or set(mapping) != participant_directories
        or any(
            not isinstance(label, str)
            or not label.strip()
            or len(label) > 64
            or any(ord(character) < 32 for character in label)
            for label in mapping.values()
        )
    ):
        raise ValueError("invalid_group_map")
    labels = sorted({label.strip() for label in mapping.values()})
    safe_labels = {
        label: f"group_{index + 1}" for index, label in enumerate(labels)
    }
    return {
        participant: safe_labels[label.strip()]
        for participant, label in mapping.items()
    }


def _classify_exception(exc: BaseException) -> str:
    if isinstance(exc, NetworkAccessBlocked):
        return "network_attempt"
    if isinstance(exc, ModelLoadFailure):
        return "model_load_failed"
    if isinstance(exc, MemoryError):
        return "memory_limit"
    if isinstance(exc, (PermissionError, OSError)):
        return "file_or_runtime_io"
    if isinstance(exc, (ValueError, TypeError)):
        return "invalid_input"
    return "evaluation_error"


def _load_model(
    model_factory: Callable[..., Any],
    model_root: Path,
    provider: str,
) -> Any:
    try:
        return model_factory(model_root, providers=(provider,))
    except NetworkAccessBlocked:
        raise
    except Exception as exc:
        raise ModelLoadFailure from exc


def _write_failure(
    output: Path | None,
    category: str,
    forbidden_root: Path | None = None,
) -> None:
    errors = {category: 1}
    can_write = (
        output is not None
        and not _inside(output, REPO_ROOT)
        and output.parent != Path(output.anchor)
        and (
            forbidden_root is None
            or not _inside(output, forbidden_root)
        )
    )
    if can_write:
        try:
            output.parent.mkdir(parents=True, exist_ok=True)
            with output.open("x", encoding="utf-8") as failure_file:
                failure_file.write(
                    json.dumps(
                        {"errors": errors},
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    + "\n"
                )
        except FileExistsError:
            pass
        except Exception:
            errors["result_write_failed"] = 1
    payload = json.dumps(
        {"errors": errors},
        sort_keys=True,
        separators=(",", ":"),
    )
    print(payload, file=sys.stderr)


@contextmanager
def _silence_library_diagnostics() -> Iterator[None]:
    previous_disable = logging.root.manager.disable
    try:
        logging.disable(logging.CRITICAL)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            yield
    finally:
        logging.disable(previous_disable)


def _set_offline_flags() -> None:
    for name, value in OFFLINE_ENVIRONMENT.items():
        os.environ[name] = value


@contextmanager
def _suppress_native_streams() -> Iterator[None]:
    saved: dict[int, int] = {}
    null_descriptor: int | None = None
    try:
        for descriptor in (1, 2):
            saved[descriptor] = os.dup(descriptor)
        null_descriptor = os.open(os.devnull, os.O_WRONLY)
        for descriptor in saved:
            os.dup2(null_descriptor, descriptor)
        yield
    finally:
        for descriptor, duplicate in saved.items():
            os.dup2(duplicate, descriptor)
            os.close(duplicate)
        if null_descriptor is not None:
            os.close(null_descriptor)


def _read_image_header(data: bytes, suffix: str) -> tuple[int, int]:
    if suffix == ".png":
        if (
            len(data) < 24
            or data[:8] != b"\x89PNG\r\n\x1a\n"
            or data[12:16] != b"IHDR"
        ):
            raise ValueError("invalid_image_header")
        import struct

        width, height = struct.unpack(">II", data[16:24])
        return width, height

    if not data.startswith(b"\xff\xd8"):
        raise ValueError("invalid_image_header")
    offset = 2
    while offset < len(data):
        if data[offset] != 0xFF:
            raise ValueError("invalid_image_header")
        while offset < len(data) and data[offset] == 0xFF:
            offset += 1
        if offset >= len(data):
            break
        marker = data[offset]
        offset += 1
        if marker in {0xD9, 0xDA}:
            break
        if marker == 0x01 or 0xD0 <= marker <= 0xD8:
            continue
        if offset + 2 > len(data):
            raise ValueError("invalid_image_header")
        segment_length = int.from_bytes(data[offset : offset + 2], "big")
        if segment_length < 2 or offset + segment_length > len(data):
            raise ValueError("invalid_image_header")
        if marker in {
            0xC0,
            0xC1,
            0xC2,
            0xC3,
            0xC5,
            0xC6,
            0xC7,
            0xC9,
            0xCA,
            0xCB,
            0xCD,
            0xCE,
            0xCF,
        }:
            if segment_length < 7:
                raise ValueError("invalid_image_header")
            height = int.from_bytes(data[offset + 3 : offset + 5], "big")
            width = int.from_bytes(data[offset + 5 : offset + 7], "big")
            return width, height
        offset += segment_length
    raise ValueError("invalid_image_header")


def _read_image_dimensions(path: Path) -> tuple[int, int]:
    with path.open("rb") as image_file:
        header = image_file.read(MAX_IMAGE_HEADER_BYTES)
    width, height = _read_image_header(header, path.suffix.lower())
    if (
        width < 1
        or height < 1
        or width * height > MAX_IMAGE_PIXELS
    ):
        raise ValueError("image_dimensions_rejected")
    return width, height


def _preprocess_camera_frame(image: Any, cv2: Any, np: Any) -> Any:
    from desktop_app.face_camera import resize_and_encode_camera_frame

    encoded = resize_and_encode_camera_frame(image, cv2)
    processed = cv2.imdecode(
        np.frombuffer(encoded, dtype=np.uint8),
        cv2.IMREAD_COLOR,
    )
    if processed is None or processed.ndim != 3 or processed.shape[2] != 3:
        raise ValueError("camera_preprocessing_failed")
    return processed


def _decode_image(data: bytes, suffix: str, cv2: Any, np: Any) -> Any:
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise ValueError("image_size_rejected")
    width, height = _read_image_header(data, suffix.lower())
    if (
        width < 1
        or height < 1
        or width * height > MAX_IMAGE_PIXELS
    ):
        raise ValueError("image_dimensions_rejected")
    image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None or image.ndim != 3 or image.shape[2] != 3:
        raise ValueError("image_decode_failed")
    if image.shape[0] < 1 or image.shape[1] < 1:
        raise ValueError("image_decode_failed")
    return _preprocess_camera_frame(image, cv2, np)


def _layout_summary(
    data_root: Path,
    minimum_people: int = 2,
) -> tuple[list[Path], dict[str, int | float], int]:
    people: list[Path] = []
    layout_errors = 0
    for entry in data_root.iterdir():
        if entry.is_symlink() or not entry.is_dir():
            layout_errors += 1
            continue
        people.append(entry)
    photo_counts: list[int] = []
    for person in people:
        count = 0
        for entry in person.iterdir():
            if (
                entry.is_symlink()
                or not entry.is_file()
                or entry.suffix.lower() not in SUPPORTED_SUFFIXES
            ):
                layout_errors += 1
                continue
            count += 1
        photo_counts.append(count)
        if count < MIN_PHOTOS_PER_PERSON:
            layout_errors += 1
    summary: dict[str, int | float] = {
        "min": min(photo_counts, default=0),
        "median": statistics.median(photo_counts) if photo_counts else 0,
        "max": max(photo_counts, default=0),
    }
    if len(people) < minimum_people:
        layout_errors += minimum_people - len(people)
    return people, summary, layout_errors


def _yaw(landmarks: Any, np: Any) -> float | None:
    if landmarks is None:
        return None
    points = np.asarray(landmarks, dtype=np.float32).reshape(-1, 2)
    if points.shape != (5, 2):
        return None
    eye_midpoint = (points[0, 0] + points[1, 0]) / 2.0
    eye_distance = abs(float(points[1, 0] - points[0, 0]))
    if eye_distance < 1:
        return None
    return float((points[2, 0] - eye_midpoint) / (eye_distance / 2.0))


def _assert_disjoint_photo_sets(
    template_photo_ids: set[str],
    probe_photo_ids: set[str],
) -> None:
    if template_photo_ids & probe_photo_ids:
        raise ValueError("calibration_probe_photo_overlap")


def _selected_template_records(
    records: list[dict[str, Any]],
    strategy: str,
) -> list[dict[str, Any]]:
    ordered = sorted(
        records,
        key=lambda record: (
            abs(record["yaw"]) if record["yaw"] is not None else float("inf"),
            record["content_hash"],
        ),
    )
    return [_frontal_record(records)] if strategy == "single_frontal" else ordered[:4]


def _photo_allocation(
    calibration: dict[str, list[dict[str, Any]]],
    heldout: dict[str, list[dict[str, Any]]],
    strategy: str,
) -> dict[str, int]:
    template_photo_ids: set[str] = set()
    probe_photo_ids: set[str] = set()
    for person, records in calibration.items():
        selected = _selected_template_records(records, strategy)
        probes = heldout.get(person, [])
        person_template_ids = {record["content_hash"] for record in selected}
        person_probe_ids = {record["content_hash"] for record in probes}
        _assert_disjoint_photo_sets(person_template_ids, person_probe_ids)
        template_photo_ids.update(
            f"{person}:{content_hash}" for content_hash in person_template_ids
        )
        probe_photo_ids.update(
            f"{person}:{content_hash}" for content_hash in person_probe_ids
        )
    _assert_disjoint_photo_sets(template_photo_ids, probe_photo_ids)
    return {
        "template_source_photo_count": len(template_photo_ids),
        "heldout_probe_photo_count": len(probe_photo_ids),
        "template_probe_overlap_count": 0,
    }


def _largest_index(boxes: Any, np: Any) -> int | None:
    if boxes is None or len(boxes) == 0:
        return None
    array = np.asarray(boxes)
    widths = np.maximum(0, array[:, 2] - array[:, 0])
    heights = np.maximum(0, array[:, 3] - array[:, 1])
    return int(np.argmax(widths * heights))


def _analyze_buffalo(
    recognizer: Any,
    image: Any,
    np: Any,
    Face: Any,
    timings: dict[str, list[float]],
    on_detection: Callable[[], None] | None = None,
) -> tuple[tuple[float, ...], float | None] | None:
    detector = recognizer.analysis.det_model
    started = time.perf_counter()
    boxes, landmarks = detector.detect(image, max_num=0, metric="default")
    timings["detect"].append(time.perf_counter() - started)
    face_index = _largest_index(boxes, np)
    if face_index is None:
        return None
    if on_detection is not None:
        on_detection()

    keypoints = None if landmarks is None else landmarks[face_index]
    face = Face(
        bbox=boxes[face_index, 0:4],
        kps=keypoints,
        det_score=boxes[face_index, 4],
    )
    recognition = recognizer.analysis.models["recognition"]
    face_align = recognition.get.__func__.__globals__["face_align"]
    original_norm_crop = face_align.norm_crop
    original_get_feat = recognition.get_feat

    def timed_norm_crop(*args: Any, **kwargs: Any) -> Any:
        started_align = time.perf_counter()
        try:
            return original_norm_crop(*args, **kwargs)
        finally:
            timings["align"].append(time.perf_counter() - started_align)

    def timed_get_feat(*args: Any, **kwargs: Any) -> Any:
        started_embed = time.perf_counter()
        try:
            return original_get_feat(*args, **kwargs)
        finally:
            timings["embed"].append(time.perf_counter() - started_embed)

    face_align.norm_crop = timed_norm_crop
    recognition.get_feat = timed_get_feat
    try:
        recognition.get(image, face)
    finally:
        face_align.norm_crop = original_norm_crop
        recognition.get_feat = original_get_feat
    return recognizer.embed(face), _yaw(keypoints, np)


def _analyze_auraface(
    recognizer: Any,
    image: Any,
    np: Any,
    timings: dict[str, list[float]],
    on_detection: Callable[[], None] | None = None,
) -> tuple[tuple[float, ...], float | None] | None:
    height, width = image.shape[:2]
    recognizer.detector.setInputSize((int(width), int(height)))
    started = time.perf_counter()
    _, faces = recognizer.detector.detect(image)
    timings["detect"].append(time.perf_counter() - started)
    face_index = _largest_index(faces, np)
    if face_index is None:
        return None
    if on_detection is not None:
        on_detection()

    from face_auth.recognizers import AlignedFace, _ARCFACE_TEMPLATE

    row = faces[face_index]
    landmarks = np.asarray(row[4:14], dtype=np.float32).reshape(5, 2)
    started = time.perf_counter()
    aligned = _align_auraface(recognizer, image, landmarks)
    timings["align"].append(time.perf_counter() - started)
    started = time.perf_counter()
    embedding = recognizer.embed(AlignedFace(aligned, landmarks))
    timings["embed"].append(time.perf_counter() - started)
    return embedding, _yaw(landmarks, np)


def _align_auraface(recognizer: Any, image: Any, landmarks: Any) -> Any:
    from face_auth.recognizers import _ARCFACE_TEMPLATE

    transform, _ = recognizer.cv2.estimateAffinePartial2D(
        landmarks,
        _ARCFACE_TEMPLATE,
        method=recognizer.cv2.LMEDS,
    )
    if transform is None:
        raise ValueError("alignment_failed")
    return recognizer.cv2.warpAffine(
        image,
        transform,
        (112, 112),
        flags=recognizer.cv2.INTER_LINEAR,
        borderMode=recognizer.cv2.BORDER_CONSTANT,
        borderValue=0,
    )


def _normalize(values: Any, np: Any) -> tuple[float, ...]:
    vector = np.asarray(values, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(vector))
    if not math.isfinite(norm) or norm <= 0:
        raise ValueError("invalid_embedding")
    return tuple(float(value) for value in vector / norm)


def _mean_template(records: list[dict[str, Any]], np: Any) -> tuple[float, ...]:
    values = np.asarray([record["embedding"] for record in records], dtype=np.float32)
    return _normalize(np.mean(values, axis=0), np)


def _frontal_record(records: list[dict[str, Any]]) -> dict[str, Any]:
    return min(
        records,
        key=lambda record: (
            abs(record["yaw"]) if record["yaw"] is not None else float("inf"),
            record["content_hash"],
        ),
    )


def _cosine(left: tuple[float, ...], right: tuple[float, ...]) -> float:
    return max(-1.0, min(1.0, sum(a * b for a, b in zip(left, right, strict=True))))


def _templates(
    people: dict[str, list[dict[str, Any]]],
    np: Any,
    strategy: str,
) -> dict[str, tuple[float, ...]]:
    result: dict[str, tuple[float, ...]] = {}
    for person, records in people.items():
        if len(records) < 4:
            continue
        chosen = _selected_template_records(records, strategy)
        result[person] = (
            chosen[0]["embedding"]
            if strategy == "single_frontal"
            else _mean_template(chosen, np)
        )
    return result


def _pair_scores(
    queries: dict[str, list[dict[str, Any]]],
    templates: dict[str, tuple[float, ...]],
) -> tuple[list[float], list[float]]:
    genuine: list[float] = []
    impostor: list[float] = []
    for person, records in queries.items():
        for record in records:
            if person not in templates:
                continue
            genuine.append(_cosine(record["embedding"], templates[person]))
            for other, template in templates.items():
                if other != person:
                    impostor.append(_cosine(record["embedding"], template))
    return genuine, impostor


def _calibration_scores(
    queries: dict[str, list[dict[str, Any]]],
    templates: dict[str, tuple[float, ...]],
) -> tuple[list[float], list[float]]:
    return _pair_scores(queries, templates)


def _detailed_pair_scores(
    queries: dict[str, list[dict[str, Any]]],
    templates: dict[str, tuple[float, ...]],
) -> list[dict[str, Any]]:
    scores: list[dict[str, Any]] = []
    for query_person, records in queries.items():
        for record in records:
            for template_person, template in templates.items():
                scores.append(
                    {
                        "query_person": query_person,
                        "query_session": record["session"],
                        "template_person": template_person,
                        "genuine": query_person == template_person,
                        "score": _cosine(record["embedding"], template),
                    }
                )
    return scores


def _distinct_participant_pair_count(
    queries: dict[str, list[dict[str, Any]]],
    templates: dict[str, tuple[float, ...]],
) -> int:
    return len(
        {
            tuple(sorted((query_person, template_person)))
            for query_person in queries
            for template_person in templates
            if query_person != template_person
        }
    )


def _cluster_bootstrap_metrics(
    score_rows: list[dict[str, Any]],
    threshold: float | None,
    seed: int,
) -> dict[str, Any]:
    if threshold is None:
        return {
            "method": "hierarchical participant/session cluster bootstrap",
            "replicates": 0,
            "far_95_ci": None,
            "frr_95_ci": None,
            "gar_95_ci": None,
        }
    query_people = sorted({row["query_person"] for row in score_rows})
    template_people = sorted({row["template_person"] for row in score_rows})
    sessions_by_person = {
        person: sorted(
            {
                row["query_session"]
                for row in score_rows
                if row["query_person"] == person
            }
        )
        for person in query_people
    }
    if len(query_people) < 2 or len(template_people) < 2:
        return {
            "method": "hierarchical participant/session cluster bootstrap",
            "replicates": 0,
            "far_95_ci": None,
            "frr_95_ci": None,
            "gar_95_ci": None,
        }

    import numpy as np

    randomizer = np.random.default_rng(seed)
    far_values: list[float] = []
    frr_values: list[float] = []
    for _ in range(CLUSTER_BOOTSTRAP_REPLICATES):
        query_sample = randomizer.choice(
            query_people,
            size=len(query_people),
            replace=True,
        ).tolist()
        template_sample = randomizer.choice(
            template_people,
            size=len(template_people),
            replace=True,
        ).tolist()
        query_counts = Counter(query_sample)
        template_counts = Counter(template_sample)
        session_counts: dict[str, Counter[str]] = {}
        for person, participant_count in query_counts.items():
            sessions = sessions_by_person[person]
            session_counts[person] = Counter(
                randomizer.choice(
                    sessions,
                    size=len(sessions) * participant_count,
                    replace=True,
                ).tolist()
            )

        impostor_trials = false_accepts = genuine_trials = false_rejects = 0
        for row in score_rows:
            query_person = row["query_person"]
            query_weight = session_counts.get(query_person, Counter())[
                row["query_session"]
            ]
            if row["genuine"]:
                weight = query_weight
                genuine_trials += weight
                false_rejects += weight * (row["score"] < threshold)
                continue
            weight = query_weight * template_counts[row["template_person"]]
            impostor_trials += weight
            false_accepts += weight * (row["score"] >= threshold)
        if impostor_trials and genuine_trials:
            far_values.append(false_accepts / impostor_trials)
            frr_values.append(false_rejects / genuine_trials)

    def interval(values: list[float]) -> dict[str, float] | None:
        if not values:
            return None
        ordered = sorted(values)
        return {
            "lower": ordered[math.floor(0.025 * (len(ordered) - 1))],
            "upper": ordered[math.ceil(0.975 * (len(ordered) - 1))],
            "confidence": 0.95,
        }

    frr_interval = interval(frr_values)
    return {
        "method": (
            "Bootstrap reweights participant identities and nested query sessions; "
            "template identities are resampled as participant clusters."
        ),
        "replicates": len(far_values),
        "far_95_ci": interval(far_values),
        "frr_95_ci": frr_interval,
        "gar_95_ci": (
            {
                "lower": 1 - frr_interval["upper"],
                "upper": 1 - frr_interval["lower"],
                "confidence": 0.95,
            }
            if frr_interval is not None
            else None
        ),
        "limitations": (
            "Approximate cluster uncertainty; template-session variation and "
            "external population uncertainty are not fully represented."
        ),
    }


def _choose_threshold(impostor_scores: list[float], target_far: float = 1e-3) -> float | None:
    if not impostor_scores or 1 / len(impostor_scores) > target_far:
        return None
    candidates = sorted(
        {0.0, 1.0, math.nextafter(max(impostor_scores), math.inf), *impostor_scores}
    )
    allowed = [
        threshold
        for threshold in candidates
        if sum(score >= threshold for score in impostor_scores) / len(impostor_scores)
        <= target_far
    ]
    return min(allowed) if allowed else 1.0


def _wilson_interval(successes: int, trials: int) -> dict[str, float] | None:
    if trials <= 0:
        return None
    proportion = successes / trials
    z_squared = WILSON_Z_95**2
    denominator = 1 + z_squared / trials
    center = (proportion + z_squared / (2 * trials)) / denominator
    margin = (
        WILSON_Z_95
        * math.sqrt(
            proportion * (1 - proportion) / trials
            + z_squared / (4 * trials**2)
        )
        / denominator
    )
    return {
        "confidence": 0.95,
        "lower": max(0.0, center - margin),
        "upper": min(1.0, center + margin),
    }


def _rates(
    genuine: list[float],
    impostor: list[float],
    threshold: float | None,
) -> dict[str, Any]:
    if threshold is None:
        return {
            "threshold": None,
            "false_accepts": None,
            "impostor_pair_count": len(impostor),
            "far": None,
            "far_wilson_95_ci": None,
            "false_rejects": None,
            "genuine_pair_count": len(genuine),
            "frr": None,
            "gar": None,
            "frr_wilson_95_ci": None,
        }
    false_accepts = sum(score >= threshold for score in impostor)
    false_rejects = sum(score < threshold for score in genuine)
    return {
        "threshold": threshold,
        "false_accepts": false_accepts,
        "impostor_pair_count": len(impostor),
        "far": false_accepts / len(impostor) if impostor else None,
        "far_wilson_95_ci": _wilson_interval(false_accepts, len(impostor)),
        "false_rejects": false_rejects,
        "genuine_pair_count": len(genuine),
        "frr": false_rejects / len(genuine) if genuine else None,
        "gar": (
            1 - false_rejects / len(genuine)
            if genuine
            else None
        ),
        "frr_wilson_95_ci": _wilson_interval(false_rejects, len(genuine)),
    }


def _eer_report(
    genuine: list[float],
    impostor: list[float],
) -> dict[str, Any]:
    warning = (
        "EER suppressed: fewer than 30 genuine pairs; not an accuracy estimate."
        if len(genuine) < MIN_GENUINE_PAIRS_FOR_EER_HEADLINE
        else None
    )
    return {
        "value": (
            _eer(genuine, impostor)
            if len(genuine) >= MIN_GENUINE_PAIRS_FOR_EER_HEADLINE
            else None
        ),
        "genuine_pair_count": len(genuine),
        "impostor_pair_count": len(impostor),
        "warning": warning,
    }


def _detection_recall(successes: int, trials: int) -> dict[str, Any]:
    return {
        "detected_images": successes,
        "detection_attempts": trials,
        "recall": successes / trials if trials else None,
        "wilson_95_ci": _wilson_interval(successes, trials),
    }


def _eer(genuine: list[float], impostor: list[float]) -> float | None:
    if not genuine or not impostor:
        return None
    candidates = sorted({0.0, 1.0, *genuine, *impostor})
    rates = [
        (
            sum(score >= threshold for score in impostor) / len(impostor),
            sum(score < threshold for score in genuine) / len(genuine),
        )
        for threshold in candidates
    ]
    return min((far + frr) / 2 for far, frr in rates)


def _summary(values: list[float]) -> dict[str, float | int | None]:
    if not values:
        return {"count": 0, "min": None, "median": None, "mean": None, "max": None}
    ordered = sorted(values)
    return {
        "count": len(ordered),
        "min": ordered[0],
        "median": statistics.median(ordered),
        "mean": statistics.fmean(ordered),
        "max": ordered[-1],
    }


def _peak_memory_bytes() -> int | None:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
                ("PrivateUsage", ctypes.c_size_t),
            ]

        counters = PROCESS_MEMORY_COUNTERS_EX()
        counters.cb = ctypes.sizeof(counters)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        get_memory_info = psapi.GetProcessMemoryInfo
        get_memory_info.argtypes = (
            wintypes.HANDLE,
            ctypes.POINTER(PROCESS_MEMORY_COUNTERS_EX),
            wintypes.DWORD,
        )
        get_memory_info.restype = wintypes.BOOL
        process = kernel32.GetCurrentProcess()
        success = get_memory_info(
            process,
            ctypes.byref(counters),
            counters.cb,
        )
        return int(counters.PeakWorkingSetSize) if success else None
    try:
        import resource

        usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return int(usage if sys.platform == "darwin" else usage * 1024)
    except (ImportError, AttributeError, OSError):
        return None


def _latency_summary(values: list[float]) -> dict[str, int | float | None]:
    if not values:
        return {
            "count": 0,
            "cold_seconds": None,
            "warm_median_seconds": None,
            "p95_seconds": None,
        }
    ordered = sorted(values)
    percentile_95 = ordered[max(0, math.ceil(len(ordered) * 0.95) - 1)]
    return {
        "count": len(values),
        "cold_seconds": values[0],
        "warm_median_seconds": (
            statistics.median(values[1:]) if len(values) > 1 else None
        ),
        "p95_seconds": percentile_95,
    }


def _protocol_descriptions(calibration_fraction: float) -> dict[str, str]:
    calibration_percent = round(calibration_fraction * 100)
    heldout_percent = 100 - calibration_percent
    mode = (
        "identity-disjoint 50/50 calibration/held-out"
        if calibration_fraction == IDENTITY_DISJOINT_CALIBRATION_FRACTION
        else "identity-disjoint 80/20 calibration/held-out"
    )
    return {
        "split": (
            "A seeded participant-level cohort split is identity-disjoint. "
            "Within each participant and cohort, exact-byte duplicates and "
            "16x16 DCT perceptual-hash near-duplicates are grouped; template and "
            "probe images are assigned by capture-session components."
        ),
        "template_selection": (
            "Calibration and held-out templates use the same rule: select the "
            "four template-session embeddings with the lowest absolute yaw "
            "proxy and average them, or select the single lowest-yaw embedding. "
            "Probe images come from separate capture sessions."
        ),
        "threshold_selection": (
            "The threshold is selected only from calibration-cohort impostor "
            "scores. The smallest resolvable empirical FAR is 1/n calibration "
            "impostor pairs; no threshold is reported when that resolution is "
            "above the target FAR of 1e-3."
        ),
        "participant_allocation": (
            f"Seeded {mode} split: {calibration_percent}% calibration and "
            f"{heldout_percent}% held-out participants; participant identities "
            "do not overlap."
        ),
    }


def _make_templates_and_scores(
    model_records: dict[str, dict[str, list[dict[str, Any]]]],
    np: Any,
    group_for_person: dict[str, str] | None = None,
    detection_by_person: dict[str, dict[str, dict[str, int]]] | None = None,
    seed: int = 0,
    min_group_size: int = MIN_GROUP_SIZE,
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    strategies = ("averaged_four", "single_frontal")
    for model_name, people in model_records.items():
        calibration_templates_data = {
            person: [
                record for record in records
                if record["split"] == "calibration_template"
            ]
            for person, records in people.items()
            if sum(
                record["split"] == "calibration_template" for record in records
            ) >= 4
        }
        calibration_queries = {
            person: [
                record for record in records
                if record["split"] == "calibration_probe"
            ]
            for person, records in people.items()
            if any(record["split"] == "calibration_probe" for record in records)
        }
        heldout_templates_data = {
            person: [
                record for record in records
                if record["split"] == "heldout_template"
            ]
            for person, records in people.items()
            if sum(
                record["split"] == "heldout_template" for record in records
            ) >= 4
        }
        heldout_queries = {
            person: [
                record for record in records
                if record["split"] == "heldout_probe"
            ]
            for person, records in people.items()
            if any(record["split"] == "heldout_probe" for record in records)
        }
        if set(calibration_templates_data) & set(heldout_templates_data):
            raise ValueError("participant_cohort_overlap")
        model_result: dict[str, Any] = {}
        for strategy in strategies:
            calibration_templates = _templates(
                calibration_templates_data,
                np,
                strategy,
            )
            heldout_templates = _templates(
                heldout_templates_data,
                np,
                strategy,
            )
            calibration_genuine, calibration_impostor = _calibration_scores(
                calibration_queries,
                calibration_templates,
            )
            test_genuine, test_impostor = _pair_scores(
                heldout_queries,
                heldout_templates,
            )
            threshold = _choose_threshold(calibration_impostor)
            score_rows = _detailed_pair_scores(
                heldout_queries,
                heldout_templates,
            )
            grid = [
                _rates(test_genuine, test_impostor, step / 20)
                for step in range(21)
            ]
            points = sorted({0.0, 0.5, 0.8, 0.9, 0.95, 0.99, 1.0})
            selected_metrics = _rates(test_genuine, test_impostor, threshold)
            selected_metrics["cluster_bootstrap_95_ci"] = (
                _cluster_bootstrap_metrics(score_rows, threshold, seed)
            )
            calibration_false_accepts = (
                sum(score >= threshold for score in calibration_impostor)
                if threshold is not None
                else None
            )
            resolution = (
                1 / len(calibration_impostor)
                if calibration_impostor
                else None
            )
            threshold_status = (
                "threshold not resolvable at this sample size"
                if calibration_impostor and resolution > TARGET_FAR
                else "empirical threshold generated; target FAR not established"
                if threshold is not None
                else "no calibration impostor pairs"
            )
            model_result[strategy] = {
                "counts": {
                    "calibration_genuine_pairs": len(calibration_genuine),
                    "calibration_impostor_pairs": len(calibration_impostor),
                    "heldout_genuine_pairs": len(test_genuine),
                    "heldout_impostor_pairs": len(test_impostor),
                    "calibration_participants": len(calibration_templates),
                    "calibration_query_participants": len(calibration_queries),
                    "heldout_participants": len(heldout_templates),
                    "heldout_query_participants": len(heldout_queries),
                    "calibration_distinct_participant_pairs": (
                        _distinct_participant_pair_count(
                            calibration_queries,
                            calibration_templates,
                        )
                    ),
                    "heldout_distinct_participant_pairs": (
                        _distinct_participant_pair_count(
                            heldout_queries,
                            heldout_templates,
                        )
                    ),
                },
                "photo_allocation": {
                    **_photo_allocation(
                        heldout_templates_data,
                        heldout_queries,
                        strategy,
                    ),
                    "calibration_split_photo_count": sum(
                        len(records)
                        for records in calibration_templates_data.values()
                    ),
                    "heldout_split_photo_count": sum(
                        len(records)
                        for records in heldout_templates_data.values()
                    ),
                    "allocation_rule": (
                        "Participant cohorts are identity-disjoint. Template and "
                        "probe captures are session-disjoint within each cohort. "
                        "Source identifiers are not emitted."
                    ),
                },
                "score_summary": {
                    "genuine": _summary(test_genuine),
                    "impostor": _summary(test_impostor),
                },
                "threshold_at_far_1e-3": {
                    "target_far": TARGET_FAR,
                    "status": threshold_status,
                    "interpretation": (
                        "A resolvable empirical threshold is not evidence that "
                        "the target FAR is achieved in the population."
                    ),
                    "message": (
                        threshold_status
                        if threshold_status
                        == "threshold not resolvable at this sample size"
                        else None
                    ),
                    "threshold": threshold,
                    "calibration_impostor_pairs": len(calibration_impostor),
                    "minimum_resolvable_far": resolution,
                    "calibration_false_accepts": calibration_false_accepts,
                    "highest_calibration_impostor_score": max(
                        calibration_impostor,
                        default=None,
                    ),
                    "highest_heldout_impostor_score": max(
                        test_impostor,
                        default=None,
                    ),
                    "heldout_metrics": selected_metrics,
                    "heldout_impostor_pairs_at_or_above_threshold": (
                        selected_metrics["false_accepts"]
                    ),
                },
                "heldout_far_frr_by_threshold": [
                    _rates(test_genuine, test_impostor, point)
                    for point in points
                ],
                "heldout_eer": _eer_report(test_genuine, test_impostor),
                "roc_grid": grid,
                "template_count": len(heldout_templates),
            }
            if group_for_person is not None and detection_by_person is not None:
                model_result[strategy]["group_metrics"] = _group_metrics(
                    heldout_queries,
                    heldout_templates,
                    threshold,
                    group_for_person,
                    detection_by_person[model_name],
                    min_group_size,
                )
        four = model_result["averaged_four"]
        single = model_result["single_frontal"]
        model_result["template_strategy_comparison"] = {
            "averaged_four_genuine": four["score_summary"]["genuine"],
            "single_frontal_genuine": single["score_summary"]["genuine"],
            "averaged_four_impostor": four["score_summary"]["impostor"],
            "single_frontal_impostor": single["score_summary"]["impostor"],
            "averaged_four_eer": four["heldout_eer"],
            "single_frontal_eer": single["heldout_eer"],
        }
        model_result["leave_one_person_out"] = {
            "supported": False,
            "reason": (
                "Identity-disjoint cohorts are used; leave-one-person-out "
                "within the held-out cohort is not used for threshold selection."
            ),
        }
        result[model_name] = model_result
    return result


def _group_metrics(
    heldout: dict[str, list[dict[str, Any]]],
    templates: dict[str, tuple[float, ...]],
    threshold: float | None,
    group_for_person: dict[str, str],
    detection_by_person: dict[str, dict[str, int]],
    min_group_size: int = MIN_GROUP_SIZE,
) -> dict[str, Any]:
    min_group_size = validate_min_group_size(min_group_size)
    labels = sorted(set(group_for_person.values()))
    safe_labels = {
        label: f"group_{index + 1}" for index, label in enumerate(labels)
    }
    safe_group_for_person = {
        person: safe_labels[label] for person, label in group_for_person.items()
    }
    evaluated_people = {
        person
        for person, records in heldout.items()
        if records and person in templates
    }
    members_by_group = {
        group: [
            person for person, label in safe_group_for_person.items()
            if label == group and person in evaluated_people
        ]
        for group in safe_labels.values()
    }
    suppressed_groups = [
        group
        for group, members in members_by_group.items()
        if len(members) < min_group_size
    ]
    result: dict[str, Any] = {
        "suppressed_small_group": {
            "group_count": len(suppressed_groups),
            "participant_count": sum(
                len(members_by_group[group]) for group in suppressed_groups
            ),
        }
    }
    for group in sorted(members_by_group):
        member_names = members_by_group[group]
        if len(member_names) < min_group_size:
            continue
        group_queries = {
            person: records
            for person, records in heldout.items()
            if safe_group_for_person.get(person) == group
        }
        genuine, impostor = _pair_scores(group_queries, templates)
        rates = _rates(genuine, impostor, threshold)
        false_accepts = (
            sum(score >= threshold for score in impostor)
            if threshold is not None
            else None
        )
        decoded_images = sum(
            detection_by_person.get(person, {}).get("decoded_images", 0)
            for person in member_names
        )
        detection_attempts = sum(
            detection_by_person.get(person, {}).get("detection_attempts", 0)
            for person in member_names
        )
        detections = sum(
            detection_by_person.get(person, {}).get("detections", 0)
            for person in member_names
        )
        no_face_detected = sum(
            detection_by_person.get(person, {}).get("no_face_detected", 0)
            for person in member_names
        )
        result[group] = {
            "participant_count": len(member_names),
            "heldout_genuine_pair_count": len(genuine),
            "heldout_impostor_pair_count": len(impostor),
            "genuine_score_summary": _summary(genuine),
            "impostor_score_summary": _summary(impostor),
            "heldout_metrics_at_global_calibration_threshold": {
                **rates,
                "false_accepts": false_accepts,
            },
            "heldout_eer": _eer_report(genuine, impostor),
            "detection_counts": {
                "decoded_images": decoded_images,
                "detection_attempts": detection_attempts,
                "detections": detections,
                "no_face_detected": no_face_detected,
            },
            "detection_recall": _detection_recall(detections, detection_attempts),
            "failure_to_detect_rate": (
                1 - detections / detection_attempts
                if detection_attempts
                else None
            ),
            "rule_of_three_upper_far_if_zero_false_accepts": (
                min(1.0, 3 / len(impostor))
                if impostor and false_accepts == 0
                else None
            ),
        }
    return result


def _run(args: argparse.Namespace) -> tuple[Path, dict[str, Any]]:
    data_root, output = validate_locations(
        args.data,
        args.out,
        overwrite=getattr(args, "overwrite", False),
    )
    if getattr(args, "seed", None) is None:
        raise ValueError("split_seed_required")
    minimum_people = _required_participants(args)
    people_dirs, photo_counts, layout_errors = _layout_summary(
        data_root,
        minimum_people,
    )
    if len(people_dirs) < minimum_people:
        raise ValueError(f"too_few_people_minimum_{minimum_people}")
    if layout_errors:
        raise ValueError("invalid_layout")
    calibration_fraction = _calibration_fraction(args, len(people_dirs))
    session_manifest_path = validate_session_manifest_location(
        getattr(args, "sessions", None),
        data_root,
        output,
    )
    group_map_path = validate_group_map_location(
        getattr(args, "groups", None),
        data_root,
        output,
    )
    _set_offline_flags()
    os.environ.setdefault("OPENCV_IO_MAX_IMAGE_PIXELS", str(MAX_IMAGE_PIXELS))
    import numpy as np

    import cv2
    from insightface.app.common import Face

    from face_auth.providers import CPU_PROVIDER
    from face_auth.recognizers import (
        AuraFaceYuNetRecognizer,
        InsightFaceBuffaloRecognizer,
    )

    model_root_value = os.environ.get(FACE_MODEL_ROOT_ENV)
    if not model_root_value:
        raise ValueError("model_root_missing")
    model_root = validate_model_root(Path(model_root_value))
    cv2.setNumThreads(1)
    if hasattr(cv2, "setLogLevel") and hasattr(cv2, "LOG_LEVEL_SILENT"):
        cv2.setLogLevel(cv2.LOG_LEVEL_SILENT)

    people_dirs = sorted(people_dirs, key=lambda entry: entry.name.casefold())
    group_for_person = _read_group_map(
        group_map_path,
        {person.name for person in people_dirs},
    )
    paths_by_person, split_plan, split_summary = _collect_split_plan(
        people_dirs,
        session_manifest_path,
        args.seed,
        cv2,
        np,
        calibration_fraction,
        minimum_people,
    )
    image_count = sum(len(records) for records in split_plan.values())

    model_load_seconds: dict[str, float] = {}
    model_objects: dict[str, Any] = {}
    start = time.perf_counter()
    model_objects["buffalo_l"] = _load_model(
        InsightFaceBuffaloRecognizer,
        model_root,
        CPU_PROVIDER,
    )
    model_load_seconds["buffalo_l"] = time.perf_counter() - start
    start = time.perf_counter()
    model_objects["auraface_yunet"] = _load_model(
        AuraFaceYuNetRecognizer,
        model_root,
        CPU_PROVIDER,
    )
    model_load_seconds["auraface_yunet"] = time.perf_counter() - start

    model_records: dict[str, dict[str, list[dict[str, Any]]]] = {
        name: {} for name in model_objects
    }
    stage_values = {
        model: {stage: [] for stage in ("detect", "align", "embed")}
        for model in model_objects
    }
    errors: Counter[str] = Counter()
    for category in (
        "cross_participant_duplicate",
        "cross_participant_near_duplicate",
        "insufficient_images_after_near_duplicate_grouping",
        "insufficient_separated_sessions",
    ):
        if split_summary.get(category, 0):
            errors[category] += split_summary[category]
    no_face_counts: Counter[str] = Counter()
    detection_attempt_counts: Counter[str] = Counter()
    detection_success_counts: Counter[str] = Counter()
    decoded_images = 0
    detection_by_person: dict[str, dict[str, dict[str, int]]] = {
        name: {} for name in model_objects
    }
    for person in people_dirs:
        person_key = person.name
        if person_key not in split_plan:
            continue
        person_paths = paths_by_person[person_key]
        person_decoded_images = 0
        person_no_face: Counter[str] = Counter()
        person_detection_attempts: Counter[str] = Counter()
        person_detections: Counter[str] = Counter()
        unique_files = [
            (
                person_paths[record["filename"]],
                record["content_hash"],
                record["split"],
                record["session"],
            )
            for record in split_plan[person_key].values()
        ]
        records_by_model: dict[str, list[dict[str, Any]]] = {
            name: [] for name in model_objects
        }
        for path, content_hash, split, session in unique_files:
            try:
                image_bytes = path.read_bytes()
                image = _decode_image(image_bytes, path.suffix, cv2, np)
            except Exception as exc:
                if isinstance(exc, NetworkAccessBlocked):
                    raise
                errors[_classify_exception(exc)] += 1
                continue
            finally:
                image_bytes = None

            decoded_images += 1
            person_decoded_images += 1
            for model_name, recognizer in model_objects.items():
                timings = stage_values[model_name]
                detection_attempt_counts[model_name] += 1
                person_detection_attempts[model_name] += 1

                def record_detection() -> None:
                    detection_success_counts[model_name] += 1
                    person_detections[model_name] += 1

                try:
                    if model_name == "buffalo_l":
                        result = _analyze_buffalo(
                            recognizer,
                            image,
                            np,
                            Face,
                            timings,
                            record_detection,
                        )
                    else:
                        result = _analyze_auraface(
                            recognizer,
                            image,
                            np,
                            timings,
                            record_detection,
                        )
                    if result is None:
                        no_face_counts[model_name] += 1
                        person_no_face[model_name] += 1
                        continue
                    embedding, face_yaw = result
                    records_by_model[model_name].append(
                        {
                            "content_hash": content_hash,
                            "embedding": embedding,
                            "yaw": face_yaw,
                            "split": split,
                            "session": session,
                        }
                    )
                except Exception as exc:
                    if isinstance(exc, NetworkAccessBlocked):
                        raise
                    errors[_classify_exception(exc)] += 1
            del image
        for model_name in model_objects:
            model_records[model_name][person_key] = records_by_model[model_name]
            detection_by_person[model_name][person_key] = {
                "decoded_images": person_decoded_images,
                "detection_attempts": person_detection_attempts[model_name],
                "detections": person_detections[model_name],
                "no_face_detected": person_no_face[model_name],
            }

    model_results = _make_templates_and_scores(
        model_records,
        np,
        group_for_person,
        detection_by_person,
        args.seed,
        validate_min_group_size(getattr(args, "min_group_size", MIN_GROUP_SIZE)),
    )
    for model_name, model_result in model_results.items():
        model_result["model_load_seconds"] = model_load_seconds[model_name]
        model_result["latency_seconds"] = {
            stage: _latency_summary(stage_values[model_name][stage])
            for stage in ("detect", "align", "embed")
        }
        model_result["detection_counts"] = {
            "decoded_images": decoded_images,
            "detection_attempts": detection_attempt_counts[model_name],
            "detections": detection_success_counts[model_name],
            "no_face_detected": no_face_counts[model_name],
        }
        model_result["detection_recall"] = _detection_recall(
            detection_success_counts[model_name],
            detection_attempt_counts[model_name],
        )
        model_result["failure_to_detect_rate"] = (
            1
            - detection_success_counts[model_name]
            / detection_attempt_counts[model_name]
            if detection_attempt_counts[model_name]
            else None
        )
        model_result["detector_comparison_note"] = (
            "Different detectors are being compared on a small sample; "
            "recall is descriptive, not a significance or fairness result."
        )

    synthetic_timing = _include_synthetic_timing(
        args,
        model_objects,
        cv2,
        np,
        errors,
    )
    _ensure_no_network_attempts()
    person_count = len(split_plan)
    pair_counts = {
        "genuine": {
            name: {
                strategy: metrics["counts"]["heldout_genuine_pairs"]
                for strategy, metrics in model_results[name].items()
                if strategy in {"averaged_four", "single_frontal"}
            }
            for name in model_results
        },
        "impostor": {
            name: {
                strategy: metrics["counts"]["heldout_impostor_pairs"]
                for strategy, metrics in model_results[name].items()
                if strategy in {"averaged_four", "single_frontal"}
            }
            for name in model_results
        },
    }
    payload = {
        "counts": {
            "people": person_count,
            "images": image_count,
            "source_images": sum(len(paths) for paths in paths_by_person.values()),
            "unique_images_after_near_duplicate_grouping": image_count,
            "unique_images_processed": decoded_images,
            "photos_per_person": photo_counts,
            "genuine_pairs": pair_counts["genuine"],
            "impostor_pairs": pair_counts["impostor"],
        },
        "split": {
            "seed": args.seed,
            "mode": (
                "seeded_identity_disjoint_50_50_calibration_cohort"
                if getattr(args, "identity_disjoint_calibration", False)
                else "seeded_identity_disjoint_80_20"
            ),
            "calibration_fraction": split_summary["calibration_fraction"],
            "calibration_participants": split_summary["calibration_participants"],
            "heldout_participants": split_summary["heldout_participants"],
            "near_duplicate_group_count": split_summary["near_duplicate_groups"],
            "cross_participant_duplicate": split_summary[
                "cross_participant_duplicate"
            ],
            "near_duplicate_method": (
                "16x16 DCT perceptual hash, Hamming distance <= 12; "
                "cross-participant near-duplicate images are excluded."
            ),
            "session_allocation": (
                "The smallest session component is the probe; seeded ties are "
                "deterministic, and near-duplicate-linked sessions stay together."
            ),
            "participant_allocation": _protocol_descriptions(
                split_summary["calibration_fraction"]
            )["participant_allocation"],
        },
        "protocol": {
            "latency_batch_size": 1,
            **_protocol_descriptions(calibration_fraction),
            "detector_comparison": (
                "Different detectors, small sample; confidence intervals are "
                "descriptive and do not establish detector superiority."
            ),
        },
        "models": model_results,
        "errors_by_model": _per_model_error_summary(no_face_counts),
        "synthetic_noise_timing": synthetic_timing,
        "minimum_login_floor_recommendation_seconds": None,
        "minimum_login_floor_note": (
            "Deferred: generated no-face frames do not reach the embedding and "
            "account-outcome paths; evaluate with real faces before recommending "
            "a minimum login duration."
        ),
        "statistical_power": _statistical_power(model_results),
        "peak_ram_bytes": _peak_memory_bytes(),
        "errors": dict(sorted(errors.items())),
    }
    return output, payload


def _generated_stage_timing(
    recognizers: dict[str, Any],
    cv2: Any,
    np: Any,
    errors: Counter[str],
) -> dict[str, Any]:
    generator = np.random.default_rng(20261104)
    frame = generator.integers(0, 256, size=(480, 640, 3), dtype=np.uint8)
    crop = generator.integers(0, 256, size=(112, 112, 3), dtype=np.uint8)
    outcome_labels = ("unknown", "inactive", "admin", "locked", "eligible")
    no_face_outcomes = {
        "unknown": "generic_account_rejection",
        "inactive": "generic_account_rejection",
        "admin": "generic_account_rejection",
        "locked": "generic_locked_rejection",
        "eligible": "face_detection_failed",
    }
    results: dict[str, Any] = {}
    randomizer = random.Random(20261104)

    def detect(model_name: str, recognizer: Any) -> Any:
        started = time.perf_counter()
        if model_name == "buffalo_l":
            boxes, _ = recognizer.analysis.det_model.detect(
                frame,
                max_num=0,
                metric="default",
            )
        else:
            recognizer.detector.setInputSize((640, 480))
            _, boxes = recognizer.detector.detect(frame)
        return time.perf_counter() - started, boxes

    def embed(model_name: str, recognizer: Any) -> None:
        if model_name == "buffalo_l":
            recognizer.analysis.models["recognition"].get_feat(crop)
            return
        from face_auth.recognizers import AlignedFace, _ARCFACE_TEMPLATE

        recognizer.embed(AlignedFace(crop, _ARCFACE_TEMPLATE))

    def align(model_name: str, recognizer: Any) -> None:
        from face_auth.recognizers import _ARCFACE_TEMPLATE

        if model_name == "buffalo_l":
            recognition = recognizer.analysis.models["recognition"]
            face_align = recognition.get.__func__.__globals__["face_align"]
            face_align.norm_crop(frame, _ARCFACE_TEMPLATE)
            return
        _align_auraface(recognizer, frame, _ARCFACE_TEMPLATE)

    for model_name, recognizer in recognizers.items():
        try:
            for _ in range(3):
                detect(model_name, recognizer)
                align(model_name, recognizer)
                embed(model_name, recognizer)
            schedule = [
                label
                for label in outcome_labels
                for _ in range(30)
            ]
            randomizer.shuffle(schedule)
            path_samples: dict[str, list[float]] = {
                label: [] for label in outcome_labels
            }
            face_detections = 0
            for label in schedule:
                elapsed, boxes = detect(model_name, recognizer)
                path_samples[label].append(elapsed)
                if boxes is not None and len(boxes):
                    face_detections += 1
            align_samples: list[float] = []
            align_order = list(range(30))
            randomizer.shuffle(align_order)
            for _ in align_order:
                started = time.perf_counter()
                align(model_name, recognizer)
                align_samples.append(time.perf_counter() - started)
            embed_samples: list[float] = []
            embed_order = list(range(30))
            randomizer.shuffle(embed_order)
            for _ in embed_order:
                started = time.perf_counter()
                embed(model_name, recognizer)
                embed_samples.append(time.perf_counter() - started)
            results[model_name] = {
                "path_order_randomized": True,
                "warmup_samples_per_stage": 3,
                "outcome_paths": {
                    label: {
                        "sample_count": len(path_samples[label]),
                        "stages_run": ["detect"],
                        "request_stages_before_exit": [
                            "frame_variation",
                            "face_detection",
                        ],
                        "embedding_ran": False,
                        "response_when_no_face": no_face_outcomes[label],
                        "detect_only_seconds": _latency_summary(
                            path_samples[label]
                        ),
                    }
                    for label in outcome_labels
                },
                "generated_face_detections": face_detections,
                "detect_only": _latency_summary(
                    [sample for values in path_samples.values() for sample in values]
                ),
                "align_only": _latency_summary(align_samples),
                "embed_only": _latency_summary(embed_samples),
                "measurement_note": (
                    "Generated noise does not produce detections. Outcome paths "
                    "therefore measure detect only; alignment and embedding are "
                    "separate stage-only measurements on generated inputs and "
                    "are not end-to-end account-path timings."
                ),
            }
        except Exception as exc:
            if isinstance(exc, NetworkAccessBlocked):
                raise
            errors[_classify_exception(exc)] += 1
            results[model_name] = {
                "warmup_samples_per_stage": 3,
                "path_order_randomized": True,
                "outcome_paths": {},
                "generated_face_detections": None,
                "detect_only": _latency_summary([]),
                "align_only": _latency_summary([]),
                "embed_only": _latency_summary([]),
            }
    return {
        "generated_frames_only": True,
        "measurement_scope": (
            "Stage-level inference only, not a Flask/database timing test. Each "
            "outcome label runs the same detector-only operation on generated "
            "noise; embedding is measured separately on generated crops."
        ),
        "minimum_login_floor_recommendation_seconds": None,
        "recommendation_deferred_until_real_face_run": True,
        "models": results,
    }


def _include_synthetic_timing(
    args: argparse.Namespace,
    recognizers: dict[str, Any],
    cv2: Any,
    np: Any,
    errors: Counter[str],
) -> dict[str, Any] | None:
    if not getattr(args, "include_synthetic_timing", False):
        return None
    return _generated_stage_timing(recognizers, cv2, np, errors)


def _per_model_error_summary(
    no_face_counts: Counter[str],
) -> dict[str, dict[str, int]]:
    return {
        model_name: {"no_face_detected": int(count)}
        for model_name, count in sorted(no_face_counts.items())
    }


def _statistical_power(models: dict[str, Any]) -> dict[str, Any]:
    per_model: dict[str, Any] = {}
    for model_name, model in models.items():
        per_model[model_name] = {}
        for strategy in ("averaged_four", "single_frontal"):
            metrics = model[strategy]
            impostor_count = metrics["counts"]["heldout_impostor_pairs"]
            false_accepts = metrics["threshold_at_far_1e-3"][
                "heldout_impostor_pairs_at_or_above_threshold"
            ]
            per_model[model_name][strategy] = {
                "heldout_impostor_pair_count": impostor_count,
                "heldout_false_accept_count": false_accepts,
                "rule_of_three_upper_far_if_zero_false_accepts": (
                    min(1.0, 3 / impostor_count)
                    if impostor_count and false_accepts == 0
                    else None
                ),
                "limitations": (
                    "Pairs share people and images and are not independent; "
                    "pair counts overstate effective sample size. Zero false "
                    "accepts do not establish FAR below the rule-of-three bound."
                ),
                "rule_of_three_interpretation": (
                    "Naive pair-level reference only, not an independent-trial "
                    "confidence bound for this clustered dataset."
                ),
            }
    return {
        "by_model_and_strategy": per_model,
        "supported": (
            "Descriptive genuine/impostor score distributions, observed FAR/FRR "
            "on this held-out sample, and an empirical EER when both classes exist."
        ),
        "not_supported": (
            "Production-level FAR claims, demographic fairness conclusions, or "
            "stable FAR=1e-3 estimates when the independent participant count is small."
        ),
        "comparison_unit_warning": (
            "Impostor comparisons share query/enrolled participants and capture "
            "sessions; pair counts and distinct participant-pair counts are not "
            "independent trial counts."
        ),
    }


def _validate_split_only(
    args: argparse.Namespace,
) -> tuple[Path, dict[str, Any]]:
    data_root, output = validate_locations(
        args.data,
        args.out,
        overwrite=getattr(args, "overwrite", False),
    )
    if args.seed is None:
        raise ValueError("split_seed_required")
    minimum_people = _required_participants(args)
    people_dirs, photo_counts, layout_errors = _layout_summary(
        data_root,
        minimum_people,
    )
    if len(people_dirs) < minimum_people:
        raise ValueError(f"too_few_people_minimum_{minimum_people}")
    if layout_errors:
        raise ValueError("invalid_layout")
    calibration_fraction = _calibration_fraction(args, len(people_dirs))
    manifest_path = validate_session_manifest_location(
        args.sessions,
        data_root,
        output,
    )
    _set_offline_flags()
    os.environ.setdefault("OPENCV_IO_MAX_IMAGE_PIXELS", str(MAX_IMAGE_PIXELS))
    import numpy as np

    import cv2

    cv2.setNumThreads(1)
    _, plan, split_summary = _collect_split_plan(
        sorted(people_dirs, key=lambda entry: entry.name.casefold()),
        manifest_path,
        args.seed,
        cv2,
        np,
        calibration_fraction,
        minimum_people,
    )
    split_counts = Counter(
        record["split"]
        for participant_records in plan.values()
        for record in participant_records.values()
    )
    return output, {
        "status": "split_validated",
        "face_inference_performed": False,
        "counts": {
            "participants": len(plan),
            "source_images": sum(
                1
                for person in people_dirs
                for path in person.iterdir()
                if path.is_file()
                and not path.is_symlink()
                and path.suffix.lower() in SUPPORTED_SUFFIXES
            ),
            "unique_images_after_near_duplicate_grouping": sum(
                len(records) for records in plan.values()
            ),
            **split_summary,
            "calibration_template_images": split_counts["calibration_template"],
            "calibration_probe_images": split_counts["calibration_probe"],
            "heldout_template_images": split_counts["heldout_template"],
            "heldout_probe_images": split_counts["heldout_probe"],
            "cross_participant_duplicate": split_summary[
                "cross_participant_duplicate"
            ],
        },
        "photos_per_person": photo_counts,
        "split": {
            "seed": args.seed,
            "mode": (
                "seeded_identity_disjoint_50_50_calibration_cohort"
                if getattr(args, "identity_disjoint_calibration", False)
                else "seeded_identity_disjoint_80_20"
            ),
            "calibration_fraction": split_summary["calibration_fraction"],
            **_protocol_descriptions(calibration_fraction),
            "session_allocation": (
                "The smallest session component is the probe; seeded ties are "
                "deterministic, and near-duplicate-linked sessions stay together."
            ),
            "near_duplicate_method": (
                "16x16 DCT perceptual hash, Hamming distance <= 12; "
                "cross-participant near-duplicate images are excluded."
            ),
        },
        "errors": {
            category: count
            for category, count in split_summary.items()
            if category.startswith("cross_participant")
            or category.startswith("insufficient_")
            if count
        },
    }


def _check_plan(args: argparse.Namespace) -> tuple[dict[str, int | float], Counter[str]]:
    data_root = args.data.expanduser().resolve()
    errors: Counter[str] = Counter()
    if not data_root.is_dir() or _inside(data_root, REPO_ROOT):
        return {}, Counter({"invalid_data_location": 1})

    people_dirs, photo_counts, layout_errors = _layout_summary(
        data_root,
        minimum_people=0,
    )
    if layout_errors:
        errors["invalid_layout"] += layout_errors
    minimum_people = _required_participants(args)
    if len(people_dirs) < minimum_people:
        errors[f"too_few_people_minimum_{minimum_people}"] += (
            minimum_people - len(people_dirs)
        )
    if args.seed is None or args.seed < 0:
        errors["split_seed_required"] += 1

    images_by_person = {
        person.name: {
            path.name
            for path in person.iterdir()
            if path.is_file()
            and not path.is_symlink()
            and path.suffix.lower() in SUPPORTED_SUFFIXES
        }
        for person in people_dirs
    }
    source_image_count = sum(len(images) for images in images_by_person.values())
    for participant, image_names in images_by_person.items():
        if len(image_names) < MIN_PHOTOS_PER_PERSON:
            errors["insufficient_photos_per_participant"] += 1
        for image_name in image_names:
            image_path = data_root / participant / image_name
            try:
                _read_image_dimensions(image_path)
            except (OSError, ValueError):
                errors["invalid_image_header"] += 1

    sessions_by_person: dict[str, dict[str, str]] | None = None
    try:
        manifest_path = validate_session_manifest_location(
            args.sessions,
            data_root,
        )
        sessions_by_person = _read_session_manifest(
            manifest_path,
            images_by_person,
        )
    except ValueError as exc:
        category = str(exc)
        if category not in {
            "session_manifest_required",
            "invalid_session_manifest_location",
            "invalid_session_manifest",
        }:
            category = "invalid_session_manifest"
        errors[category] += 1
    if sessions_by_person is not None:
        for sessions in sessions_by_person.values():
            if len(set(sessions.values())) < 2:
                errors["insufficient_sessions_per_participant"] += 1

    try:
        group_map_path = validate_group_map_location(
            args.groups,
            data_root,
            None,
        )
        _read_group_map(
            group_map_path,
            {person.name for person in people_dirs},
        )
    except ValueError as exc:
        category = str(exc)
        if category not in {
            "invalid_group_map_location",
            "invalid_group_map",
        }:
            category = "invalid_group_map"
        errors[category] += 1

    counts: dict[str, int | float] = {
        "participants": len(people_dirs),
        "source_images": source_image_count,
        "photos_per_participant_min": photo_counts["min"],
        "photos_per_participant_median": photo_counts["median"],
        "photos_per_participant_max": photo_counts["max"],
        "minimum_sessions_per_participant": (
            min(
                (len(set(sessions.values())) for sessions in sessions_by_person.values()),
                default=0,
            )
            if sessions_by_person is not None
            else 0
        ),
    }
    return counts, errors


def _build_argument_parser() -> argparse.ArgumentParser:
    parser = _SafeArgumentParser(description=__doc__)
    parser.add_argument("--data", required=True, type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--groups", type=Path)
    parser.add_argument("--sessions", type=Path)
    parser.add_argument("--seed", type=int)
    parser.add_argument(
        "--min-people",
        type=int,
        default=MIN_EVALUATION_PARTICIPANTS,
        help="Raise the default minimum of 10 participants; 50/50 calibration requires at least 20.",
    )
    parser.add_argument("--min-group-size", type=int, default=MIN_GROUP_SIZE)
    parser.add_argument(
        "--identity-disjoint-calibration",
        action="store_true",
        help="Use identity-disjoint 50/50 cohorts; requires at least 20 participants.",
    )
    parser.add_argument("--include-synthetic-timing", action="store_true")
    parser.add_argument("--overwrite", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check-layout", action="store_true")
    mode.add_argument(
        "--check-plan",
        action="store_true",
        help=(
            "Check participant/photo/session counts, headers, seed and optional group map "
            "without loading models; minimums are 10 participants, or 20 for 50/50."
        ),
    )
    mode.add_argument("--validate-split", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_argument_parser()
    arguments = parser.parse_args(argv)
    if arguments.min_people < 2:
        _write_failure(None, "invalid_minimum_people")
        return 2
    try:
        validate_min_group_size(arguments.min_group_size)
    except ValueError:
        _write_failure(None, "invalid_min_group_size")
        return 2
    _set_offline_flags()
    if arguments.check_layout:
        try:
            data_root = arguments.data.expanduser().resolve()
            if not data_root.is_dir() or _inside(data_root, REPO_ROOT):
                raise ValueError("invalid_data_location")
            with _network_guard(), _silence_library_diagnostics():
                _, photo_counts, layout_errors = _layout_summary(
                    data_root,
                    arguments.min_people,
                )
                _ensure_no_network_attempts()
            print(
                json.dumps(
                    {
                        "people": sum(
                            1
                            for entry in data_root.iterdir()
                            if entry.is_dir() and not entry.is_symlink()
                        ),
                        "photos_per_person": photo_counts,
                        "layout_errors": layout_errors,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )
            return 0 if layout_errors == 0 else 2
        except NetworkAccessBlocked:
            _write_failure(None, "network_attempt")
            return 2
        except Exception as exc:
            category = (
                "invalid_data_location"
                if isinstance(exc, ValueError)
                and str(exc) == "invalid_data_location"
                else "invalid_layout"
            )
            _write_failure(None, category)
            return 2
    if arguments.check_plan:
        try:
            with (
                _network_guard(),
                _silence_library_diagnostics(),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
                _suppress_native_streams(),
            ):
                counts, errors = _check_plan(arguments)
                _ensure_no_network_attempts()
            payload = {
                "counts": counts,
                "errors": dict(sorted(errors.items())),
            }
            if errors:
                print(json.dumps(payload, sort_keys=True, separators=(",", ":")), file=sys.stderr)
                return 2
            print(
                json.dumps(
                    {"status": "plan_validated", **payload},
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )
            return 0
        except NetworkAccessBlocked:
            _write_failure(None, "network_attempt")
            return 2
        except Exception as exc:
            _write_failure(None, _classify_exception(exc))
            return 2
    if arguments.validate_split:
        if arguments.out is None:
            _write_failure(None, "invalid_arguments")
            return 2
        output: Path | None = None
        try:
            output = arguments.out.expanduser().resolve()
            if (
                arguments.sessions is not None
                and output == arguments.sessions.expanduser().resolve()
            ):
                output = None
                raise ValueError("output_matches_session_manifest")
            if (
                arguments.groups is not None
                and output == arguments.groups.expanduser().resolve()
            ):
                output = None
                raise ValueError("output_matches_group_map")
            with (
                _network_guard(),
                _silence_library_diagnostics(),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
                _suppress_native_streams(),
            ):
                output, payload = _validate_split_only(arguments)
                _ensure_no_network_attempts()
            _write_result(
                output,
                payload,
                overwrite=arguments.overwrite,
            )
            print(
                json.dumps(
                    {
                        "status": payload["status"],
                        "participants": payload["counts"]["participants"],
                        "images": payload["counts"][
                            "unique_images_after_near_duplicate_grouping"
                        ],
                    },
                    sort_keys=True,
                )
            )
            return 0
        except NetworkAccessBlocked:
            _write_failure(output, "network_attempt", arguments.data.expanduser().resolve())
            return 2
        except Exception as exc:
            category = _classify_exception(exc)
            if (
                isinstance(exc, ValueError)
                and str(exc).startswith("too_few_people_minimum_")
            ):
                category = str(exc)
            elif isinstance(exc, ValueError) and str(exc) in {
                "invalid_data_location",
                "output_inside_repository",
                "output_inside_data",
                "output_at_drive_root",
                "invalid_output_location",
                "session_manifest_required",
                "invalid_session_manifest_location",
                "invalid_session_manifest",
                "output_matches_session_manifest",
                "output_matches_group_map",
                "output_exists",
                "split_seed_required",
                "invalid_split_dataset",
                "invalid_cohort_sizes",
                "insufficient_identity_disjoint_calibration_cohort",
                "cross_participant_near_duplicate",
                "insufficient_images_for_split",
                "insufficient_separated_sessions",
                "insufficient_images_after_duplicate_grouping",
                "duplicate_group_crosses_session_split",
                "invalid_split_image",
                "too_few_people",
            }:
                category = str(exc)
            _write_failure(output, category, arguments.data.expanduser().resolve())
            return 2
    if arguments.out is None:
        _write_failure(None, "invalid_arguments")
        return 2
    output: Path | None = None
    try:
        output = arguments.out.expanduser().resolve()
        if (
            arguments.groups is not None
            and output == arguments.groups.expanduser().resolve()
        ):
            output = None
            raise ValueError("output_matches_group_map")
        if (
            arguments.sessions is not None
            and output == arguments.sessions.expanduser().resolve()
        ):
            output = None
            raise ValueError("output_matches_session_manifest")
        with (
            _network_guard(),
            _silence_library_diagnostics(),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
            _suppress_native_streams(),
        ):
            output, payload = _run(arguments)
        _write_result(output, payload, overwrite=arguments.overwrite)
        print(
            json.dumps(
                {
                    "status": "complete",
                    "people": payload["counts"]["people"],
                    "images": payload["counts"]["images"],
                    "error_categories": len(payload["errors"]),
                },
                sort_keys=True,
            )
        )
        return 0
    except NetworkAccessBlocked:
        _write_failure(output, "network_attempt", arguments.data.expanduser().resolve())
        return 2
    except Exception as exc:
        category = _classify_exception(exc)
        if (
            isinstance(exc, ValueError)
            and str(exc).startswith("too_few_people_minimum_")
        ):
            category = str(exc)
        elif isinstance(exc, ValueError) and str(exc) in {
            "invalid_data_location",
            "output_inside_repository",
            "output_inside_data",
            "output_at_drive_root",
            "invalid_output_location",
            "invalid_group_map_location",
            "output_matches_group_map",
            "output_exists",
            "invalid_min_group_size",
            "insufficient_identity_disjoint_calibration_cohort",
            "model_root_inside_repository",
            "invalid_group_map",
            "too_few_people",
            "invalid_layout",
            "session_manifest_required",
            "invalid_session_manifest_location",
            "invalid_session_manifest",
            "split_seed_required",
            "invalid_split_dataset",
            "invalid_cohort_sizes",
            "cross_participant_duplicate",
            "cross_participant_near_duplicate",
            "insufficient_images_for_split",
            "insufficient_separated_sessions",
            "insufficient_images_after_duplicate_grouping",
            "duplicate_group_crosses_session_split",
            "participant_cohort_overlap",
            "invalid_split_image",
            "output_matches_session_manifest",
        }:
            category = str(exc)
        _write_failure(output, category, arguments.data.expanduser().resolve())
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
