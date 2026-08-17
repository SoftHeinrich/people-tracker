"""Source adapters: one module per bibliographic API, all speaking `SourceAdapter`."""

from .base import AuthorCandidate, AuthorProfile, Hints, RawWork, SourceAdapter
from .registry import ADAPTERS, adapter_for, all_adapters

__all__ = [
    "ADAPTERS",
    "AuthorCandidate",
    "AuthorProfile",
    "Hints",
    "RawWork",
    "SourceAdapter",
    "adapter_for",
    "all_adapters",
]
