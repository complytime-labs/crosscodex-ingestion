"""Unit tests for the dropped-entry builder, and the specs that hold every drop site to the 1.7 contract."""

import json
import re
import string
from collections.abc import Callable
from importlib.resources import files
from pathlib import Path
from typing import Any

import pytest

from crosscodex_ingestion import document_mapping, extractor, fallback
from crosscodex_ingestion.dropped import Cause, dropped_entry
from crosscodex_ingestion.extractor import extract_elements
from crosscodex_ingestion.fallback import outside_structure_entries, structure_layout
from crosscodex_ingestion.output_schema import validate_output
from tests.unit import test_document_mapping as mapping_specs
from tests.unit import test_extractor as extractor_specs
from tests.unit.output_samples import conforming_output

INT32_MAX = 2147483647
SOURCE = Path(extractor.__file__).parent


def _schema() -> dict[str, Any]:
    return json.loads(files("crosscodex_ingestion").joinpath("schemas/structured-output-v1.json").read_text())


class TestDroppedEntry:
    def test_builds_the_four_fields_in_order_with_the_cause_as_a_string(self):
        entry = dropped_entry("row", 3, Cause.UNREADABLE, "x")

        assert entry == {"type": "row", "page": 3, "reason": "x", "cause": "unreadable"}
        assert list(entry) == ["type", "page", "reason", "cause"]
        assert type(entry["cause"]) is str

    def test_a_page_may_be_unknown(self):
        assert dropped_entry("paragraph", None, Cause.TOO_SHORT, "x")["page"] is None

    def test_a_row_count_of_zero_is_kept_as_the_last_key(self):
        entry = dropped_entry("table", 1, Cause.UNREADABLE, "x", body_row_count=0)

        assert entry["body_row_count"] == 0
        assert list(entry)[-1] == "body_row_count"

    def test_without_a_row_count_the_key_is_absent(self):
        assert "body_row_count" not in dropped_entry("table", 1, Cause.EXPORT_FAILED, "x")

    def test_the_causes_are_the_schema_enum(self):
        assert {cause.value for cause in Cause} == set(_schema()["$defs"]["dropped"]["properties"]["cause"]["enum"])


def _empty_heading() -> list[dict]:
    items = [extractor_specs.MockDocItem(label=extractor_specs.DocItemLabel.SECTION_HEADER, text=" ")]
    return extract_elements(extractor_specs.MockDoclingDocument(items), "", "pdf").metadata["dropped"]


def _short_paragraph() -> list[dict]:
    return extract_elements(None, "Too short.\n\nThis paragraph has more than five words in it.\n", "txt").metadata[
        "dropped"
    ]


def _export_failed() -> list[dict]:
    items = [extractor_specs.MockTableItem(error=ValueError("bad cell span"))]
    return extract_elements(extractor_specs.MockDoclingDocument(items), "", "pdf").metadata["dropped"]


def _rejoin_header() -> list[dict]:
    rejoin = extractor_specs.TestTableRejoin
    doc = rejoin._pdf(2)
    for page in (1, 2):
        rejoin._table(doc, page, [rejoin.HEADER, [f"AC-{page}", "x"]], header_rows=1)
    return extract_elements(doc, None, "pdf").metadata["dropped"]


def _page_furniture() -> list[dict]:
    return extract_elements(extractor_specs.TestUnlabelledFurniture._document(), None, "pdf").metadata["dropped"]


def _declared_drop() -> list[dict]:
    elements = [*mapping_specs._layout(), mapping_specs._heading("Appendix A Notes", page=3)]
    return mapping_specs._apply(elements, mapping_specs._drop_mapping(sections=["Appendix .*"])).dropped


def _unreadable() -> list[dict]:
    return mapping_specs._apply(mapping_specs._layout(["1.1.1", "Verify x.", "1"], ["", "No ID.", "1"])).dropped


def _emptied() -> list[dict]:
    elements = [
        *mapping_specs._layout(["1.1.1", "Verify x.", "1"]),
        mapping_specs._heading("V1.2 Validation", page=3),
        mapping_specs._table([mapping_specs.ASVS_HEADER, ["x", "Verify y.", "1"]], page=4),
    ]
    return mapping_specs._apply(elements, mapping_specs._mapping(group_levels=2)).dropped


def _outside_structure() -> list[dict]:
    layout = [
        {"element_id": f"e-{n}", "type": "paragraph", "content": text, "page": 1, "level": None, "parent_id": None}
        for n, text in enumerate(["Preface", "1. One", "2. Two", "3. Three"])
    ]
    _, method, outside = structure_layout(layout)
    return outside_structure_entries(layout, outside, method)


