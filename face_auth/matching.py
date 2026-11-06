"""Float32-only 1:1 embedding comparisons and calibrated thresholds."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math

import numpy as np

from .errors import MissingThresholdError, ModelMismatchError
from .types import Embedding, ModelMetadata, StoredTemplate


EMBEDDING_DIMENSION = 512
ThresholdKey = tuple[str, str]


def _float32_vector(values: Sequence[float]) -> np.ndarray:
    vector = np.asarray(values, dtype=np.float32)
    if vector.shape != (EMBEDDING_DIMENSION,):
        raise ValueError(
            f"Embeddings must have exactly {EMBEDDING_DIMENSION} values."
        )
    if not np.isfinite(vector).all():
        raise ValueError("Embeddings must contain only finite values.")
    return vector


def normalize_embedding(values: Sequence[float]) -> Embedding:
    vector = _float32_vector(values)
    norm = np.float32(np.linalg.norm(vector))
    if not np.isfinite(norm) or norm <= np.float32(0):
        raise ValueError("An embedding must have a positive finite norm.")
    vector /= norm
    return tuple(float(value) for value in vector)


def cosine_similarity(left: Sequence[float], right: Sequence[float]) -> float:
    first = _float32_vector(left)
    second = _float32_vector(right)
    with np.errstate(over="ignore", invalid="ignore"):
        first_norm = np.float32(np.linalg.norm(first))
        second_norm = np.float32(np.linalg.norm(second))
    if not np.isfinite(first_norm) or not np.isfinite(second_norm):
        raise ValueError("Cosine similarity requires finite vector norms.")
    if first_norm <= np.float32(0) or second_norm <= np.float32(0):
        raise ValueError("Cosine similarity is undefined for a zero vector.")
    first /= first_norm
    second /= second_norm
    score = np.float32(np.dot(first, second))
    return float(np.clip(score, np.float32(-1), np.float32(1)))


class ThresholdRegistry:
    """Thresholds calibrated independently for each model and provider."""

    def __init__(self, thresholds: Mapping[ThresholdKey, float]):
        validated: dict[ThresholdKey, float] = {}
        for key, threshold in thresholds.items():
            if (
                not isinstance(key, tuple)
                or len(key) != 2
                or not key[0]
                or not key[1]
                or isinstance(threshold, bool)
            ):
                raise ValueError("Threshold keys must be (model_id, provider) pairs.")
            value = float(threshold)
            if not math.isfinite(value) or not 0 <= value <= 1:
                raise ValueError("Cosine thresholds must be finite values from 0 to 1.")
            validated[key] = value
        self._thresholds = validated

    def get(self, model_id: str, provider: str) -> float:
        try:
            return self._thresholds[(model_id, provider)]
        except KeyError as exc:
            raise MissingThresholdError(
                f"No calibrated threshold for model {model_id!r} on {provider!r}."
            ) from exc


@dataclass(frozen=True)
class MatchResult:
    score: float
    threshold: float
    matched: bool


def match_template(
    probe: Sequence[float],
    template: StoredTemplate,
    active_model: ModelMetadata,
    thresholds: ThresholdRegistry,
) -> MatchResult:
    enrolled_model = template.model
    if (
        enrolled_model.model_id != active_model.model_id
        or enrolled_model.version != active_model.version
        or enrolled_model.sha256 != active_model.sha256
    ):
        raise ModelMismatchError(
            "The enrolled template was created with a different recognition model."
        )

    threshold = thresholds.get(active_model.model_id, active_model.provider)
    score = cosine_similarity(probe, template.embedding)
    return MatchResult(score, threshold, score >= threshold)
