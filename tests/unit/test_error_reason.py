"""Every caller-fixable failure says why in a closed set (`error.details["reason"]`)."""

import hashlib
import re
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest

from crosscodex_ingestion import security
from crosscodex_ingestion.config import IngestionSettings
from crosscodex_ingestion.converter import (
    NoDocumentContentError,
    NoDocumentStructureError,
    RepeatedControlIdsError,
    _document_mapping_error,
    _parse_error,
)
from crosscodex_ingestion.error_reason import ErrorReason, ReasonedValueError
from crosscodex_ingestion.html_profile import load_html_profiles
from crosscodex_ingestion.mapping import load_registry
from crosscodex_ingestion.state import DocumentRecord, MemoryStateBackend
from crosscodex_ingestion.storage import FilesystemStorage
from crosscodex_ingestion.structured import StructuredSourceError
from crosscodex_ingestion.worker import run_conversion

REGISTRY = load_registry("")
PROFILES = load_html_profiles("")
ASVS = REGISTRY.get("owasp-asvs-5.0.0-json")
ASVS_PDF = REGISTRY.get("owasp-asvs-5.0.0-pdf")
SAMPLE_PDF = (Path(__file__).parent.parent / "fixtures" / "documents" / "sample.pdf").read_bytes()
USAGE_DOC = Path(__file__).parent.parent.parent / "docs" / "usage" / "output-format.md"

REASONS = {
    "unsupported_format",
    "unreadable_document",
    "source_url_refused",
    "hash_mismatch",
    "mapping_unknown",
    "mapping_format_mismatch",
    "mapping_no_fit",
    "structured_source_invalid",
    "structured_needs_mapping",
    "repeated_ids",
    "no_structure",
    "no_content",
}


def test_the_reasons_are_exactly_the_documented_contract():
    assert {reason.value for reason in ErrorReason} == REASONS


@pytest.mark.parametrize("reason", sorted(REASONS))
def test_each_reason_is_documented_for_consumers(reason):
    assert re.search(rf"^\| `{reason}` \|", USAGE_DOC.read_text(), re.MULTILINE)


async def _failure(*, content=SAMPLE_PDF, metadata=None, source_uri=None, convert_error=None, settings=None, tmp_path):
    """Run one conversion to its failure; return (client error, audit event error)."""
    state = MemoryStateBackend()
    audit = AsyncMock()
    await state.create(DocumentRecord(document_id="doc-r", tenant_id="tenant-r", status=1, metadata=metadata or {}))
    with patch("crosscodex_ingestion.worker.convert_document", side_effect=convert_error):
        await run_conversion(
            document_id="doc-r",
            tenant_id="tenant-r",
            content=None if source_uri else content,
            source_uri=source_uri,
            metadata=metadata or {},
            settings=settings or IngestionSettings(),
            state=state,
            storage=FilesystemStorage(str(tmp_path / "storage")),
            attestation=None,
            audit=audit,
            mappings=REGISTRY,
            html_profiles=PROFILES,
        )
    record = await state.get("tenant-r", "doc-r")
    assert record is not None
    assert record.status == 4
    assert record.error["code"] == 1  # INVALID_ARGUMENT
    audit_error = audit.publish.call_args.kwargs["event"]["error"]
    return record.error, audit_error


def _mapping_ref(mapping):
    return {"mapping_id": mapping.id, "mapping_sha256": mapping.sha256}


