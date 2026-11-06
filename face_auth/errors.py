"""Domain errors for the optional face authentication package."""


class FaceAuthError(Exception):
    """Base error for a face-authentication operation."""


class FaceDependenciesMissing(FaceAuthError):
    """An optional face inference dependency is unavailable."""


class ModelAssetsMissing(FaceAuthError):
    """A pinned model artifact is missing or has an invalid digest."""


class ModelMismatchError(FaceAuthError):
    """A stored template does not belong to the configured model."""


class FaceTemplateIntegrityError(FaceAuthError):
    """A stored template cannot be authenticated or decoded."""


class MissingThresholdError(FaceAuthError):
    """No calibrated threshold exists for a model and execution provider."""
