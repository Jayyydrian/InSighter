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
MAX_IMAGE_PIXELS = 20_000_000
MIN_PHOTOS_PER_PERSON = 6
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


def validate_locations(data: Path, output: Path) -> tuple[Path, Path]:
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
    return resolved_data, resolved_output


def validate_group_map_location(
    group_map: Path | None,
    data: Path,
    output: Path,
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
    if resolved_group_map == output:
        raise ValueError("output_matches_group_map")
    return resolved_group_map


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
    return {participant: label.strip() for participant, label in mapping.items()}


def _classify_exception(exc: BaseException) -> str:
    if isinstance(exc, NetworkAccessBlocked):
        return "network_attempt"
    if isinstance(exc, MemoryError):
        return "memory_limit"
    if isinstance(exc, (PermissionError, OSError)):
        return "file_or_runtime_io"
    if isinstance(exc, (ValueError, TypeError)):
        return "invalid_input"
    return "evaluation_error"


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
            output.write_text(
                json.dumps(
                    {"errors": errors},
                    sort_keys=True,
                    separators=(",", ":"),
                )
                + "\n",
                encoding="utf-8",
            )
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


def _split_image_hashes(content_hashes: list[str]) -> dict[str, str]:
    unique_hashes = sorted(set(content_hashes))
    if len(unique_hashes) < MIN_PHOTOS_PER_PERSON:
        return {content_hash: "ineligible" for content_hash in unique_hashes}
    calibration_count = max(
        5,
        min(
            len(unique_hashes) - 1,
            math.floor(0.8 * len(unique_hashes)),
        ),
    )
    return {
        content_hash: (
            "calibration" if index < calibration_count else "heldout"
        )
        for index, content_hash in enumerate(unique_hashes)
    }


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
    calibration: dict[str, list[dict[str, Any]]],
    np: Any,
    strategy: str,
) -> tuple[list[float], list[float]]:
    genuine: list[float] = []
    impostor: list[float] = []
    ordered_calibration = {
        person: sorted(records, key=lambda record: record["content_hash"])
        for person, records in calibration.items()
        if len(records) >= 5
    }
    for person, records in ordered_calibration.items():
        if len(records) < 5:
            continue
        for index, query in enumerate(records):
            remaining = [record for offset, record in enumerate(records) if offset != index]
            if strategy == "single_frontal":
                own_template = _frontal_record(remaining)["embedding"]
            else:
                own_template = _mean_template(remaining[:4], np)
            genuine.append(_cosine(query["embedding"], own_template))
            for other, other_records in ordered_calibration.items():
                if other == person or len(other_records) < 5:
                    continue
                other_remaining = [
                    record
                    for offset, record in enumerate(other_records)
                    if offset != index % len(other_records)
                ]
                if len(other_remaining) < 4:
                    continue
                if strategy == "single_frontal":
                    other_template = _frontal_record(other_remaining)["embedding"]
                else:
                    other_template = _mean_template(other_remaining[:4], np)
                impostor.append(_cosine(query["embedding"], other_template))
    return genuine, impostor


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
        "frr_wilson_95_ci": _wilson_interval(false_rejects, len(genuine)),
    }


