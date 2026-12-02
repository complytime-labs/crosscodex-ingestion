"""Acceptance: the shipped document mappings on the full source documents (spec U4 "Acceptance", #42).

Run it with `task test:acceptance`; the `acceptance` marker keeps it out of every other run (pyproject addopts). It
needs the Docling models (DOCLING_ARTIFACTS_PATH), network access and about 15 minutes.

- OWASP ASVS 5.0.0: the PDF and the JSON release are downloaded into .test-output/acceptance/ and checked against
  the SHA-256 recorded in crosscodex docs/dev/test-sources.md (a file already there with the right hash is reused).
  The PDF goes through `owasp-asvs-5.0.0-pdf`, the JSON through `owasp-asvs-5.0.0-json`.
- NIST SP 800-53B: the committed full PDF goes through `nist-sp800-53b-pdf`; the oracle is read from the committed
  sp800-53b-control-baselines.xlsx. Both are in Git LFS.

Each document is converted over the real gRPC server with a 30-minute limit and checked against every criterion
of the spec, with the pinned lists of tests/fixtures/layout/mapping_expectations.py. The run writes
.test-output/acceptance/result.json: one `{document, ingestion_commit, passed, failures}` record per document.
INGESTION_COMMIT, the commit under test, is set by the task; specs never run git.
"""

import asyncio
import contextlib
import hashlib
import json
import os
import time
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import grpc
import pytest

from crosscodex_ingestion.mapping import Mapping, load_registry
from crosscodex_ingestion.proto.crosscodex.v1 import common_pb2, ingestion_pb2, ingestion_pb2_grpc
from tests.fixtures.layout.capture.make_oracle import asvs_nodes, sp800_53b
from tests.fixtures.layout.mapping_checks import asvs_failures, mapping_row_entries, nist53b_failures, output_nodes
from tests.fixtures.layout.mapping_expectations import NIST53B_LEAKED_HEADER_ROWS
from tests.fixtures.lfs import read_lfs_fixture

ROOT = Path(__file__).parent.parent.parent
OUTPUT_DIR = ROOT / ".test-output" / "acceptance"
FIXTURES = ROOT / "tests" / "fixtures"
REGISTRY = load_registry("")
TENANT = "tenant-acceptance"
TIMEOUT_SECONDS = 30 * 60

# Rows `asvs/asvs-5.0.0.pdf` and `asvs/release-5.0.0/..._en.json` of crosscodex docs/dev/test-sources.md.
ASVS_RELEASE = "https://github.com/OWASP/ASVS/releases/download/v5.0.0_release"
ASVS_PDF = (
    f"{ASVS_RELEASE}/OWASP_Application_Security_Verification_Standard_5.0.0_en.pdf",
    "f3e9a2f1098bc4af594578acb404121af69e3964aa4d90abd4b00607218d30c6",
)
ASVS_JSON = (
    f"{ASVS_RELEASE}/OWASP_Application_Security_Verification_Standard_5.0.0_en.json",
    "bcdbec214d70abcfad9284a31d4f9e5134305831d628aad3aa85d7e26626cb35",
)
NIST53B_PDF = (
    FIXTURES / "documents" / "nist-sp800-53b.pdf",
    "8a9dae903c2e4924d7b67c246faa32757d15f9731abb85922fad63f9ea0e02fa",
)
NIST53B_XLSX = (
    FIXTURES / "structured" / "sp800-53b-control-baselines.xlsx",
    "0b6c2bfe0ffc9f3a7af9a5bad9375cf1b7ac5fb19402109a5bb41e3bba950335",
)

pytestmark = pytest.mark.acceptance

Recorder = Callable[[str], contextlib.AbstractContextManager[list[str]]]