class TestReasonReachesTheErrorRecord:
    async def test_unsupported_format(self, tmp_path):
        error, audit_error = await _failure(content=b"neither a known type nor text we sniff", tmp_path=tmp_path)

        assert error["details"] == {"reason": "unsupported_format"}
        assert audit_error == error

    async def test_unsupported_format_for_a_format_the_operator_does_not_allow(self, tmp_path):
        error, _ = await _failure(settings=IngestionSettings(allowed_formats="html"), tmp_path=tmp_path)

        assert error["details"] == {"reason": "unsupported_format"}

    async def test_source_url_refused(self, tmp_path):
        error, audit_error = await _failure(source_uri="http://localhost/a.pdf", tmp_path=tmp_path)

        assert error["details"] == {"reason": "source_url_refused"}
        assert audit_error == error

    async def test_hash_mismatch(self, tmp_path):
        error, _ = await _failure(metadata={"sha256": hashlib.sha256(b"other").hexdigest()}, tmp_path=tmp_path)

        assert error["details"] == {"reason": "hash_mismatch"}

    async def test_mapping_format_mismatch_of_a_structured_mapping(self, tmp_path):
        error, _ = await _failure(metadata=_mapping_ref(ASVS), tmp_path=tmp_path)

        assert error["details"] == {"reason": "mapping_format_mismatch"}

    async def test_mapping_format_mismatch_of_a_document_mapping(self, tmp_path):
        error, _ = await _failure(
            content=b"<html><body>x</body></html>",
            metadata={**_mapping_ref(ASVS_PDF), "mime_type": "text/html"},
            tmp_path=tmp_path,
        )

        assert error["details"] == {"reason": "mapping_format_mismatch"}

    async def test_structured_needs_mapping(self, tmp_path):
        error, _ = await _failure(content=b'{"a": 1}', metadata={"mime_type": "application/json"}, tmp_path=tmp_path)

        assert error["details"] == {"reason": "structured_needs_mapping"}

    @pytest.mark.parametrize(
        ("convert_error", "reason"),
        [
            (_parse_error(b'{"reason": "broken"}', "pdf"), "unreadable_document"),
            (NoDocumentStructureError("pdf", []), "no_structure"),
            (RepeatedControlIdsError("pdf", "pattern", []), "repeated_ids"),
            (NoDocumentContentError("pdf"), "no_content"),
        ],
        ids=["unreadable_document", "no_structure", "repeated_ids", "no_content"],
    )
    async def test_conversion_failures(self, tmp_path, convert_error, reason):
        error, audit_error = await _failure(convert_error=convert_error, tmp_path=tmp_path)

        assert error["details"] == {"reason": reason}
        assert error["message"] == str(convert_error)
        assert audit_error == error

    async def test_a_document_that_does_not_fit_its_mapping_is_mapping_no_fit(self, tmp_path):
        problem = StructuredSourceError(
            ASVS_PDF.id, ["document.lines matched none of the lines."], ["document"], 1, subject="document"
        )

        error, audit_error = await _failure(metadata=_mapping_ref(ASVS_PDF), convert_error=problem, tmp_path=tmp_path)

        assert error["details"]["reason"] == "mapping_no_fit"
        assert audit_error["details"]["reason"] == "mapping_no_fit"

    async def test_a_structured_source_that_is_malformed_is_structured_source_invalid(self, tmp_path):
        problem = StructuredSourceError(ASVS.id, ["Node at Requirements[0] has no ID."], ["Requirements[0]"], 1)

        with patch("crosscodex_ingestion.worker.convert_structured", side_effect=problem):
            state = MemoryStateBackend()
            audit = AsyncMock()
            await state.create(
                DocumentRecord(document_id="d", tenant_id="tenant-r", status=1, metadata=_mapping_ref(ASVS))
            )
            await run_conversion(
                document_id="d",
                tenant_id="tenant-r",
                content=b'{"Requirements": []}',
                source_uri=None,
                metadata=_mapping_ref(ASVS),
                settings=IngestionSettings(),
                state=state,
                storage=FilesystemStorage(str(tmp_path / "storage")),
                attestation=None,
                audit=audit,
                mappings=REGISTRY,
                html_profiles=PROFILES,
            )

        record = await state.get("tenant-r", "d")
        assert record.error["details"]["reason"] == "structured_source_invalid"
        assert audit.publish.call_args.kwargs["event"]["error"]["details"]["reason"] == "structured_source_invalid"

    async def test_a_failure_that_is_not_the_callers_has_no_reason(self, tmp_path):
        state = MemoryStateBackend()
        await state.create(DocumentRecord(document_id="d", tenant_id="tenant-r", status=1, metadata={}))
        with patch("crosscodex_ingestion.worker.convert_document", side_effect=RuntimeError("boom")):
            await run_conversion(
                document_id="d",
                tenant_id="tenant-r",
                content=SAMPLE_PDF,
                source_uri=None,
                metadata={},
                settings=IngestionSettings(),
                state=state,
                storage=FilesystemStorage(str(tmp_path / "storage")),
                attestation=None,
                audit=AsyncMock(),
                mappings=REGISTRY,
                html_profiles=PROFILES,
            )

        record = await state.get("tenant-r", "d")
        assert record.error["code"] == 6  # INTERNAL
        assert "details" not in record.error


