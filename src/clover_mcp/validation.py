"""Validate resource identifiers before constructing a path, filter or preview."""

import re


def validate_id(value: str, name: str) -> None:
    """A Clover identifier is a single opaque segment, never a sub-resource."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must not be empty")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        raise ValueError(f"{name} must be a single Clover ID (letters, digits, '_' or '-')")


def validate_page(limit: int, offset: int = 0) -> None:
    if not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100")
    if offset < 0:
        raise ValueError("offset must be non-negative")
