"""Small data types shared by face authentication components."""

from dataclasses import dataclass
import re
from typing import TypeAlias


Embedding: TypeAlias = tuple[float, ...]
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")


@dataclass(frozen=True)
class ModelMetadata:
    model_id: str
    version: str
    sha256: str
    provider: str

    def __post_init__(self):
        if not self.model_id or not self.version or not self.provider:
            raise ValueError("Model id, version, and provider are required.")
        if _SHA256_RE.fullmatch(self.sha256) is None:
            raise ValueError("Model SHA-256 must be 64 lowercase hexadecimal characters.")


@dataclass(frozen=True)
class StoredTemplate:
    user_id: int
    embedding: Embedding
    model: ModelMetadata
