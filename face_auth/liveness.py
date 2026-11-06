"""Demo-grade frame-variation and prompted head-turn checks."""

from collections.abc import Sequence
import math
from typing import Any


def demo_frame_variation_passes(frames: Sequence[Any], cv2: Any) -> bool:
    if len(frames) < 3:
        return False

    previews = []
    for frame in frames:
        if frame is None or len(frame.shape) != 3 or frame.shape[2] != 3:
            return False
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        previews.append(cv2.resize(gray, (32, 32)))

    motion_pairs = 0
    for first, second in zip(previews, previews[1:]):
        difference = cv2.absdiff(first, second)
        if float(difference.mean()) >= 1.5:
            motion_pairs += 1
    return motion_pairs >= 2


def demo_head_turn_sequence_passes(
    landmarks_by_frame: Sequence[Any],
    expected_sequence: Sequence[str],
) -> bool:
    """Check neutral-to-turn samples using nose displacement from the eye axis."""
    if len(landmarks_by_frame) < len(expected_sequence) + 1:
        return False
    if not expected_sequence or any(
        direction not in {"left", "right"} for direction in expected_sequence
    ):
        return False

    states = []
    for landmarks in landmarks_by_frame:
        try:
            points = tuple(
                (float(point[0]), float(point[1]))
                for point in landmarks[:5]
            )
            left_eye, right_eye, nose, left_mouth, right_mouth = points
            eye_span = abs(float(right_eye[0]) - float(left_eye[0]))
            eye_center = (float(left_eye[0]) + float(right_eye[0])) / 2
            mouth_center = (
                float(left_mouth[0]) + float(right_mouth[0])
            ) / 2
            offset = (float(nose[0]) + mouth_center) / 2 - eye_center
        except (IndexError, TypeError, ValueError):
            return False
        if (
            len(points) != 5
            or any(
                not math.isfinite(coordinate)
                for point in points
                for coordinate in point
            )
            or eye_span <= 0
            or not math.isfinite(eye_span)
        ):
            return False
        ratio = offset / eye_span
        if not math.isfinite(ratio):
            return False
        states.append(
            "left" if ratio <= -0.18 else "right" if ratio >= 0.18 else "neutral"
        )

    turns = [state for state in states if state != "neutral"]
    return "neutral" in states and turns == list(expected_sequence)
