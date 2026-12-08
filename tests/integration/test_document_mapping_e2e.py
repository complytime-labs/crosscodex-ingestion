"""Integration tests: documents through document mappings over the real gRPC server (spec U4, #42).

The PDF excerpts (Docling models needed) are compared with their publisher oracles under the acceptance rules
(tests/fixtures/layout/mapping_checks.py), so the live conversion must give the excerpt's share of the pinned
full-document results. The HTML cases need no models: one is compared with the reader run in process on the same
document (the unit specs pin that reader's result), one checks the profile and the mapping are both recorded.
The server loads the test mappings in tests/fixtures/mappings beside the packaged ones (MAPPINGS_PATH).
"""

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import grpc
import pytest

from crosscodex_ingestion.config import IngestionSettings
from crosscodex_ingestion.converter import build_document_converter
from crosscodex_ingestion.document_mapping import apply_mapping
from crosscodex_ingestion.dropped import Cause
from crosscodex_ingestion.extractor import extract_elements
from crosscodex_ingestion.html_backend import html_backend_for
from crosscodex_ingestion.html_profile import load_html_profiles
from crosscodex_ingestion.mapping import load_registry
from crosscodex_ingestion.output_schema import validate_output
from crosscodex_ingestion.proto.crosscodex.v1 import common_pb2, ingestion_pb2, ingestion_pb2_grpc
from crosscodex_ingestion.structured import StructuredLimits, emit_elements
from tests.fixtures.layout.mapping_checks import asvs_failures, nist53b_failures, output_nodes
from tests.fixtures.lfs import read_lfs_fixture

FIXTURES = Path(__file__).parent.parent / "fixtures"
DOCUMENTS = FIXTURES / "documents"
LAYOUTS = FIXTURES / "layout"
TEST_MAPPINGS = FIXTURES / "mappings"
REGISTRY = load_registry(str(TEST_MAPPINGS))
PROFILES = load_html_profiles("")
TENANT = "tenant-document-mapping"
ARTIFACTS = os.environ.get("DOCLING_ARTIFACTS_PATH", "")

pytestmark = pytest.mark.integration
needs_models = pytest.mark.skipif(
    not ARTIFACTS or not Path(ARTIFACTS).is_dir(), reason="DOCLING_ARTIFACTS_PATH models directory not available"
)


@pytest.fixture(autouse=True)
def _test_mappings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Autouse, so it runs before the server fixture reads its settings from the environment."""
    monkeypatch.setenv("MAPPINGS_PATH", str(TEST_MAPPINGS))


async def _convert(
    channel: grpc.aio.Channel, content: bytes, mapping: str, mime_type: str = ""
) -> ingestion_pb2.Document:
    """Submit *content* through *mapping* and poll until the conversion is COMPLETED or FAILED (4 minutes)."""
    stub = ingestion_pb2_grpc.IngestionServiceStub(channel)
    tenant = common_pb2.TenantContext(tenant_id=TENANT)
    response = await stub.ConvertDocument(
        ingestion_pb2.ConvertDocumentRequest(
            tenant_context=tenant,
            content=content,
            metadata=common_pb2.ContentMetadata(mime_type=mime_type),
            mapping=mapping,
        )
    )
    request = ingestion_pb2.GetDocumentRequest(tenant_context=tenant, document_id=response.document_id)
    for _ in range(480):
        document = (await stub.GetDocument(request)).document
        if document.conversion_status in (common_pb2.JOB_STATUS_COMPLETED, common_pb2.JOB_STATUS_FAILED):
            return document
        await asyncio.sleep(0.5)
    raise TimeoutError(f"document {response.document_id} did not finish")


def _stored(document: ingestion_pb2.Document) -> tuple[dict[str, Any], dict[str, Any]]:
    """The stored output (schema-checked) and its attestation link's byproducts."""
    assert document.conversion_status == common_pb2.JOB_STATUS_COMPLETED, document.error.message
    path = Path(document.structured_json_uri.removeprefix("file://"))
    output: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    validate_output(output)
    byproducts: dict[str, Any] = json.loads((path.parent / "attestation.link").read_text())["signed"]["byproducts"]
    return output, byproducts


def _assert_mapping_recorded(output: dict[str, Any], byproducts: dict[str, Any], mapping_id: str) -> None:
    mapping = REGISTRY.get(mapping_id)
    assert mapping is not None
    metadata = output["metadata"]
    assert (metadata["structure_method"], metadata["source"]["kind"]) == ("mapping", "document")
    assert metadata["source"]["mapping"] == {
        "id": mapping.id,
        "sha256": mapping.sha256,
        "mapping_version": mapping.document["mapping_version"],
    }
    assert (byproducts["mapping_id"], byproducts["mapping_sha256"]) == (mapping.id, mapping.sha256)


def _oracle(case: str) -> dict[str, Any]:
    oracle: dict[str, Any] = json.loads((LAYOUTS / case / "oracle.json").read_text(encoding="utf-8"))
    return oracle


