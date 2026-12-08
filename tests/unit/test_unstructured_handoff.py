"""A document with no structure is handed back unstructured when the caller opts in (schema 1.8, `none`)."""

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from crosscodex_ingestion import converter
from crosscodex_ingestion.config import IngestionSettings
from crosscodex_ingestion.converter import (
    NoDocumentContentError,
    NoDocumentStructureError,
    RepeatedControlIdsError,
    convert_document,
)
from crosscodex_ingestion.error_reason import ErrorReason
from crosscodex_ingestion.html_profile import load_html_profiles
from crosscodex_ingestion.mapping import load_registry
from crosscodex_ingestion.output_schema import SCHEMA_VERSION, validate_output
from crosscodex_ingestion.structured import StructuredSourceError
from tests.unit.test_converter import TXT_MAPPING, _proc

PROFILES = load_html_profiles("")
MAPPINGS = load_registry("")
SETTINGS = IngestionSettings()
# Prose: no heading, table or numbered line for the fallback tiers to find.
PROSE = "The policy applies to every system.\n\nReviews happen each year.\n\nExceptions need written approval.\n"
LAYOUT_KEYS = {"element_id", "type", "content", "page", "level", "parent_id", "style"}


async def _convert(tmp_path: Path, text: str, name: str = "input.txt", **kwargs: Any) -> dict[str, Any]:
    source = tmp_path / name
    source.write_text(text)
    return await convert_document(str(source), "txt", SETTINGS, PROFILES, MAPPINGS, **kwargs)


class TestRefusalIsTheDefault:
    async def test_prose_without_the_flag_fails_with_the_no_structure_reason(self, tmp_path):
        with pytest.raises(NoDocumentStructureError) as excinfo:
            await _convert(tmp_path, PROSE)

        assert excinfo.value.reason is ErrorReason.NO_STRUCTURE

    async def test_the_flag_defaults_to_false(self, tmp_path):
        with pytest.raises(NoDocumentStructureError):
            await _convert(tmp_path, PROSE, allow_unstructured=False)


class TestHandedBackUnstructured:
    async def test_prose_with_the_flag_returns_its_layout_with_method_none(self, tmp_path):
        result = await _convert(tmp_path, PROSE, allow_unstructured=True)

        validate_output(result)
        assert result["schema_version"] == SCHEMA_VERSION == "1.8"
        assert result["metadata"]["structure_method"] == "none"

    async def test_every_paragraph_is_present_in_document_order_without_a_role(self, tmp_path):
        result = await _convert(tmp_path, PROSE, allow_unstructured=True)

        assert [e["content"] for e in result["elements"]] == [p.strip() for p in PROSE.split("\n\n") if p.strip()]
        assert [e["element_id"] for e in result["elements"]] == ["e-001", "e-002", "e-003"]
        for element in result["elements"]:
            assert set(element) == LAYOUT_KEYS
            assert (element["type"], element["page"], element["parent_id"]) == ("paragraph", None, None)

    async def test_the_structure_signals_are_measured_and_say_no_structure_was_found(self, tmp_path):
        result = await _convert(tmp_path, PROSE, allow_unstructured=True)

        structure = result["metadata"]["structure"]
        assert (structure["heading_count"], structure["table_count"], structure["unparented_count"]) == (0, 0, 3)
        assert "no_structure_found" in structure["warnings"]
        assert result["metadata"]["element_count"] == len(result["elements"]) == 3

    async def test_structuring_dropped_nothing_so_dropped_lists_only_the_extraction(self, tmp_path):
        result = await _convert(tmp_path, PROSE, allow_unstructured=True)

        assert result["metadata"]["dropped"] == []

    async def test_the_title_is_the_one_the_converter_found(self, tmp_path):
        result = await _convert(tmp_path, PROSE, allow_unstructured=True)

        assert result["metadata"]["title"] is None

    async def test_the_output_is_byte_stable(self, tmp_path):
        first = await _convert(tmp_path, PROSE, allow_unstructured=True)
        second = await _convert(tmp_path, PROSE, "again.txt", allow_unstructured=True)

        for result in (first, second):
            result["metadata"].pop("processing_time_ms")
        assert json.dumps(first, separators=(",", ":")) == json.dumps(second, separators=(",", ":"))


class TestTheFlagChangesNothingElse:
    async def test_a_document_with_structure_is_structured_as_usual(self, tmp_path):
        text = "1. First\n\nbody one.\n\n2. Second\n\nbody two.\n\n3. Third\n\nbody three.\n"

        with_flag = await _convert(tmp_path, text, allow_unstructured=True)
        without = await _convert(tmp_path, text, "plain.txt")

        for result in (with_flag, without):
            result["metadata"].pop("processing_time_ms")
        assert with_flag == without
        assert with_flag["metadata"]["structure_method"] == "pattern"

    async def test_a_document_that_converts_to_no_text_still_fails(self, tmp_path):
        with pytest.raises(NoDocumentContentError):
            await _convert(tmp_path, "\n\n", allow_unstructured=True)

    async def test_controls_with_repeated_ids_still_fail(self, tmp_path):
        with pytest.raises(RepeatedControlIdsError):
            await _convert(tmp_path, "1.1 first\n\n1.2 second\n\n3. third\n", allow_unstructured=True)

    async def test_a_mapping_that_does_not_fit_still_fails_with_the_flag(self, tmp_path):
        with pytest.raises(StructuredSourceError) as excinfo:
            await _convert(tmp_path, PROSE, mapping=TXT_MAPPING, allow_unstructured=True)

        assert excinfo.value.reason is ErrorReason.MAPPING_NO_FIT

    @pytest.mark.parametrize(
        ("mapping", "flag", "sent"),
        [(None, True, True), (None, False, False), (TXT_MAPPING, True, False)],
        ids=["flag", "no-flag", "mapping-ignores-flag"],
    )
    @patch("crosscodex_ingestion.converter.shutil.copy2")
    async def test_the_job_carries_the_flag_only_without_a_mapping(self, mock_copy2, mapping, flag, sent):
        proc = _proc(0)
        with (
            patch("crosscodex_ingestion.converter.asyncio.create_subprocess_exec", AsyncMock(return_value=proc)),
            pytest.raises(converter.ConversionError),  # the fake worker wrote no output; only the job matters
        ):
            await convert_document(
                "/tmp/x.txt", "txt", SETTINGS, PROFILES, MAPPINGS, mapping=mapping, allow_unstructured=flag
            )

        job = json.loads(proc.communicate.call_args.kwargs["input"])
        assert job.get("allow_unstructured", False) is sent
