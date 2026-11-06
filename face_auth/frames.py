"""Bounded parsing for in-memory face-login frame payloads."""

import base64
import binascii
import struct
from typing import Any


MAX_FRAMES_PER_REQUEST = 5
MAX_FRAME_BYTES = 512 * 1024
MAX_FRAME_WIDTH = 1280
MAX_FRAME_HEIGHT = 1280
MAX_FACE_PIXELS = MAX_FRAME_WIDTH * MAX_FRAME_HEIGHT
MAX_FACE_REQUEST_BYTES = 4 * 1024 * 1024
MIN_LIVENESS_FRAMES = 3
ALLOWED_IMAGE_TYPES = frozenset({"image/jpeg", "image/png"})
_BASE64_LIMIT = 4 * ((MAX_FRAME_BYTES + 2) // 3)
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_JPEG_START = b"\xff\xd8"
_JPEG_SOF_MARKERS = frozenset(
    {
        0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
        0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
    }
)


class InvalidFaceRequest(ValueError):
    """A frame payload failed a request-size or image-header constraint."""


def _image_dimensions(data: bytes, content_type: str) -> tuple[int, int]:
    if content_type == "image/png":
        if (
            len(data) < 24
            or data[:8] != _PNG_SIGNATURE
            or data[12:16] != b"IHDR"
        ):
            raise InvalidFaceRequest("Invalid face request.")
        width, height = struct.unpack(">II", data[16:24])
        return width, height

    if content_type != "image/jpeg" or not data.startswith(_JPEG_START):
        raise InvalidFaceRequest("Invalid face request.")

    cursor = 2
    dimensions = None
    while cursor < len(data):
        if data[cursor] != 0xFF:
            raise InvalidFaceRequest("Invalid face request.")
        while cursor < len(data) and data[cursor] == 0xFF:
            cursor += 1
        if cursor >= len(data):
            raise InvalidFaceRequest("Invalid face request.")
        marker = data[cursor]
        cursor += 1
        if marker in {0xD9, 0xDA}:
            break
        if marker == 0x01 or 0xD0 <= marker <= 0xD8:
            continue
        if cursor + 2 > len(data):
            raise InvalidFaceRequest("Invalid face request.")
        segment_length = int.from_bytes(data[cursor : cursor + 2], "big")
        if segment_length < 2 or cursor + segment_length > len(data):
            raise InvalidFaceRequest("Invalid face request.")
        if marker in _JPEG_SOF_MARKERS:
            if segment_length < 7 or dimensions is not None:
                raise InvalidFaceRequest("Invalid face request.")
            height, width = struct.unpack(">HH", data[cursor + 3 : cursor + 7])
            if (
                not 1 <= width <= MAX_FRAME_WIDTH
                or not 1 <= height <= MAX_FRAME_HEIGHT
            ):
                raise InvalidFaceRequest("Invalid face request.")
            dimensions = (width, height)
        cursor += segment_length

    if dimensions is None:
        raise InvalidFaceRequest("Invalid face request.")
    return dimensions


def validate_face_image_header(data: bytes, content_type: str) -> tuple[int, int]:
    width, height = _image_dimensions(data, content_type)
    if (
        not 1 <= width <= MAX_FRAME_WIDTH
        or not 1 <= height <= MAX_FRAME_HEIGHT
        or width * height > MAX_FACE_PIXELS
    ):
        raise InvalidFaceRequest("Invalid face request.")
    return width, height


def parse_face_frames(value: Any) -> tuple[bytes, ...]:
    if not isinstance(value, list) or not MIN_LIVENESS_FRAMES <= len(value) <= MAX_FRAMES_PER_REQUEST:
        raise InvalidFaceRequest("Invalid face request.")

    frames: list[bytes] = []
    for frame in value:
        if not isinstance(frame, dict) or set(frame) != {"content_type", "data"}:
            raise InvalidFaceRequest("Invalid face request.")
        content_type = frame["content_type"]
        encoded = frame["data"]
        if (
            not isinstance(content_type, str)
            or content_type not in ALLOWED_IMAGE_TYPES
            or not isinstance(encoded, str)
            or not encoded
            or len(encoded) > _BASE64_LIMIT
            or len(encoded) % 4 != 0
        ):
            raise InvalidFaceRequest("Invalid face request.")
        try:
            data = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            raise InvalidFaceRequest("Invalid face request.") from None
        if not data or len(data) > MAX_FRAME_BYTES:
            raise InvalidFaceRequest("Invalid face request.")

        validate_face_image_header(data, content_type)
        frames.append(data)
    return tuple(frames)