@needs_models
async def test_asvs_excerpt_pdf_through_its_mapping_equals_the_oracle(grpc_server_and_channel):
    _, channel = grpc_server_and_channel
    mapping_id = "owasp-asvs-5.0.0-pdf"
    content = read_lfs_fixture(DOCUMENTS / "owasp-asvs-5.0.0-mapping-excerpt.pdf")

    output, byproducts = _stored(await _convert(channel, content, mapping_id))

    _assert_mapping_recorded(output, byproducts, mapping_id)
    mapping = REGISTRY.get(mapping_id)
    assert mapping is not None
    oracle = _oracle("owasp-asvs-5.0.0-mapping-excerpt")
    assert asvs_failures(output_nodes(output["elements"]), oracle, mapping) == []
    assert "mapping_rows_dropped" not in output["metadata"]["structure"]["warnings"]


@needs_models
async def test_nist53b_excerpt_pdf_through_its_mapping_equals_the_oracle(grpc_server_and_channel):
    _, channel = grpc_server_and_channel
    mapping_id = "nist-sp800-53b-pdf"
    content = read_lfs_fixture(DOCUMENTS / "nist-sp800-53b-mapping-excerpt.pdf")

    output, byproducts = _stored(await _convert(channel, content, mapping_id))

    _assert_mapping_recorded(output, byproducts, mapping_id)
    mapping = REGISTRY.get(mapping_id)
    assert mapping is not None
    oracle = _oracle("nist-sp800-53b-mapping-excerpt")
    # The excerpt holds two families (PL and PM); document.tables[1] reads the page-51 5-column part.
    assert nist53b_failures(output_nodes(output["elements"]), oracle, mapping, families=2) == []
    dropped = output["metadata"]["dropped"]
    assert all(entry["cause"] in {cause.value for cause in Cause} for entry in dropped)
    assert [entry for entry in dropped if entry["type"] == "table"] == []
    # The only `row` entry is the leaked header row of page 1: a routine drop, so no warning is set.
    assert [(entry["page"], entry["cause"]) for entry in dropped if entry["type"] == "row"] == [(1, "rejoin_header")]
    assert "mapping_rows_dropped" not in output["metadata"]["structure"]["warnings"]


async def test_html_through_line_and_drop_rules_equals_the_reader_in_process(grpc_server_and_channel):
    _, channel = grpc_server_and_channel
    mapping_id = "eurlex-nis2-article-2-html"
    path = DOCUMENTS / "eurlex-nis2-32022L2555.html"
    mapping = REGISTRY.get(mapping_id)
    assert mapping is not None
    converter = build_document_converter("html", "", html_backend_for(PROFILES.profiles), "docling_parse")
    layout = extract_elements(converter.convert(path).document, None, "html")
    expected = apply_mapping(
        layout.elements, mapping.document, mapping.patterns, StructuredLimits.from_settings(IngestionSettings())
    )

    output, byproducts = _stored(await _convert(channel, path.read_bytes(), mapping_id, "text/html"))

    _assert_mapping_recorded(output, byproducts, mapping_id)
    assert output["elements"] == emit_elements(expected.roots)
    assert output["metadata"]["dropped"] == [*layout.metadata["dropped"], *expected.dropped]
    assert all(entry["cause"] in {cause.value for cause in Cause} for entry in output["metadata"]["dropped"])
    assert expected.dropped, "the NIS2 mapping's drop rules must remove sections for this spec to bind them"


async def test_html_mapping_with_profile_records_both(grpc_server_and_channel):
    _, channel = grpc_server_and_channel
    mapping_id = "eurlex-gdpr-definitions-html"
    profile = next(profile for profile in PROFILES.profiles if profile.id == "eur-lex-oj")

    output, byproducts = _stored(
        await _convert(channel, (DOCUMENTS / "eurlex-gdpr-32016R0679.html").read_bytes(), mapping_id, "text/html")
    )

    _assert_mapping_recorded(output, byproducts, mapping_id)
    assert output["metadata"]["html_profile"] == {"id": profile.id, "sha256": profile.sha256}
    assert output["metadata"]["source"]["node_count"] > 0


async def test_document_in_another_format_than_the_mapping_is_refused(grpc_server_and_channel, sample_html):
    _, channel = grpc_server_and_channel

    document = await _convert(channel, sample_html, "owasp-asvs-5.0.0-pdf")

    assert document.conversion_status == common_pb2.JOB_STATUS_FAILED
    assert document.error.code == common_pb2.ERROR_CODE_INVALID_ARGUMENT
    assert document.error.message == (
        "The input is html, but mapping owasp-asvs-5.0.0-pdf reads pdf documents. Convert it without a mapping, "
        "or with a mapping for html: eurlex-gdpr-definitions-html, eurlex-nis2-article-2-html."
    )
    assert not document.structured_json_uri


async def test_mapping_that_matches_nothing_fails_with_the_problems_and_stores_nothing(
    grpc_server_and_channel, sample_html
):
    _, channel = grpc_server_and_channel

    document = await _convert(channel, sample_html, "eurlex-gdpr-definitions-html")

    assert document.conversion_status == common_pb2.JOB_STATUS_FAILED
    assert document.error.code == common_pb2.ERROR_CODE_INVALID_ARGUMENT
    problem = (
        "document.lines matched none of the 3 text lines in this html document. Check the source against the "
        "mapping's release, or use another mapping for html: eurlex-nis2-article-2-html."
    )
    assert document.error.message == f"Problem in document (mapping eurlex-gdpr-definitions-html): {problem}"
    assert dict(document.error.details) == {
        "reason": "mapping_no_fit",
        "mapping": "eurlex-gdpr-definitions-html",
        "count": "1",
        "problem.1": problem,
        "location.1": "document",
    }
    assert not document.structured_json_uri