@pytest.fixture(scope="module")
def record() -> Iterator[Recorder]:
    """Collect each document's failures and write them to result.json when the module ends."""
    commit = os.environ.get("INGESTION_COMMIT", "")
    if not commit:
        pytest.fail("INGESTION_COMMIT is not set: run `task test:acceptance`, which records the commit under test")
    artifacts = os.environ.get("DOCLING_ARTIFACTS_PATH", "")
    if not artifacts or not Path(artifacts).is_dir():
        pytest.fail("DOCLING_ARTIFACTS_PATH is not a models directory: run `task test:acceptance`, which fetches them")
    results: list[dict[str, Any]] = []

    @contextlib.contextmanager
    def recorded(document: str) -> Iterator[list[str]]:
        failures: list[str] = []
        try:
            yield failures
        except BaseException:
            failures.append("the spec stopped before checking every criterion; see the pytest output")
            raise
        finally:
            results.append(
                {"document": document, "ingestion_commit": commit, "passed": not failures, "failures": failures}
            )

    yield recorded
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUTPUT_DIR / "result.json").write_text(json.dumps(results, indent=2, ensure_ascii=False) + "\n")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _download(url: str, sha256: str) -> bytes:
    """The pinned file at *url*, from .test-output/acceptance/ if a copy there has *sha256*, else downloaded."""
    path = OUTPUT_DIR / url.rsplit("/", 1)[1]
    if path.is_file() and _sha256(path.read_bytes()) == sha256:
        return path.read_bytes()
    with urllib.request.urlopen(url, timeout=120) as response:  # noqa: S310 - a pinned https URL
        data: bytes = response.read()
    if _sha256(data) != sha256:
        pytest.fail(
            f"{url} has sha256 {_sha256(data)}, not the pinned {sha256} (crosscodex docs/dev/test-sources.md); "
            "the download was not kept. Check the release, then update the pin and the expectations together."
        )
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".partial")
    partial.write_bytes(data)
    partial.replace(path)
    return data


def _committed(path: Path, sha256: str) -> bytes:
    data = read_lfs_fixture(path)
    if _sha256(data) != sha256:
        pytest.fail(f"{path} has sha256 {_sha256(data)}, not the pinned {sha256}")
    return data


async def _converted(
    channel: grpc.aio.Channel, content: bytes, mapping: str, failures: list[str]
) -> dict[str, Any] | None:
    """The stored output of *content* through *mapping*; None, with the reason in *failures*, if there is none."""
    stub = ingestion_pb2_grpc.IngestionServiceStub(channel)
    tenant = common_pb2.TenantContext(tenant_id=TENANT)
    response = await stub.ConvertDocument(
        ingestion_pb2.ConvertDocumentRequest(tenant_context=tenant, content=content, mapping=mapping)
    )
    request = ingestion_pb2.GetDocumentRequest(tenant_context=tenant, document_id=response.document_id)
    deadline = time.monotonic() + TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        document = (await stub.GetDocument(request)).document
        if document.conversion_status == common_pb2.JOB_STATUS_COMPLETED:
            output: dict[str, Any] = json.loads(
                Path(document.structured_json_uri.removeprefix("file://")).read_text(encoding="utf-8")
            )
            return output
        if document.conversion_status == common_pb2.JOB_STATUS_FAILED:
            code = common_pb2.ErrorCode.Name(document.error.code)
            failures.append(f"{mapping}: conversion failed ({code}): {document.error.message}")
            return None
        await asyncio.sleep(2)
    failures.append(f"{mapping}: no result within {TIMEOUT_SECONDS // 60} minutes")
    return None


def _source_failures(output: dict[str, Any], mapping: Mapping) -> list[str]:
    """ASVS criterion 5, checked for both documents: the method, the source kind and the mapping's SHA-256."""
    metadata = output["metadata"]
    found = (metadata["structure_method"], metadata["source"]["kind"], metadata["source"].get("mapping"))
    expected = (
        "mapping",
        "document",
        {"id": mapping.id, "sha256": mapping.sha256, "mapping_version": mapping.document["mapping_version"]},
    )
    return [] if found == expected else [f"source record: expected {expected}, got {found}"]


def _warning_failures(output: dict[str, Any]) -> list[str]:
    if "mapping_rows_dropped" in output["metadata"]["structure"]["warnings"]:
        return []
    return ["the warning mapping_rows_dropped is missing"]


def _release_oracle(output: dict[str, Any]) -> dict[str, Any]:
    """The `owasp-asvs-5.0.0-json` output in the shape of `make_oracle.asvs_nodes`."""
    oracle: dict[str, Any] = {}
    for node_id, node in output_nodes(output["elements"]).items():
        if node.role == "group":
            oracle[node_id] = {"parent": node.parent, "title": node.title}
        else:
            oracle[node_id] = {"parent": node.parent, "text": node.text, "level": node.properties.get("level")}
    return oracle


