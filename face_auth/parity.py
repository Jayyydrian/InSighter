"""CPU/CUDA embedding and match-decision parity measurements."""

from collections.abc import Sequence
from dataclasses import dataclass
import math

import numpy as np

from .matching import EMBEDDING_DIMENSION, cosine_similarity
from .types import Embedding


@dataclass(frozen=True)
class ComparisonPair:
    left_index: int
    right_index: int


@dataclass(frozen=True)
class DecisionFlip:
    pair: ComparisonPair
    reference_score: float
    candidate_score: float
    reference_match: bool
    candidate_match: bool


@dataclass(frozen=True)
class ParityReport:
    count: int
    min_cosine_similarity: float
    mean_cosine_similarity: float
    max_absolute_difference: float
    decision_flips: tuple[DecisionFlip, ...]


def compare_provider_embeddings(
    reference_embeddings: Sequence[Embedding],
    candidate_embeddings: Sequence[Embedding],
    comparisons: Sequence[ComparisonPair],
    reference_threshold: float,
    candidate_threshold: float,
) -> ParityReport:
    if len(reference_embeddings) == 0 or len(reference_embeddings) != len(candidate_embeddings):
        raise ValueError("Provider results must contain the same non-zero number of embeddings.")
    if (
        isinstance(reference_threshold, bool)
        or isinstance(candidate_threshold, bool)
        or not math.isfinite(reference_threshold)
        or not math.isfinite(candidate_threshold)
        or not 0 <= reference_threshold <= 1
        or not 0 <= candidate_threshold <= 1
    ):
        raise ValueError("Parity thresholds must be between 0 and 1.")

    reference = np.asarray(reference_embeddings, dtype=np.float32)
    candidate = np.asarray(candidate_embeddings, dtype=np.float32)
    expected_shape = (len(reference_embeddings), EMBEDDING_DIMENSION)
    if reference.shape != expected_shape or candidate.shape != expected_shape:
        raise ValueError(
            f"Provider results must both have shape {expected_shape!r}."
        )
    if not np.isfinite(reference).all() or not np.isfinite(candidate).all():
        raise ValueError("Provider results must contain only finite values.")

    similarities = [
        cosine_similarity(reference[index], candidate[index])
        for index in range(len(reference_embeddings))
    ]
    max_difference = float(np.max(np.abs(reference - candidate)))
    flips: list[DecisionFlip] = []
    for pair in comparisons:
        if not (
            0 <= pair.left_index < len(reference_embeddings)
            and 0 <= pair.right_index < len(reference_embeddings)
        ):
            raise IndexError("Comparison pair index is outside the embedding batch.")
        reference_score = cosine_similarity(
            reference[pair.left_index], reference[pair.right_index]
        )
        candidate_score = cosine_similarity(
            candidate[pair.left_index], candidate[pair.right_index]
        )
        reference_match = reference_score >= reference_threshold
        candidate_match = candidate_score >= candidate_threshold
        if reference_match != candidate_match:
            flips.append(
                DecisionFlip(
                    pair,
                    reference_score,
                    candidate_score,
                    reference_match,
                    candidate_match,
                )
            )

    return ParityReport(
        count=len(similarities),
        min_cosine_similarity=min(similarities),
        mean_cosine_similarity=float(np.mean(similarities, dtype=np.float32)),
        max_absolute_difference=max_difference,
        decision_flips=tuple(flips),
    )