def _eer_report(
    genuine: list[float],
    impostor: list[float],
) -> dict[str, Any]:
    warning = (
        "EER is shown with pair counts and a small-sample warning; "
        "fewer than 30 genuine pairs is not an accuracy estimate."
        if len(genuine) < MIN_GENUINE_PAIRS_FOR_EER_HEADLINE
        else None
    )
    return {
        "value": _eer(genuine, impostor),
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


def _make_templates_and_scores(
    model_records: dict[str, dict[str, list[dict[str, Any]]]],
    np: Any,
    group_for_person: dict[str, str] | None = None,
    detection_by_person: dict[str, dict[str, dict[str, int]]] | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    strategies = ("averaged_four", "single_frontal")
    for model_name, people in model_records.items():
        calibration = {
            person: [record for record in records if record["split"] == "calibration"]
            for person, records in people.items()
            if sum(record["split"] == "calibration" for record in records) >= 4
        }
        heldout = {
            person: [record for record in records if record["split"] == "heldout"]
            for person, records in people.items()
            if any(record["split"] == "heldout" for record in records)
        }
        model_result: dict[str, Any] = {}
        for strategy in strategies:
            templates = _templates(calibration, np, strategy)
            calibration_genuine, calibration_impostor = _calibration_scores(
                calibration,
                np,
                strategy,
            )
            test_genuine, test_impostor = _pair_scores(heldout, templates)
            threshold = _choose_threshold(calibration_impostor)
            grid = [
                _rates(test_genuine, test_impostor, step / 20)
                for step in range(21)
            ]
            points = sorted({0.0, 0.5, 0.8, 0.9, 0.95, 0.99, 1.0})
            selected_metrics = _rates(test_genuine, test_impostor, threshold)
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
                else "calibrated"
                if threshold is not None
                else "no calibration impostor pairs"
            )
            model_result[strategy] = {
                "counts": {
                    "calibration_genuine_pairs": len(calibration_genuine),
                    "calibration_impostor_pairs": len(calibration_impostor),
                    "heldout_genuine_pairs": len(test_genuine),
                    "heldout_impostor_pairs": len(test_impostor),
                },
                "photo_allocation": {
                    **_photo_allocation(calibration, heldout, strategy),
                    "calibration_split_photo_count": sum(
                        len(records) for records in calibration.values()
                    ),
                    "heldout_split_photo_count": sum(
                        len(records) for records in heldout.values()
                    ),
                    "allocation_rule": (
                        "Templates use calibration photos only; probes use "
                        "held-out photos only. Source identifiers are not emitted."
                    ),
                },
                "score_summary": {
                    "genuine": _summary(test_genuine),
                    "impostor": _summary(test_impostor),
                },
                "threshold_at_far_1e-3": {
                    "target_far": TARGET_FAR,
                    "status": threshold_status,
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
                "template_count": len(templates),
            }
            if group_for_person is not None and detection_by_person is not None:
                model_result[strategy]["group_metrics"] = _group_metrics(
                    heldout,
                    templates,
                    threshold,
                    group_for_person,
                    detection_by_person[model_name],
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
        if len(people) <= 10:
            model_result["leave_one_person_out"] = _leave_one_person_out(
                {
                    person: (
                        [record for record in records if record["split"] == "calibration"],
                        [record for record in records if record["split"] == "heldout"],
                    )
                    for person, records in people.items()
                },
                np,
                strategies,
            )
        else:
            model_result["leave_one_person_out"] = None
        result[model_name] = model_result
    return result


def _group_metrics(
    heldout: dict[str, list[dict[str, Any]]],
    templates: dict[str, tuple[float, ...]],
    threshold: float | None,
    group_for_person: dict[str, str],
    detection_by_person: dict[str, dict[str, int]],
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for group in sorted(set(group_for_person.values())):
        group_queries = {
            person: records
            for person, records in heldout.items()
            if group_for_person.get(person) == group
        }
        genuine, impostor = _pair_scores(group_queries, templates)
        rates = _rates(genuine, impostor, threshold)
        false_accepts = (
            sum(score >= threshold for score in impostor)
            if threshold is not None
            else None
        )
        member_names = [
            person for person, label in group_for_person.items() if label == group
        ]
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


def _leave_one_person_out(
    split_people: dict[str, tuple[list[dict[str, Any]], list[dict[str, Any]]]],
    np: Any,
    strategies: tuple[str, ...],
) -> dict[str, Any]:
    fold_results: dict[str, Any] = {}
    if len(split_people) < 3:
        return {"fold_count": 0, "reason": "fewer_than_three_people"}
    for strategy in strategies:
        fold_genuine: list[float] = []
        fold_impostor: list[float] = []
        thresholds: list[float] = []
        false_rejects = 0
        false_accepts = 0
        for held_person, (held_calibration, held_queries) in split_people.items():
            other_calibration = {
                person: split[0]
                for person, split in split_people.items()
                if person != held_person and len(split[0]) >= 4
            }
            calibration_genuine, calibration_impostor = _calibration_scores(
                other_calibration,
                np,
                strategy,
            )
            threshold = _choose_threshold(calibration_impostor)
            if threshold is None or len(held_calibration) < 4:
                continue
            templates = _templates({held_person: held_calibration}, np, strategy)
            other_templates = _templates(other_calibration, np, strategy)
            own_template = templates.get(held_person)
            if own_template is None:
                continue
            for query in held_queries:
                genuine = _cosine(query["embedding"], own_template)
                fold_genuine.append(genuine)
                false_rejects += genuine < threshold
                for other_template in other_templates.values():
                    score = _cosine(query["embedding"], other_template)
                    fold_impostor.append(score)
                    false_accepts += score >= threshold
            thresholds.append(threshold)
        fold_results[strategy] = {
            "fold_count": len(thresholds),
            "threshold_summary": _summary(thresholds),
            "heldout_metrics_at_fold_thresholds": {
                "genuine_pair_count": len(fold_genuine),
                "impostor_pair_count": len(fold_impostor),
                "far": false_accepts / len(fold_impostor) if fold_impostor else None,
                "frr": false_rejects / len(fold_genuine) if fold_genuine else None,
                "false_accepts": false_accepts,
                "false_rejects": false_rejects,
                "far_wilson_95_ci": _wilson_interval(
                    false_accepts,
                    len(fold_impostor),
                ),
                "frr_wilson_95_ci": _wilson_interval(
                    false_rejects,
                    len(fold_genuine),
                ),
            },
        }
    return {
        "fold_count": max(
            (value["fold_count"] for value in fold_results.values()),
            default=0,
        ),
        "strategies": fold_results,
    }


def _run(args: argparse.Namespace) -> tuple[Path, dict[str, Any]]:
    data_root, output = validate_locations(args.data, args.out)
    people_dirs, photo_counts, layout_errors = _layout_summary(
        data_root,
        getattr(args, "min_people", 2),
    )
    if layout_errors:
        raise ValueError("invalid_layout")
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
    model_root = Path(model_root_value).expanduser().resolve()
    cv2.setNumThreads(1)
    if hasattr(cv2, "setLogLevel") and hasattr(cv2, "LOG_LEVEL_SILENT"):
        cv2.setLogLevel(cv2.LOG_LEVEL_SILENT)

    people_dirs = sorted(people_dirs, key=lambda entry: entry.name.casefold())
    group_for_person = _read_group_map(
        group_map_path,
        {person.name for person in people_dirs},
    )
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
    image_count = sum(len(paths) for paths in image_paths.values())

    model_load_seconds: dict[str, float] = {}
    model_objects: dict[str, Any] = {}
    start = time.perf_counter()
    model_objects["buffalo_l"] = InsightFaceBuffaloRecognizer(
        model_root,
        providers=(CPU_PROVIDER,),
    )
    model_load_seconds["buffalo_l"] = time.perf_counter() - start
    start = time.perf_counter()
    model_objects["auraface_yunet"] = AuraFaceYuNetRecognizer(
        model_root,
        providers=(CPU_PROVIDER,),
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
    no_face_counts: Counter[str] = Counter()
    detection_attempt_counts: Counter[str] = Counter()
    detection_success_counts: Counter[str] = Counter()
    decoded_images = 0
    detection_by_person: dict[str, dict[str, dict[str, int]]] = {
        name: {} for name in model_objects
    }
    for person in people_dirs:
        person_key = person.name
        files = image_paths[person_key]
        person_decoded_images = 0
        person_no_face: Counter[str] = Counter()
        person_detection_attempts: Counter[str] = Counter()
        person_detections: Counter[str] = Counter()
        image_hashes: dict[Path, str] = {}
        for path in files:
            try:
                image_hashes[path] = hashlib.sha256(path.read_bytes()).hexdigest()
            except Exception as exc:
                if isinstance(exc, NetworkAccessBlocked):
                    raise
                errors[_classify_exception(exc)] += 1
        path_by_hash: dict[str, Path] = {}
        for path, content_hash in image_hashes.items():
            path_by_hash.setdefault(content_hash, path)
        split_for_hash = _split_image_hashes(list(image_hashes.values()))
        if len(path_by_hash) < MIN_PHOTOS_PER_PERSON:
            errors["insufficient_images_for_fixed_split"] += 1
        unique_files = [
            (path_by_hash[content_hash], content_hash, split_for_hash[content_hash])
            for content_hash in sorted(path_by_hash)
        ]
        records_by_model: dict[str, list[dict[str, Any]]] = {
            name: [] for name in model_objects
        }
        for path, content_hash, split in unique_files:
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

    rejection_timing = _generated_stage_timing(
        model_objects,
        cv2,
        np,
        errors,
    )
    _ensure_no_network_attempts()
    person_count = len(people_dirs)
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
            "unique_images_processed": decoded_images,
            "photos_per_person": photo_counts,
            "genuine_pairs": pair_counts["genuine"],
            "impostor_pairs": pair_counts["impostor"],
        },
        "protocol": {
            "latency_batch_size": 1,
            "split": (
                "Per person, deduplicate identical image bytes by SHA-256 and "
                "sort unique hashes; the first max(5, min(n-1, floor(0.8*n))) "
                "are calibration and the rest are held-out test images. A "
                "content hash can belong to only one split."
            ),
            "template_selection": (
                "Averaged templates use four calibration embeddings with the "
                "lowest absolute landmark yaw proxy. Single-frontal templates "
                "use the lowest-yaw calibration embedding. Probes come only "
                "from held-out images; identifiers are never emitted."
            ),
            "threshold_selection": (
                "Calibration split only. The smallest resolvable empirical FAR "
                "is 1/n calibration impostor pairs; no threshold is reported "
                "when target FAR is below that resolution."
            ),
            "detector_comparison": (
                "Different detectors, small sample; confidence intervals are "
                "descriptive and do not establish detector superiority."
            ),
        },
        "models": model_results,
        "real_recognizer_rejection_timing": rejection_timing,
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
    }


def main(argv: list[str] | None = None) -> int:
    parser = _SafeArgumentParser(description=__doc__)
    parser.add_argument("--data", required=True, type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--groups", type=Path)
    parser.add_argument("--min-people", type=int, default=2)
    parser.add_argument("--check-layout", action="store_true")
    arguments = parser.parse_args(argv)
    if arguments.min_people < 2:
        _write_failure(None, "invalid_minimum_people")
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
        with (
            _network_guard(),
            _silence_library_diagnostics(),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
            _suppress_native_streams(),
        ):
            output, payload = _run(arguments)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
            + "\n",
            encoding="utf-8",
        )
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
        if isinstance(exc, ValueError) and str(exc) in {
            "invalid_data_location",
            "output_inside_repository",
            "output_inside_data",
            "output_at_drive_root",
            "invalid_output_location",
            "invalid_group_map_location",
            "output_matches_group_map",
            "invalid_group_map",
            "invalid_layout",
        }:
            category = str(exc)
        _write_failure(output, category, arguments.data.expanduser().resolve())
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