# One real conversion per cause: a cause no scenario can produce is a cause no drop site states.
SCENARIOS: list[tuple[Cause, Callable[[], list[dict]]]] = [
    (Cause.REJOIN_HEADER, _rejoin_header),
    (Cause.PAGE_FURNITURE, _page_furniture),
    (Cause.DECLARED_DROP, _declared_drop),
    (Cause.EMPTY, _empty_heading),
    (Cause.TOO_SHORT, _short_paragraph),
    (Cause.UNREADABLE, _unreadable),
    (Cause.EXPORT_FAILED, _export_failed),
    (Cause.EMPTIED, _emptied),
    (Cause.OUTSIDE_STRUCTURE, _outside_structure),
]


class TestEveryCauseIsProduced:
    @pytest.mark.parametrize(("cause", "scenario"), SCENARIOS, ids=[cause.value for cause, _ in SCENARIOS])
    def test_the_scenario_yields_an_entry_with_the_cause(self, cause, scenario):
        assert cause.value in {entry["cause"] for entry in scenario()}

    def test_the_scenarios_cover_every_cause(self):
        assert {cause for cause, _ in SCENARIOS} == set(Cause)


class TestNoStrayEntryLiterals:
    def test_no_module_but_the_builder_writes_a_dropped_entry_literal(self):
        """`converter.py` also has a `{"reason": ...}` literal: the error file of a failed parse, not an entry."""
        entry_literal = re.compile(r'"type":[^{}]*"reason":')
        offenders = [
            path.name
            for path in sorted(SOURCE.glob("*.py"))
            if path.name != "dropped.py" and entry_literal.search(path.read_text(encoding="utf-8"))
        ]

        assert offenders == []


# Every `*_REASON` template, with the names of its fields. A field is formatted with the int32 maximum, the
# worst case of any count, line or page number; the exception name with 64 characters, the longest the extractor
# keeps; `where` with the page clause, the longest of its two forms.
TEMPLATES: dict[Any, dict[str, tuple[str, ...]]] = {
    extractor: {
        "_MARGIN_TEXT_REASON": ("pages",),
        "_EMPTY_HEADING_ATTACHED_REASON": (),
        "_EMPTY_HEADING_TOP_LEVEL_REASON": (),
        "_REPEATED_HEADER_REASON": ("tail_page",),
        "_TABLE_EXPORT_FAILED_NAMED_REASON": ("exception_name",),
        "_TABLE_EXPORT_FAILED_REASON": (),
        "_TABLE_EMPTY_REASON": (),
        "_SHORT_PARAGRAPH_REASON": (),
    },
    document_mapping: {
        "_SECTION_DROPPED_REASON": ("rule", "elements"),
        "_ARTIFACT_LINE_REASON": ("rule",),
        "_LINE_UNREADABLE_REASON": ("line", "where"),
        "_TABLE_WIDTH_REASON": ("shape", "width", "expected"),
        "_ROW_ID_MISMATCH_REASON": ("row", "table", "shape"),
        "_ROW_REPEATS_HEADER_REASON": ("row", "table", "shape"),
        "_ROW_EMPTY_REASON": ("row", "table", "shape"),
        "_GROUP_EMPTIED_REASON": ("heading", "where"),
    },
}
CASES = [(module, name, fields) for module, names in TEMPLATES.items() for name, fields in names.items()]


def _worst_case(field: str) -> str:
    if field == "exception_name":
        return "E" * 64
    if field == "where":
        return document_mapping._ON_PAGE.format(page=INT32_MAX)
    return str(INT32_MAX)


class TestReasonTemplates:
    @pytest.mark.parametrize("module", TEMPLATES, ids=lambda module: module.__name__.rsplit(".", 1)[-1])
    def test_the_listed_templates_are_every_reason_constant_of_the_module(self, module):
        found = {name for name in vars(module) if name.endswith("_REASON")}

        assert found == set(TEMPLATES[module])

    @pytest.mark.parametrize(("module", "name", "fields"), CASES, ids=[name for _, name, _ in CASES])
    def test_the_listed_fields_are_the_fields_of_the_template(self, module, name, fields):
        parsed = {field for _, field, _, _ in string.Formatter().parse(getattr(module, name)) if field is not None}

        assert parsed == set(fields)

    @pytest.mark.parametrize(("module", "name", "fields"), CASES, ids=[name for _, name, _ in CASES])
    def test_the_template_fits_the_reason_bound_in_the_worst_case(self, module, name, fields):
        reason = getattr(module, name).format(**{field: _worst_case(field) for field in fields})
        output = conforming_output()
        output["metadata"]["dropped"] = [dropped_entry("heading", INT32_MAX, Cause.EMPTY, reason)]

        validate_output(output)
        assert len(reason) <= 256


class TestOutsideStructureReasons:
    @pytest.mark.parametrize("method", sorted(fallback._OUTSIDE_REASONS))
    def test_each_reason_fits_the_reason_bound(self, method):
        reason = fallback._OUTSIDE_REASONS[method]
        output = conforming_output()
        output["metadata"]["dropped"] = [dropped_entry("paragraph", 1, Cause.OUTSIDE_STRUCTURE, reason)]

        validate_output(output)
        assert len(reason) <= 256