class TestSecuritySites:
    """The checks that run before conversion each name their reason."""

    @pytest.mark.parametrize(
        "url", ["ftp://example.org/a.pdf", "https://", "http://localhost/a", "http://127.0.0.1/a", "http://[::1"]
    )
    def test_a_refused_url(self, url):
        with pytest.raises(ReasonedValueError) as excinfo:
            security.validate_url_without_dns(url)

        assert excinfo.value.reason is ErrorReason.SOURCE_URL_REFUSED

    def test_a_host_that_does_not_resolve(self):
        with (
            patch("socket.getaddrinfo", side_effect=OSError("no")),
            patch.object(security.socket, "gaierror", OSError),
            pytest.raises(ReasonedValueError) as excinfo,
        ):
            security.validate_url("https://nowhere.example/a.pdf")

        assert excinfo.value.reason is ErrorReason.SOURCE_URL_REFUSED

    def test_a_peer_at_a_blocked_address(self):
        sock = Mock()
        sock.getpeername.return_value = ("127.0.0.1", 80)

        with pytest.raises(ReasonedValueError) as excinfo:
            security._check_peer_is_public(sock)

        assert excinfo.value.reason is ErrorReason.SOURCE_URL_REFUSED

    @pytest.mark.parametrize(
        ("status", "headers", "body"),
        [
            (404, {}, b""),
            (302, {}, b""),
            (200, {"Content-Length": str(10**9)}, b"x"),
            (200, {}, b""),
        ],
        ids=["http_status", "redirect_without_location", "content_length_over_limit", "empty_body"],
    )
    def test_a_fetch_the_policy_refuses(self, status, headers, body):
        response = Mock(status_code=status, headers=headers)
        response.iter_content.return_value = iter([body] if body else [])
        with (
            patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 80))]),
            patch("requests.Session.get", return_value=response),
            pytest.raises(ReasonedValueError) as excinfo,
            security.fetch_url("http://example.org/a.pdf", max_bytes=1024),
        ):
            pass

        assert excinfo.value.reason is ErrorReason.SOURCE_URL_REFUSED

    def test_a_download_over_the_limit(self):
        response = Mock(status_code=200, headers={})
        response.iter_content.return_value = iter([b"%PDF-1.4 " + b"x" * 100, b"y" * 4096])
        with (
            patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 80))]),
            patch("requests.Session.get", return_value=response),
            pytest.raises(ReasonedValueError) as excinfo,
            security.fetch_url("http://example.org/a.pdf", max_bytes=1024),
        ):
            pass

        assert excinfo.value.reason is ErrorReason.SOURCE_URL_REFUSED

    def test_too_many_redirects(self):
        response = Mock(status_code=302, headers={"Location": "http://example.org/b"})
        with (
            patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 80))]),
            patch("requests.Session.get", return_value=response),
            pytest.raises(ReasonedValueError) as excinfo,
            security.fetch_url("http://example.org/a", max_redirects=1),
        ):
            pass

        assert excinfo.value.reason is ErrorReason.SOURCE_URL_REFUSED

    def test_undeterminable_type(self):
        with pytest.raises(ReasonedValueError) as excinfo:
            security.sniff_format(b"\x00\x01\x02")

        assert excinfo.value.reason is ErrorReason.UNSUPPORTED_FORMAT

    def test_format_outside_the_allowlist(self):
        with pytest.raises(ReasonedValueError) as excinfo:
            security.validate_format(SAMPLE_PDF, "pdf", {"html"})

        assert excinfo.value.reason is ErrorReason.UNSUPPORTED_FORMAT

    def test_declared_format_that_disagrees_with_the_bytes(self):
        with pytest.raises(ReasonedValueError) as excinfo:
            security.validate_format(SAMPLE_PDF, "html", {"pdf", "html"})

        assert excinfo.value.reason is ErrorReason.UNSUPPORTED_FORMAT

    def test_hash_mismatch(self):
        with pytest.raises(ReasonedValueError) as excinfo:
            security.validate_content_hash(b"a", hashlib.sha256(b"b").hexdigest())

        assert excinfo.value.reason is ErrorReason.HASH_MISMATCH

    def test_structured_input_of_another_format_than_the_mapping_reads(self):
        with pytest.raises(ReasonedValueError) as excinfo:
            security.confirm_structured_format(SAMPLE_PDF, "m", "json")

        assert excinfo.value.reason is ErrorReason.MAPPING_FORMAT_MISMATCH


class TestConverterSites:
    def test_a_document_mapping_that_does_not_fit_is_mapping_no_fit(self):
        error_file = (
            b'{"kind": "problems", "mapping": "%s", "count": 1, "problems": '
            b'[{"code": "group_without_children", "location": {"page": 1, "heading": 1}}]}' % ASVS_PDF.id.encode()
        )

        error = _document_mapping_error(error_file, ASVS_PDF, [], Mock())

        assert error.reason is ErrorReason.MAPPING_NO_FIT
