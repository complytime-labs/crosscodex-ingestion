"""
The machine-readable reason of a caller-fixable failure.

Every conversion that fails with ERROR_CODE_INVALID_ARGUMENT carries one `ErrorReason` as
`error.details["reason"]`, so a consumer can tell the causes apart without parsing the free-text
message. The values are a stable contract (docs/usage/output-format.md, "Error reasons"): add one
rather than rename or reuse one.

A failure with no `ErrorReason` stays INVALID_ARGUMENT with no `reason` detail; the set is closed, so
there is no default value to fall back on.

This module imports only the standard library: the security checks, the structured-source reader and
the converter all raise through it.
"""

from enum import StrEnum


class ErrorReason(StrEnum):
    """Why a request failed as INVALID_ARGUMENT. The values are the contract; do not rename them."""

    UNSUPPORTED_FORMAT = "unsupported_format"
    UNREADABLE_DOCUMENT = "unreadable_document"
    SOURCE_URL_REFUSED = "source_url_refused"
    HASH_MISMATCH = "hash_mismatch"
    MAPPING_UNKNOWN = "mapping_unknown"
    MAPPING_FORMAT_MISMATCH = "mapping_format_mismatch"
    MAPPING_NO_FIT = "mapping_no_fit"
    STRUCTURED_SOURCE_INVALID = "structured_source_invalid"
    STRUCTURED_NEEDS_MAPPING = "structured_needs_mapping"
    REPEATED_IDS = "repeated_ids"
    NO_STRUCTURE = "no_structure"
    NO_CONTENT = "no_content"


# The gRPC trailing-metadata key that carries the reason of a request refused before a job exists
# (service.ConvertDocument aborts); a job that fails later carries it in Error.details["reason"].
REASON_METADATA_KEY = "x-error-reason"


class ReasonedValueError(ValueError):
    """A ValueError the caller can fix, with the `ErrorReason` that tells the cause apart.

    A ValueError because the message is safe and actionable for the client; the worker records
    *reason* as `details["reason"]`.
    """

    def __init__(self, reason: ErrorReason, message: str) -> None:
        super().__init__(message)
        self.reason = reason