async def test_owasp_asvs_5_0_0_pdf_meets_the_acceptance_criteria(grpc_server_and_channel, record: Recorder):
    _, channel = grpc_server_and_channel
    mapping = REGISTRY.get("owasp-asvs-5.0.0-pdf")
    assert mapping is not None

    with record("owasp-asvs-5.0.0.pdf") as failures:
        pdf, release = _download(*ASVS_PDF), _download(*ASVS_JSON)
        data = json.loads(release)
        oracle, _ = asvs_nodes(data, {chapter["Shortcode"] for chapter in data["Requirements"]})
        groups = sum("title" in node for node in oracle.values())
        if (len(oracle), groups) != (442, 97):
            failures.append(f"the release has {len(oracle)} IDs and {groups} groups, not 442 and 97")
        structured = await _converted(channel, release, "owasp-asvs-5.0.0-json", failures)
        if structured is not None and _release_oracle(structured) != oracle:
            failures.append("the owasp-asvs-5.0.0-json output differs from the release it read")
        output = await _converted(channel, pdf, mapping.id, failures)
        if output is not None:
            failures.extend(asvs_failures(output_nodes(output["elements"]), oracle, mapping))
            failures.extend(_source_failures(output, mapping))
            failures.extend(_warning_failures(output))
            dropped = output["metadata"]["dropped"]
            mapped_rows = mapping_row_entries(dropped)
            row_pages = sorted({entry["page"] for entry in mapped_rows})
            if row_pages != [75]:
                failures.append(f"the mapping's dropped `row` entries: expected on page 75 only, got pages {row_pages}")
            # V11.5, left with no readable rows, is the one group removed; its heading is on page 74.
            removed = [e["page"] for e in dropped if e["type"] == "heading" and e["reason"].startswith("group at ")]
            if removed != [74]:
                failures.append(f"removed groups: expected one, on page 74; got pages {removed}")
            groups = sum(node.role == "group" for node in output_nodes(output["elements"]).values())
            if groups != 96:
                failures.append(f"expected 96 groups, got {groups}")

    assert failures == []


async def test_nist_sp800_53b_pdf_meets_the_acceptance_criteria(grpc_server_and_channel, record: Recorder):
    _, channel = grpc_server_and_channel
    mapping = REGISTRY.get("nist-sp800-53b-pdf")
    assert mapping is not None

    with record("nist-sp800-53b.pdf") as failures:
        pdf = _committed(*NIST53B_PDF)
        _committed(*NIST53B_XLSX)
        _, families = sp800_53b(NIST53B_XLSX[0], set())
        oracle, _ = sp800_53b(NIST53B_XLSX[0], families)
        if len(oracle) != 1189:
            failures.append(f"the xlsx has {len(oracle)} IDs, not 1189")
        output = await _converted(channel, pdf, mapping.id, failures)
        if output is not None:
            failures.extend(nist53b_failures(output_nodes(output["elements"]), oracle, mapping, families=20))
            failures.extend(_source_failures(output, mapping))
            failures.extend(_warning_failures(output))
            dropped = output["metadata"]["dropped"]
            tables = [entry["page"] for entry in dropped if entry["type"] == "table"]
            if tables:
                failures.append(
                    f"dropped `table` entries: expected none (document.tables[1] reads page 51); got pages {tables}"
                )
            # A leaked second header row is the first body row of its table part, reported as a routine drop. The
            # `unreadable` rows that keep the warning set are those whose ID cell Docling misplaced or merged
            # (IA-2(6), SC-45(1) and SC-45(2), pinned as lost IDs).
            leaked = [
                e
                for e in dropped
                if e["type"] == "row" and e["cause"] == "rejoin_header" and e["reason"].startswith("row 1 of table ")
            ]
            if len(leaked) != NIST53B_LEAKED_HEADER_ROWS:
                failures.append(f"expected {NIST53B_LEAKED_HEADER_ROWS} leaked header rows dropped, got {len(leaked)}")

    assert failures == []
