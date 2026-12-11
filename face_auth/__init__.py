"""Optional, local-only face authentication primitives."""

from .errors import (
    FaceAuthError,
    FaceDependenciesMissing,
    ModelAssetsMissing,
    ModelMismatchError,
)
from .matching import (
    EMBEDDING_DIMENSION,
    MatchResult,
    ThresholdRegistry,
    cosine_similarity,
    match_template,
    normalize_embedding,
)
from .types import ModelMetadata, StoredTemplate

__all__ = [
    "EMBEDDING_DIMENSION",
    "FaceAuthError",
    "FaceDependenciesMissing",
    "MatchResult",
    "ModelAssetsMissing",
    "ModelMetadata",
    "ModelMismatchError",
    "StoredTemplate",
    "ThresholdRegistry",
    "cosine_similarity",
    "match_template",
    "normalize_embedding",
]
