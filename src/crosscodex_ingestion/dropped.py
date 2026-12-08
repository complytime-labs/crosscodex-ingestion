"""
The one place a `dropped` entry is built.

Every drop site goes through `dropped_entry`, so every entry states its cause. The causes and
their definitions are in the output schema (`$defs/dropped`) and `docs/usage/output-format.md`.

This module imports only the standard library: the sandboxed conversion worker imports it
through the extractor and the document-mapping reader.
"""

from enum import StrEnum
from typing import Any


class Cause(StrEnum):
    """Why content was dropped. The values are the schema's `cause` enum."""

    REJOIN_HEADER = "rejoin_header"
    PAGE_FURNITURE = "page_furniture"
    DECLARED_DROP = "declared_drop"
    EMPTY = "empty"
    TOO_SHORT = "too_short"
    UNREADABLE = "unreadable"
    EXPORT_FAILED = "export_failed"
    EMPTIED = "emptied"
    OUTSIDE_STRUCTURE = "outside_structure"


def dropped_entry(
    type: str,  # noqa: A002
    page: int | None,
    cause: Cause,
    reason: str,
    *,
    body_row_count: int | None = None,
) -> dict[str, Any]:
    """A `metadata.dropped` entry; `body_row_count` only for a whole table dropped as unreadable."""
    entry: dict[str, Any] = {"type": type, "page": page, "reason": reason, "cause": cause.value}
    if body_row_count is not None:
        entry["body_row_count"] = body_row_count
    return entry
