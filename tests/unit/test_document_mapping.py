"""Tests for document_mapping.py \u2014 reading repaired layout elements through a document mapping into a tree."""

import copy
import logging
from typing import Any

import pytest

from crosscodex_ingestion.config import IngestionSettings
from crosscodex_ingestion.document_mapping import (
    DocumentLimitError,
    DocumentMappingError,
    Location,
    MappingResult,
    Problem,
    apply_mapping,
    fold,
)
from crosscodex_ingestion.mapping import Mapping
from crosscodex_ingestion.structured import MAX_DEPTH, StructuredLimits, TreeNode

LIMITS = StructuredLimits.from_settings(IngestionSettings())
SENTINEL = "ZQX-sentinel-7731"

ASVS = {
    "mapping_version": 1,
    "id": "example-1.0-pdf",
    "title": "Example",
    "source": {"format": "pdf", "release": "https://example.org/example.pdf"},
    "document": {
        "text_folds": ["whitespace", "quotes", "dashes"],
        "headings": {"match": r"(?P<id>V\d+(?:\.\d+)*) (?P<title>.+)"},
        "tables": [
            {
                "columns": [
                    {"header": "#", "role": "id", "pattern": r"\d+\.\d+\.\d+", "prepend": "V"},
                    {"header": "Description", "role": "text"},
                    {"header": "Level", "property": "level"},
                ]
            }
        ],
        "parent": {"id_prefix": {"separator": "."}},
    },
}

SP800_53B = {
    "mapping_version": 1,
    "id": "example-1.0-pdf",
    "title": "Example",
    "source": {"format": "pdf", "release": "https://example.org/example.pdf"},
    "document": {
        "text_folds": ["whitespace", "dashes"],
        "headings": {"match": r"(?P<id>3\.\d+) (?P<title>.+) FAMILY"},
        "tables": [
            {
                "columns": [
                    {"header_contains": "CONTROL NUMBER", "role": "id", "pattern": r"[A-Z]{2}-\d+(?:\(\d+\))?"},
                    {"header_contains": "CONTROL NAME", "role": "title"},
                    {"property": "low"},
                ]
            }
        ],
        "parent": {"id_prefix": {"separator": "(", "otherwise": "nearest_heading"}},
    },
}

ASVS_HEADER = ["#", "Description", "Level"]


def _mapping(base: dict = ASVS, *, drop: tuple[str, ...] = (), **changes: Any) -> Mapping:
    """A validated copy of *base*; ``document`` keys in *changes* replace the document block's, others the top level."""
    out = copy.deepcopy(base)
    out["document"].update(changes.pop("document", {}))
    out.update(changes)
    for key in drop:
        out["document"].pop(key, None)
    return Mapping.from_document(out, "e" * 64, "test")


def _heading(content: str, page: int = 1) -> dict[str, Any]:
    return {"type": "heading", "content": content, "page": page, "level": 1}


def _paragraph(content: str, page: int = 1) -> dict[str, Any]:
    return {"type": "paragraph", "content": content, "page": page, "level": None}


def _table(
    rows: list[list[str]], header_rows: int = 1, page: int = 1, row_pages: list[int] | None = None
) -> dict[str, Any]:
    return {
        "type": "table",
        "content": "| table |",
        "page": page,
        "level": None,
        "cells": rows,
        "header_rows": header_rows,
        "row_pages": row_pages if row_pages is not None else [page] * len(rows),
    }


def _asvs_table(*body: list[str], page: int = 2) -> dict[str, Any]:
    return _table([ASVS_HEADER, *body], page=page)


def _layout(*body: list[str]) -> list[dict[str, Any]]:
    """Two ASVS headings, then one table with *body* rows (default: two requirements)."""
    rows = body or (["1.1.1", "Verify x.", "1"], ["1.1.2", "Verify y.", "2"])
    return [_heading("V1 Encoding"), _heading("V1.1 Architecture"), _asvs_table(*rows)]


def _apply(elements: list[dict[str, Any]], mapping: Mapping | None = None, limits: StructuredLimits = LIMITS):
    mapping = mapping or _mapping()
    result = apply_mapping(elements, mapping.document, mapping.patterns, limits)
    # The warning is set exactly when an entry says rows or groups were lost; a clean read keeps it unset.
    assert result.rows_dropped == any(entry["cause"] in {"unreadable", "emptied"} for entry in result.dropped)
    return result


def _problems(elements: list[dict[str, Any]], mapping: Mapping | None = None) -> DocumentMappingError:
    with pytest.raises(DocumentMappingError) as raised:
        _apply(elements, mapping)
    return raised.value


def _limits(**overrides: int) -> StructuredLimits:
    return StructuredLimits(**{**LIMITS.__dict__, **overrides})


def _tree(roots: list[TreeNode]) -> list[Any]:
    """(id, [children]) pairs, for comparing shapes."""
    return [(node.id, _tree(node.children)) for node in roots]


def _all(roots: list[TreeNode]) -> dict[str, TreeNode]:
    out: dict[str, TreeNode] = {}
    stack = list(roots)
    while stack:
        node = stack.pop()
        out[node.id] = node
        stack.extend(node.children)
    return out


QUOTES = [(cp, "'") for cp in (0x2018, 0x2019, 0x201A, 0x201B, 0x2032)] + [
    (cp, '"') for cp in (0x201C, 0x201D, 0x201E, 0x201F, 0x2033)
]
DASHES = [(cp, "-") for cp in (*range(0x2010, 0x2016), 0x2212)]


class TestFold:
    @pytest.mark.parametrize(("code_point", "folded"), QUOTES, ids=[f"U+{cp:04X}" for cp, _ in QUOTES])
    def test_quotes(self, code_point, folded):
        assert fold(f"a{chr(code_point)}b", ["quotes"]) == f"a{folded}b"

    @pytest.mark.parametrize(("code_point", "folded"), DASHES, ids=[f"U+{cp:04X}" for cp, _ in DASHES])
    def test_dashes(self, code_point, folded):
        assert fold(f"a{chr(code_point)}b", ["dashes"]) == f"a{folded}b"

    def test_whitespace_folds_go_whitespace_runs_and_trims(self):
        assert fold("\t a\u0085b\u00a0\u00a0c\u2028d \n\v\f\re\u3000 ", ["whitespace"]) == "a b c d e"

    def test_undeclared_folds_leave_the_text_unchanged(self):
        text = " a\u2019\u2013b  "
        assert fold(text, []) == text
        assert fold(text, ["whitespace"]) == "a\u2019\u2013b"

    def test_declared_order_does_not_change_the_result(self):
        text = "\u201cx\u201d\u00a0\u2014 y\u2019s "
        assert fold(text, ["whitespace", "dashes", "quotes"]) == fold(text, ["quotes", "dashes", "whitespace"])
        assert fold(text, ["quotes", "dashes", "whitespace"]) == '"x" - y\'s'

    def test_a_lone_surrogate_matches_no_pattern(self):
        elements = [
            _heading("V1 Encoding"),
            _heading("V1.1 Arch\ud800"),
            _heading("V1.1 Architecture"),
            _asvs_table(["1.1.1", "Verify x.", "1"], ["1.1.2\ud800", "Verify y.", "1"]),
        ]
        result = _apply(elements)
        assert _tree(result.roots) == [("V1", [("V1.1", [("V1.1.1", [])])])]
        assert result.dropped == [
            {
                "type": "row",
                "page": 2,
                "reason": "row 2 of table 1 does not match the ID pattern of document.tables[0]; not read",
                "cause": "unreadable",
            }
        ]


class TestTables:
    def test_exact_guard_selects_and_reads_rows(self):
        result = _apply(_layout())
        assert isinstance(result, MappingResult)
        nodes = _all(result.roots)
        assert (nodes["V1.1.1"].text, nodes["V1.1.1"].title, nodes["V1.1.1"].properties) == (
            "Verify x.",
            None,
            {"level": "1"},
        )
        assert result.dropped == []
        assert result.rows_dropped is False

    def test_exact_guard_rejects_other_header_text(self):
        elements = [
            _heading("V1 Encoding"),
            _heading("V1.1 Architecture"),
            _table([["#.", "Description", "Level"], ["1.1.1", "x", "1"]]),
        ]
        error = _problems(elements)
        assert error.problems == [Problem("table_rule_unmatched", selector="document.tables[0]", total=1)]

    def test_contains_guard_selects(self):
        elements = [
            _heading("3.19 SYSTEM AND INFORMATION INTEGRITY FAMILY"),
            _table([["SECURITY CONTROL NUMBER", "CONTROL NAME", "LOW"], ["SI-1", "Policy", "x"], ["SI-1(1)", "E", ""]]),
        ]
        result = _apply(elements, _mapping(SP800_53B))
        assert _tree(result.roots) == [("3.19", [("SI-1", [("SI-1(1)", [])])])]
        assert _all(result.roots)["SI-1"].title == "Policy"

    def test_two_header_rows_are_joined_by_a_space(self):
        mapping = _mapping(
            SP800_53B,
            document={
                "tables": [
                    {
                        "columns": [
                            {"header": "CONTROL NUMBER", "role": "id", "pattern": r"[A-Z]{2}-\d+(?:\(\d+\))?"},
                            {"header": "CONTROL NAME", "role": "title"},
                        ]
                    }
                ]
            },
        )
        elements = [
            _heading("3.19 SYSTEM AND INFORMATION INTEGRITY FAMILY"),
            _table([["CONTROL", "CONTROL"], ["NUMBER", "NAME"], ["SI-1", "Policy"], ["SI-1(1)", "E"]], header_rows=2),
        ]
        assert _tree(_apply(elements, mapping).roots) == [("3.19", [("SI-1", [("SI-1(1)", [])])])]

    def test_table_without_header_rows_is_not_selected(self):
        elements = [
            _heading("V1 Encoding"),
            _heading("V1.1 Arch"),
            _table([ASVS_HEADER, ["1.1.1", "x", "1"]], header_rows=0),
        ]
        assert _problems(elements).problems == [Problem("table_rule_unmatched", selector="document.tables[0]", total=1)]

    def test_width_mismatch_drops_the_table_once(self):
        elements = [
            *_layout(),
            _table([[*ASVS_HEADER, "Extra"], ["1.1.3", "z", "1", "e"]], page=3),
        ]
        result = _apply(elements)
        assert result.dropped == [
            {
                "type": "table",
                "page": 3,
                "reason": (
                    "table matches the headers of document.tables[0] but has 4 columns, not 3; its rows were not read"
                ),
                "cause": "unreadable",
                "body_row_count": 1,
            }
        ]
        assert "V1.1.3" not in _all(result.roots)
        assert result.rows_dropped is True

    def test_a_header_only_table_that_mismatches_has_no_body_rows(self):
        result = _apply([*_layout(), _table([[*ASVS_HEADER, "Extra"]], page=3)])
        assert [(e["cause"], e["body_row_count"]) for e in result.dropped] == [("unreadable", 0)]
        assert result.rows_dropped is True

    def test_a_group_whose_only_table_mismatches_stays_a_problem(self):
        # Dropping a whole table must not let prune remove its group: the conversion keeps failing.
        elements = [
            *_layout(["1.1.1", "Verify x.", "1"]),
            _heading("V1.2 Validation", page=3),
            _table([[*ASVS_HEADER, "Extra"], ["1.2.1", "z", "1", "e"]], page=4),
        ]
        error = _problems(elements, _mapping(group_levels=2))
        assert error.problems == [Problem("group_without_children", location=Location(page=3, heading=3))]

    def test_a_mismatched_only_candidate_table_stays_unmatched(self):
        elements = [
            _heading("V1 Encoding"),
            _heading("V1.1 Architecture"),
            _table([[*ASVS_HEADER, "Extra"], ["1.1.1", "z", "1", "e"]]),
        ]
        assert _problems(elements).problems == [Problem("table_rule_unmatched", selector="document.tables[0]", total=1)]

    def test_a_mismatched_table_counts_the_rows_below_its_header_rows(self):
        mapping = _mapping(
            SP800_53B,
            document={
                "tables": [
                    {
                        "columns": [
                            {"header": "CONTROL NUMBER", "role": "id", "pattern": r"[A-Z]{2}-\d+(?:\(\d+\))?"},
                            {"header": "CONTROL NAME", "role": "title"},
                        ]
                    }
                ]
            },
        )
        read = _table([["CONTROL", "CONTROL"], ["NUMBER", "NAME"], ["AC-1", "a"], ["AC-1(1)", "b"]], header_rows=2)
        wide = _table(
            [["CONTROL", "CONTROL", "X"], ["NUMBER", "NAME", "Y"], ["AC-2", "b", "x"], ["AC-3", "c", "y"]],
            header_rows=2,
        )
        result = _apply([_heading("3.19 SYSTEM AND INFORMATION INTEGRITY FAMILY"), read, wide], mapping)
        assert [e["body_row_count"] for e in result.dropped] == [2]

    def test_a_mismatched_rejoined_table_counts_the_merged_grid(self):
        # Two pages' rows already merged into one grid by the extractor: the count is the merged body.
        rows = [[*ASVS_HEADER, "Extra"], ["1.1.3", "z", "1", "e"], ["1.1.4", "w", "1", "e"], ["1.1.5", "v", "1", "e"]]
        result = _apply([*_layout(), _table(rows, page=3, row_pages=[3, 3, 4, 4])])
        assert [e["body_row_count"] for e in result.dropped] == [3]

    def test_a_mismatched_table_before_any_heading_is_reported_the_same_way(self):
        result = _apply([_table([[*ASVS_HEADER, "Extra"], ["1.1.3", "z", "1", "e"]], page=1), *_layout()])
        assert result.dropped == [
            {
                "type": "table",
                "page": 1,
                "reason": (
                    "table matches the headers of document.tables[0] but has 4 columns, not 3; its rows were not read"
                ),
                "cause": "unreadable",
                "body_row_count": 1,
            }
        ]

    def test_a_later_entry_selects_a_table_an_earlier_one_width_mismatches(self):
        first = copy.deepcopy(ASVS["document"]["tables"][0])
        second = copy.deepcopy(first)
        second["columns"].append({"header": "Extra", "property": "extra"})
        elements = [
            *_layout(),
            _table([[*ASVS_HEADER, "Extra"], ["1.1.3", "z", "1", "e"]], page=3),
            _table([[*ASVS_HEADER, "Extra", "More"], ["1.1.4", "w", "1", "e", "m"]], page=4),
        ]
        result = _apply(elements, _mapping(document={"tables": [first, second]}))
        nodes = _all(result.roots)
        assert nodes["V1.1.3"].properties == {"level": "1", "extra": "e"}
        assert "V1.1.4" not in nodes
        assert result.dropped == [
            {
                "type": "table",
                "page": 4,
                "reason": (
                    "table matches the headers of document.tables[0] but has 5 columns, not 3; its rows were not read"
                ),
                "cause": "unreadable",
                "body_row_count": 1,
            }
        ]

    def test_prepend_makes_the_id(self):
        assert set(_all(_apply(_layout()).roots)) == {"V1", "V1.1", "V1.1.1", "V1.1.2"}

    def test_unreadable_rows_are_dropped_with_their_reason(self):
        elements = [
            _heading("V1 Encoding"),
            _heading("V1.1 Architecture"),
            _table([["Other"], ["x"]]),
            _asvs_table(
                ["1.1.1", "Verify x.", "1"],
                ["1.1", "Not an ID.", "1"],
                ["", "No ID.", "1"],
                ["1.1.4", " ", "2"],
                page=2,
            ),
        ]
        result = _apply(elements)
        assert result.dropped == [
            {
                "type": "row",
                "page": 2,
                "reason": "row 2 of table 2 does not match the ID pattern of document.tables[0]; not read",
                "cause": "unreadable",
            },
            {
                "type": "row",
                "page": 2,
                "reason": "row 3 of table 2 does not match the ID pattern of document.tables[0]; not read",
                "cause": "unreadable",
            },
            {
                "type": "row",
                "page": 2,
                "reason": "row 4 of table 2 has no title or text under document.tables[0]; not read",
                "cause": "unreadable",
            },
        ]
        assert result.rows_dropped is True
        assert set(_all(result.roots)) == {"V1", "V1.1", "V1.1.1"}

    def test_a_body_row_repeating_the_id_column_header_is_a_routine_drop(self):
        # A converter can flag only the first of two header rows, so the second arrives as a body row.
        result = _apply(_layout(["#", "Requirement", "L"], ["1.1.1", "Verify x.", "1"]))
        assert result.dropped == [
            {
                "type": "row",
                "page": 2,
                "reason": "row 1 of table 1 repeats the ID column header of document.tables[0]; "
                "removed as a header row",
                "cause": "rejoin_header",
            },
        ]
        assert result.rows_dropped is False
        assert set(_all(result.roots)) == {"V1", "V1.1", "V1.1.1"}

    def test_a_body_row_repeating_another_columns_header_stays_unreadable(self):
        result = _apply(_layout(["Description", "Verify x.", "1"], ["1.1.1", "Verify y.", "1"]))
        assert result.dropped == [
            {
                "type": "row",
                "page": 2,
                "reason": "row 1 of table 1 does not match the ID pattern of document.tables[0]; not read",
                "cause": "unreadable",
            },
        ]
        assert result.rows_dropped is True

    def test_row_page_comes_from_row_pages(self):
        elements = [
            _heading("V1 Encoding"),
            _heading("V1.1 Architecture"),
            _table([ASVS_HEADER, ["1.1.1", "x", "1"], ["1.1.2", "y", "1"]], page=4, row_pages=[4, 4, 5]),
        ]
        nodes = _all(_apply(elements).roots)
        assert (nodes["V1.1.1"].page, nodes["V1.1.2"].page) == (4, 5)

    def test_blank_property_cell_is_omitted(self):
        nodes = _all(_apply(_layout(["1.1.1", "Verify x.", ""], ["1.1.2", "Verify y.", " \u00a0"])).roots)
        assert nodes["V1.1.1"].properties == {}
        assert nodes["V1.1.2"].properties == {}

    def test_cell_text_is_folded(self):
        nodes = _all(_apply(_layout(["1.1.1", " Verify\nthe user\u2019s  \u2013 x. ", "1"])).roots)
        assert nodes["V1.1.1"].text == "Verify the user's - x."

    def test_first_matching_entry_wins(self):
        first = copy.deepcopy(ASVS["document"]["tables"][0])
        second = copy.deepcopy(first)
        second["columns"][2] = {"header_contains": "L", "property": "other"}
        elements = [*_layout(), _table([["#", "Description", "Lvl"], ["1.1.3", "z", "3"]])]
        nodes = _all(_apply(elements, _mapping(document={"tables": [first, second]})).roots)
        assert nodes["V1.1.1"].properties == {"level": "1"}
        assert nodes["V1.1.3"].properties == {"other": "3"}

    def test_row_with_footnote_mark_is_dropped(self):
        result = _apply(_layout(["1.1.1", "Verify x.", "1"], ["1.1.2\u00b9", "Verify y.", "1"]))
        assert result.dropped == [
            {
                "type": "row",
                "page": 2,
                "reason": "row 2 of table 1 does not match the ID pattern of document.tables[0]; not read",
                "cause": "unreadable",
            }
        ]
        assert "V1.1.2" not in _all(result.roots)


class TestHeadings:
    def test_matched_heading_becomes_a_node_with_its_page(self):
        elements = [
            _heading("V1 Encoding", page=3),
            _heading("V1.1 Architecture", page=4),
            _asvs_table(["1.1.1", "x", "1"]),
        ]
        nodes = _all(_apply(elements).roots)
        assert (nodes["V1"].title, nodes["V1"].page, nodes["V1"].text) == ("Encoding", 3, None)
        assert nodes["V1.1"].page == 4

    def test_unmatched_heading_is_not_a_node(self):
        elements = [_heading("Introduction"), *_layout(), _paragraph("V9 Not a heading")]
        assert _tree(_apply(elements).roots) == [("V1", [("V1.1", [("V1.1.1", []), ("V1.1.2", [])])])]


class TestParents:
    def test_id_prefix_nests_by_the_cut_id(self):
        assert _tree(_apply(_layout()).roots) == [("V1", [("V1.1", [("V1.1.1", []), ("V1.1.2", [])])])]

    def test_id_prefix_with_parenthesis_separator_and_nearest_heading_otherwise(self):
        elements = [
            _heading("3.19 SYSTEM AND INFORMATION INTEGRITY FAMILY"),
            _table(
                [
                    ["CONTROL NUMBER", "CONTROL NAME", "LOW"],
                    ["SI-1", "Policy", "x"],
                    ["SI-2", "Flaws", "x"],
                    ["SI-2(1)", "Central", ""],
                ]
            ),
            _heading("3.20 SUPPLY CHAIN RISK MANAGEMENT FAMILY"),
            _table([["CONTROL NUMBER", "CONTROL NAME", "LOW"], ["SR-1", "Policy", "x"]]),
        ]
        roots = _apply(elements, _mapping(SP800_53B)).roots
        assert _tree(roots) == [("3.19", [("SI-1", []), ("SI-2", [("SI-2(1)", [])])]), ("3.20", [("SR-1", [])])]

    def test_nearest_heading_parents_rows_and_keeps_headings_top_level(self):
        mapping = _mapping(document={"parent": {"nearest_heading": {}}})
        elements = [
            _heading("V1 Encoding"),
            _asvs_table(["1.1.1", "x", "1"]),
            _heading("V2 Auth"),
            _asvs_table(["2.1.1", "y", "1"]),
        ]
        assert _tree(_apply(elements, mapping).roots) == [("V1", [("V1.1.1", [])]), ("V2", [("V2.1.1", [])])]

    def test_missing_prefix_parent(self):
        elements = [
            _heading("V1 Encoding"),
            _heading("V1.1 Architecture"),
            _asvs_table(["1.1.1", "x", "1"], ["1.2.1", "y", "1"], page=5),
        ]
        assert _problems(elements).problems == [
            Problem("missing_prefix_parent", selector="document.parent", location=Location(page=5, table=1, row=2))
        ]

    def test_prefix_rule_unmatched_when_no_id_has_the_separator(self):
        mapping = _mapping(document={"parent": {"id_prefix": {"separator": "/"}}})
        error = _problems(_layout(), mapping)
        assert error.problems == [Problem("prefix_rule_unmatched", selector="document.parent")]
        assert error.count == 1


class TestTreeChecks:
    def test_group_levels_set_roles(self):
        nodes = _all(_apply(_layout(), _mapping(group_levels=2)).roots)
        assert {node_id: node.role for node_id, node in nodes.items()} == {
            "V1": "group",
            "V1.1": "group",
            "V1.1.1": "control",
            "V1.1.2": "control",
        }

    def test_no_group_levels_makes_every_node_a_control(self):
        assert {node.role for node in _all(_apply(_layout()).roots).values()} == {"control"}

    def test_group_without_children(self):
        error = _problems(_layout(), _mapping(group_levels=3))
        assert error.problems == [
            Problem("group_without_children", location=Location(page=2, table=1, row=1)),
            Problem("group_without_children", location=Location(page=2, table=1, row=2)),
        ]

    def test_a_group_whose_only_rows_are_dropped_is_removed_with_an_entry(self):
        elements = [
            *_layout(["1.1.1", "Verify x.", "1"]),
            _heading("V1.2 Validation", page=3),
            _table([ASVS_HEADER, ["x", "Verify y.", "1"]], page=4),
        ]
        result = _apply(elements, _mapping(group_levels=2))
        assert _tree(result.roots) == [("V1", [("V1.1", [("V1.1.1", [])])])]
        assert result.dropped == [
            {
                "type": "row",
                "page": 4,
                "reason": "row 1 of table 2 does not match the ID pattern of document.tables[0]; not read",
                "cause": "unreadable",
            },
            {
                "type": "heading",
                "page": 3,
                "reason": "group at heading 3 on page 3 has no readable rows; not emitted",
                "cause": "emptied",
            },
        ]
        assert result.rows_dropped

    def test_a_group_whose_only_children_are_removed_is_removed_too(self):
        elements = [
            *_layout(["1.1.1", "Verify x.", "1"]),
            _heading("V2 Authentication", page=3),
            _heading("V2.1 Passwords", page=3),
            _table([ASVS_HEADER, ["", "Verify y.", "1"]], page=4),
        ]
        result = _apply(elements, _mapping(group_levels=2))
        assert _tree(result.roots) == [("V1", [("V1.1", [("V1.1.1", [])])])]
        assert [(entry["type"], entry["reason"]) for entry in result.dropped[1:]] == [
            ("heading", "group at heading 3 on page 3 has no readable rows; not emitted"),
            ("heading", "group at heading 4 on page 3 has no readable rows; not emitted"),
        ]

    def test_a_group_whose_only_line_is_id_only_is_removed_without_a_page(self):
        mapping = _mapping(
            drop=("tables",),
            group_levels=1,
            document={"lines": {"match": r"(?P<id>\d+)\.(?: (?P<text>.+))?"}, "parent": {"nearest_heading": {}}},
        )
        elements = [
            {**_heading("V1 Alpha"), "page": None},
            {**_paragraph("1."), "page": None},
            {**_heading("V2 Beta"), "page": None},
            {**_paragraph("2. Verify z."), "page": None},
        ]
        result = _apply(elements, mapping)
        assert _tree(result.roots) == [("V2", [("2", [])])]
        assert [(entry["type"], entry["page"]) for entry in result.dropped] == [("paragraph", None), ("heading", None)]
        assert result.dropped[1]["reason"] == "group at heading 1 has no readable rows; not emitted"
        assert [entry["cause"] for entry in result.dropped] == ["unreadable", "emptied"]
        assert result.rows_dropped

    def test_a_childless_group_without_drops_in_its_range_is_still_a_problem(self):
        elements = [
            _heading("V1.2 Validation", page=3),
            _asvs_table(["x", "Verify y.", "1"], page=4),
            *_layout(["1.1.1", "Verify x.", "1"]),
            _heading("V1.3 Output", page=5),
        ]
        error = _problems(elements, _mapping(group_levels=2))
        # V1.2's range holds the dropped row, so V1.2 is removed; V1.3 has no drops, so it stays a problem.
        assert error.problems == [Problem("group_without_children", location=Location(page=5, heading=4))]

    def test_a_group_with_a_readable_child_and_a_dropped_row_in_its_range_is_kept(self):
        elements = [
            _heading("V1 Encoding"),
            _heading("V1.2 Validation", page=3),
            _asvs_table(["1.2.1", "Verify x.", "1"], ["x", "Verify y.", "1"], page=4),
        ]
        result = _apply(elements, _mapping(group_levels=2))
        assert _tree(result.roots) == [("V1", [("V1.2", [("V1.2.1", [])])])]
        assert [entry["type"] for entry in result.dropped] == ["row"]
        assert result.rows_dropped

    def test_parent_without_title(self):
        mapping = _mapping(
            document={
                "tables": [
                    {
                        "columns": [
                            {"header": "#", "role": "id", "pattern": r"\d+(?:\.\d+)*", "prepend": "V"},
                            {"header": "Description", "role": "text"},
                            {"header": "Level", "property": "level"},
                        ]
                    }
                ]
            }
        )
        elements = [_heading("V1 Encoding"), _asvs_table(["1.1", "Section text.", ""], ["1.1.1", "x", "1"])]
        assert _problems(elements, mapping).problems == [
            Problem("parent_without_title", location=Location(page=2, table=1, row=1))
        ]

    def test_too_deep(self):
        mapping = _mapping(
            document={
                "tables": [
                    {
                        "columns": [
                            {"header": "#", "role": "id", "pattern": r"\d+(?:\.\d+)*"},
                            {"header": "Description", "role": "title"},
                        ]
                    }
                ]
            },
            drop=("headings",),
        )
        ids = [".".join(["1"] * depth) for depth in range(1, MAX_DEPTH + 2)]
        elements = [_table([["#", "Description"], *([node_id, "T"] for node_id in ids)])]
        with pytest.raises(DocumentMappingError) as raised:
            _apply(elements, mapping, _limits(max_id_length=1000))
        assert raised.value.problems == [Problem("too_deep", location=Location(page=1, table=1, row=MAX_DEPTH + 1))]

    def test_duplicate_id_carries_both_locations(self):
        error = _problems(_layout(["1.1.1", "x", "1"], ["1.1.1", "y", "1"]))
        assert error.problems == [
            Problem(
                "duplicate_id",
                location=Location(page=2, table=1, row=2),
                other=Location(page=2, table=1, row=1),
            )
        ]

    def test_repeated_heading_id_is_duplicate_problem(self):
        elements = [
            _heading("V1 Encoding", page=1),
            _heading("V1.1 Architecture"),
            _heading("V1 Encoding again", page=7),
            _asvs_table(["1.1.1", "x", "1"]),
        ]
        assert _problems(elements).problems == [
            Problem("duplicate_id", location=Location(page=7, heading=3), other=Location(page=1, heading=1))
        ]


class TestFailClosed:
    def test_heading_rule_unmatched_counts_layout_headings(self):
        mapping = _mapping(document={"parent": {"nearest_heading": {}}})
        elements = [_heading("Intro"), _heading("Scope"), _heading("Terms"), _asvs_table(["1.1.1", "x", "1"])]
        error = _problems(elements, mapping)
        assert error.problems == [Problem("heading_rule_unmatched", selector="document.headings", total=3)]

    def test_table_rule_unmatched_counts_layout_tables(self):
        elements = [
            _heading("V1 Encoding"),
            _heading("V1.1 Arch"),
            _table([["A"], ["x"]]),
            _table([["B", "C"], ["y", "z"]]),
        ]
        assert _problems(elements).problems == [Problem("table_rule_unmatched", selector="document.tables[0]", total=2)]

    def test_table_rule_no_rows_when_no_row_is_read(self):
        elements = [_heading("V1 Encoding"), _heading("V1.1 Arch"), _asvs_table(["x", "y", "1"], page=3)]
        assert _problems(elements).problems == [
            Problem("table_rule_no_rows", selector="document.tables[0]", location=Location(page=3, table=1))
        ]

    def test_table_rule_unmatched_when_the_only_candidate_has_another_width(self):
        elements = [
            _heading("V1 Encoding"),
            _heading("V1.1 Arch"),
            _table([[*ASVS_HEADER, "Extra"], ["1.1.1", "x", "1", "e"]], page=3),
        ]
        assert _problems(elements).problems == [Problem("table_rule_unmatched", selector="document.tables[0]", total=1)]

    def test_three_problems_in_document_order(self):
        unmatched = {"columns": [{"header": "Nope", "role": "id", "pattern": "x"}, {"role": "text"}]}
        mapping = _mapping(document={"tables": [ASVS["document"]["tables"][0], unmatched]})
        elements = [
            _heading("V1 Encoding", page=1),
            _asvs_table(["1.2.1", "x", "1"], page=2),
            _heading("V1 Encoding", page=3),
        ]
        error = _problems(elements, mapping)
        assert error.problems == [
            Problem("missing_prefix_parent", selector="document.parent", location=Location(page=2, table=1, row=1)),
            Problem("duplicate_id", location=Location(page=3, heading=2), other=Location(page=1, heading=1)),
            Problem("table_rule_unmatched", selector="document.tables[1]", total=1),
        ]
        assert error.count == 3

    def test_problems_beyond_the_listing_limit_are_counted(self):
        error = _problems(_layout(*(["1.1.1", "x", "1"] for _ in range(26))))
        assert len(error.problems) == 20
        assert error.count == 25
        assert error.problems[0] == Problem(
            "duplicate_id", location=Location(page=2, table=1, row=2), other=Location(page=2, table=1, row=1)
        )


class TestLimits:
    def test_id_length_is_checked_after_prepend(self):
        mapping = _mapping(
            document={
                "tables": [
                    {
                        "columns": [
                            {"header": "#", "role": "id", "pattern": r"[0-9.]+", "prepend": "V"},
                            {"header": "Description", "role": "text"},
                            {"header": "Level", "property": "level"},
                        ]
                    }
                ]
            }
        )
        assert _apply(_layout(["1.1.1", "x", "1"]), mapping, _limits(max_id_length=6)).roots
        with pytest.raises(DocumentLimitError) as raised:
            _apply(_layout(["1.1.1", "x", "1"]), mapping, _limits(max_id_length=5))
        assert (raised.value.setting, raised.value.limit) == ("max_id_length", 5)

    def test_cell_length_on_a_text_cell(self):
        with pytest.raises(DocumentLimitError) as raised:
            _apply(_layout(["1.1.1", "x" * 11, "1"]), limits=_limits(max_cell_length=10))
        assert (raised.value.setting, raised.value.limit) == ("max_cell_length", 10)

    def test_structured_nodes_count_nodes_and_row_drops(self):
        rows = (["1.1.1", "x", "1"], ["bad", "y", "1"])
        assert _apply(_layout(*rows), limits=_limits(max_structured_nodes=4)).roots
        with pytest.raises(DocumentLimitError) as raised:
            _apply(_layout(*rows, ["worse", "z", "1"]), limits=_limits(max_structured_nodes=4))
        assert (raised.value.setting, raised.value.limit) == ("max_structured_nodes", 4)


LINES = {
    "mapping_version": 1,
    "id": "example-1.0-pdf",
    "title": "Example",
    "source": {"format": "pdf", "release": "https://example.org/example.pdf"},
    "document": {
        "text_folds": ["whitespace"],
        "lines": {"match": r"(?P<id>\d+(?:\.\d+)*) (?P<text>.+)"},
        "parent": {"nearest_heading": {}},
    },
}


def _lines_mapping(**document: Any) -> Mapping:
    return _mapping(LINES, document=document)


PREFIXED = {"parent": {"id_prefix": {"separator": "."}}}


def _list_item(content: str, page: int = 1) -> dict[str, Any]:
    return {"type": "list_item", "content": content, "page": page, "level": None}


def _text(roots: list[TreeNode]) -> dict[str, str | None]:
    """Node ID to text, over every node of the *roots*' trees."""
    out: dict[str, str | None] = {}
    for node in roots:
        out[node.id] = node.text
        out.update(_text(node.children))
    return out


class TestLines:
    def test_a_match_starts_a_node_and_following_lines_join_by_one_space(self):
        result = _apply(
            [_paragraph("1 First rule\ncontinues here\n  and here\n1.1 Sub rule"), _list_item("2 Second")],
            _lines_mapping(lines={"match": r"(?P<id>\d+(?:\.\d+)*) (?P<title>.+)"}, **PREFIXED),
        )

        assert _tree(result.roots) == [("1", [("1.1", [])]), ("2", [])]
        assert _text(result.roots) == {"1": "continues here and here", "1.1": None, "2": None}
        assert [n.title for n in result.roots] == ["First rule", "Second"]
        assert result.roots[0].page == 1

    def test_text_continues_across_paragraphs_and_list_items_and_stops_at_a_heading(self):
        elements = [
            _paragraph("1 First", page=3),
            _list_item("second line", page=4),
            _paragraph("third line", page=4),
            _heading("Chapter"),
            _paragraph("orphan line"),
            _paragraph("2 Next"),
        ]
        result = _apply(elements, _lines_mapping())

        assert _text(result.roots) == {"1": "First second line third line", "2": "Next"}
        assert result.roots[0].page == 3

    def test_text_stops_at_a_table(self):
        elements = [_paragraph("1 First\nsecond"), _table([["h"], ["c"]]), _paragraph("late line")]

        assert _text(_apply(elements, _lines_mapping()).roots) == {"1": "First second"}

    def test_no_node_comes_from_a_table_cell(self):
        elements = [_paragraph("1 First"), _table([["1.1 Header"], ["2 Cell text"]]), _paragraph("2 Second")]

        assert _tree(_apply(elements, _lines_mapping()).roots) == [("1", []), ("2", [])]

    def test_a_whitespace_only_id_group_is_not_a_match_even_without_the_whitespace_fold(self):
        mapping = _lines_mapping(text_folds=[], lines={"match": r"(?P<id>\s*)(?P<text>\S.*)"})

        assert _problems([_paragraph("1 First"), _paragraph("  tail")], mapping).problems == [
            Problem("line_rule_unmatched", selector="document.lines", total=2)
        ]

    def test_a_whitespace_only_title_group_is_no_title_even_without_the_whitespace_fold(self):
        mapping = _lines_mapping(
            text_folds=[], lines={"match": r"(?P<id>\d+)(?P<title>\s*)(?P<text>.*)"}, parent={"nearest_heading": {}}
        )

        result = _apply([_paragraph("1 body")], mapping)

        assert [(n.id, n.title, n.text) for n in result.roots] == [("1", None, "body")]

    @pytest.mark.parametrize(
        "pattern",
        [r"(?P<id>\s*)(?P<title>\S.*)", r"(?P<id>V\d+)(?P<title>\s*)"],
        ids=["blank id", "blank title"],
    )
    def test_a_heading_with_a_whitespace_only_group_is_not_a_node_even_without_the_whitespace_fold(self, pattern):
        mapping = _mapping(
            drop=("tables",),
            document={"text_folds": [], "headings": {"match": pattern}, "parent": {"nearest_heading": {}}},
        )

        assert _problems([_heading(" Intro"), _heading("V1 ")], mapping).problems == [
            Problem("heading_rule_unmatched", selector="document.headings", total=2)
        ]

    def test_headings_are_not_read_for_lines(self):
        assert _tree(_apply([_heading("9 Heading text"), _paragraph("1 First")], _lines_mapping()).roots) == [("1", [])]

    def test_title_and_text_groups_are_optional(self):
        title_only = _lines_mapping(lines={"match": r"(?P<id>\d+) (?P<title>.+)"})
        id_only = _lines_mapping(lines={"match": r"(?P<id>\d+)"})
        elements = [_paragraph("1 Name\nbody line"), _paragraph("2 Other")]

        titled = _apply(elements, title_only).roots
        assert [(n.id, n.title, n.text) for n in titled] == [("1", "Name", "body line"), ("2", "Other", None)]
        bare = _apply([_paragraph("7\nbody", page=3), _paragraph("8", page=4)], id_only)
        assert [(n.id, n.title, n.text) for n in bare.roots] == [("7", None, "body")]
        assert bare.dropped == [
            {
                "type": "paragraph",
                "page": 4,
                "reason": "line 3 on page 4 matches document.lines but has no title or text; not read",
                "cause": "unreadable",
            }
        ]
        assert bare.rows_dropped is True

    def test_an_id_only_match_without_a_page_omits_it_from_the_reason(self):
        mapping = _lines_mapping(lines={"match": r"(?P<id>\d+)(?: (?P<text>.+))?"})

        result = _apply([_paragraph("1 x"), {**_paragraph("2"), "page": None}], mapping)

        assert [e["reason"] for e in result.dropped] == [
            "line 2 matches document.lines but has no title or text; not read"
        ]

    def test_a_document_whose_only_matches_are_id_only_is_line_rule_unmatched(self):
        mapping = _lines_mapping(lines={"match": r"(?P<id>\d+)"})

        assert _problems([_paragraph("1"), _paragraph("2")], mapping).problems == [
            Problem("line_rule_unmatched", selector="document.lines", total=2)
        ]

    def test_an_id_only_drop_counts_toward_max_structured_nodes(self):
        mapping = _lines_mapping(lines={"match": r"(?P<id>\d+)(?: (?P<text>.+))?"})
        elements = [_paragraph("1 a"), _paragraph("2"), _paragraph("3")]

        assert _apply(elements, mapping, _limits(max_structured_nodes=3)).roots
        with pytest.raises(DocumentLimitError) as raised:
            _apply(elements, mapping, _limits(max_structured_nodes=2))
        assert raised.value.setting == "max_structured_nodes"

    def test_a_match_with_an_empty_id_is_not_a_match(self):
        mapping = _lines_mapping(lines={"match": r"(?P<id>\d*)(?: (?P<text>.+))?"})

        result = _apply([_paragraph("1 First\n x\n2 Second")], mapping)

        assert _text(result.roots) == {"1": "First x", "2": "Second"}

    def test_folds_apply_to_lines_and_blank_lines_are_skipped(self):
        result = _apply([_paragraph("1\u00a0\u00a0First\n\n \t \n  next\u2003line ")], _lines_mapping())

        assert _text(result.roots) == {"1": "First next line"}

    def test_the_location_is_the_page_and_the_line_number(self):
        result = _apply([_paragraph("1 A\nx", page=2), _paragraph("2 B", page=3)], _lines_mapping())

        assert [n.location for n in result.roots] == ["page 2, line 1", "page 3, line 3"]

    def test_line_nodes_take_the_nearest_heading_parent(self):
        mapping = _mapping(
            ASVS,
            document={"lines": {"match": r"(?P<id>L\d+) (?P<text>.+)"}, "parent": {"nearest_heading": {}}},
            drop=("tables",),
        )

        result = _apply([_heading("V1 Encoding"), _paragraph("L1 first"), _paragraph("L2 second")], mapping)

        assert _tree(result.roots) == [("V1", [("L1", []), ("L2", [])])]

    def test_duplicate_line_ids_are_located_by_line(self):
        error = _problems([_paragraph("1 A", page=1), _paragraph("1 B", page=1)], _lines_mapping())

        assert error.problems == [
            Problem("duplicate_id", location=Location(page=1, line=2), other=Location(page=1, line=1))
        ]

    def test_line_rule_unmatched_counts_the_text_lines_examined(self):
        elements = [
            _paragraph("Foo\nbar\n\n"),
            _list_item("baz"),
            _heading("1 Heading"),
            _table([["1 cell"], ["2 cell"]]),
        ]
        assert _problems(elements, _lines_mapping()).problems == [
            Problem("line_rule_unmatched", selector="document.lines", total=3)
        ]

    def test_a_document_without_text_reports_zero_lines_examined(self):
        assert _problems([_heading("Chapter")], _lines_mapping()).problems == [
            Problem("line_rule_unmatched", selector="document.lines", total=0)
        ]

    def test_a_mapping_without_lines_never_reads_paragraphs(self):
        result = _apply([*_layout(), _paragraph("V1.1.3 not a node")])

        assert "V1.1.3" not in _text(result.roots)

    def test_max_cell_length_applies_to_the_joined_text_and_stops_before_joining(self):
        elements = [_paragraph("1 aaaa\nbbbb\ncccc")]  # 4 + 1 + 4 + 1 + 4 = 14

        assert _apply(elements, _lines_mapping(), _limits(max_cell_length=14)).roots
        with pytest.raises(DocumentLimitError) as raised:
            _apply(elements, _lines_mapping(), _limits(max_cell_length=13))
        assert (raised.value.setting, raised.value.limit) == ("max_cell_length", 13)

    def test_max_cell_length_applies_to_a_title_group(self):
        mapping = _lines_mapping(lines={"match": r"(?P<id>\d+) (?P<title>.+)"})

        with pytest.raises(DocumentLimitError):
            _apply([_paragraph("1 " + "t" * 11)], mapping, _limits(max_cell_length=10))

    def test_max_id_length_and_node_count_apply_to_line_nodes(self):
        with pytest.raises(DocumentLimitError) as raised:
            _apply([_paragraph("123456 x")], _lines_mapping(), _limits(max_id_length=5))
        assert raised.value.setting == "max_id_length"
        with pytest.raises(DocumentLimitError) as raised:
            _apply([_paragraph("1 a\n2 b\n3 c")], _lines_mapping(), _limits(max_structured_nodes=2))
        assert raised.value.setting == "max_structured_nodes"


def _drop_mapping(base: dict = ASVS, **drop: list[str]) -> Mapping:
    return _mapping(base, document={"drop": drop})


class TestDropSections:
    def test_the_worked_case_removes_four_elements_and_keeps_the_next_matched_heading(self):
        elements = [
            _heading("V1 Encoding"),
            _heading("V1.1 Architecture"),
            _asvs_table(["1.1.1", "Verify x.", "1"], page=2),
            _heading("Appendix A Notes", page=3),
            _paragraph("Some notes.", page=3),
            _paragraph("More notes.", page=4),
            _asvs_table(["9.9.9", "Dropped", "1"], page=4),
            _heading("V2 Other", page=5),
        ]

        result = _apply(elements, _drop_mapping(sections=["Appendix .*"]))

        assert result.dropped == [
            {
                "type": "section",
                "page": 3,
                "reason": (
                    "section matched document.drop.sections[0]; 4 layout elements removed, its heading included"
                ),
                "cause": "declared_drop",
            }
        ]
        assert _tree(result.roots) == [("V1", [("V1.1", [("V1.1.1", [])])]), ("V2", [])]

    def test_a_removed_table_is_still_counted_in_locations(self):
        elements = [
            _heading("V1 Encoding"),
            _heading("V1.1 Architecture"),
            _heading("Appendix A", page=2),
            _asvs_table(["9.9.9", "Dropped", "1"], page=2),
            _heading("V1.2 Other", page=3),
            _asvs_table(["1.2.1", "Verify.", "1"], page=3),
        ]

        result = _apply(elements, _drop_mapping(sections=["Appendix .*"]))

        read = [node for root in result.roots for node in (root, *root.children)]
        assert [node.location for node in read] == ["page 1, heading 1", "page 1, heading 2", "page 3, heading 4"]
        assert result.roots[0].children[1].children[0].location == "page 3, table 2, row 1"

    def test_with_headings_absent_the_range_ends_at_the_next_heading_of_any_kind(self):
        elements = [
            _paragraph("1 First"),
            _heading("Appendix A"),
            _paragraph("2 Dropped"),
            _heading("Other chapter"),
            _paragraph("3 Third"),
        ]

        result = _apply(elements, _drop_mapping(LINES, sections=["Appendix .*"]))

        assert _tree(result.roots) == [("1", []), ("3", [])]
        assert [entry["reason"] for entry in result.dropped] == [
            "section matched document.drop.sections[0]; 2 layout elements removed, its heading included"
        ]

    def test_heading_levels_are_ignored(self):
        elements = [
            _heading("V1 Encoding"),
            _heading("V1.1 Architecture"),
            _heading("Appendix A", page=2),
            {**_heading("Deeper heading", page=2), "level": 3},
            {**_heading("Shallower heading", page=2), "level": 0},
            _paragraph("text", page=2),
            _heading("V1.2 Next", page=3),
            _asvs_table(["1.2.1", "Verify.", "1"], page=3),
        ]

        result = _apply(elements, _drop_mapping(sections=["Appendix .*"]))

        assert [entry["reason"] for entry in result.dropped] == [
            "section matched document.drop.sections[0]; 4 layout elements removed, its heading included"
        ]
        assert _tree(result.roots) == [("V1", [("V1.1", []), ("V1.2", [("V1.2.1", [])])])]

    def test_a_range_ends_at_another_drop_heading_and_at_the_end_of_the_document(self):
        elements = [
            _heading("V1 Encoding"),
            _heading("V1.1 Architecture"),
            _asvs_table(["1.1.1", "Verify.", "1"]),
            _heading("Appendix A", page=2),
            _paragraph("a", page=2),
            _heading("Glossary", page=3),
            _paragraph("b", page=3),
            _paragraph("c", page=3),
        ]

        result = _apply(elements, _drop_mapping(sections=["Appendix .*", "Glossary"]))

        assert [(e["page"], e["reason"]) for e in result.dropped] == [
            (2, "section matched document.drop.sections[0]; 2 layout elements removed, its heading included"),
            (3, "section matched document.drop.sections[1]; 3 layout elements removed, its heading included"),
        ]

    def test_text_lines_of_a_removed_section_are_neither_read_nor_reported(self):
        elements = [
            _paragraph("1 First"),
            _heading("Appendix A"),
            _paragraph("2 Dropped\nPage 4 of 9"),
            _heading("Chapter"),
            _paragraph("3 Third"),
        ]

        result = _apply(elements, _drop_mapping(LINES, sections=["Appendix .*"], print_artifacts=[r"Page \d+ of \d+"]))

        assert _tree(result.roots) == [("1", []), ("3", [])]
        assert [entry["type"] for entry in result.dropped] == ["section"]

    def test_a_section_ends_the_text_of_an_open_line_node(self):
        elements = [_paragraph("1 First"), _heading("Appendix A"), _paragraph("dropped"), _heading("Next")]

        result = _apply(elements, _drop_mapping(LINES, sections=["Appendix .*"]))

        assert _text(result.roots) == {"1": "First"}

    def test_the_heading_is_matched_after_folding(self):
        mapping = _drop_mapping(sections=["Appendix A"])
        elements = [
            _heading("V1 E"),
            _heading("V1.1 A"),
            _asvs_table(["1.1.1", "x", "1"]),
            _heading("  Appendix\u00a0 A "),
            _paragraph("x"),
        ]

        assert [e["type"] for e in _apply(elements, mapping).dropped] == ["section"]

    def test_a_pattern_is_a_full_match(self):
        mapping = _drop_mapping(sections=["Appendix"])
        elements = [_heading("V1 E"), _heading("Appendix A"), _heading("V1.1 A"), _asvs_table(["1.1.1", "x", "1"])]

        assert _apply(elements, mapping).dropped == []

    def test_rules_that_match_nothing_raise_no_problem(self):
        mapping = _drop_mapping(sections=["Appendix .*"], print_artifacts=[r"Page \d+ of \d+"])

        result = _apply(_layout(), mapping)

        assert result.dropped == []
        assert _tree(result.roots) == [("V1", [("V1.1", [("V1.1.1", []), ("V1.1.2", [])])])]


class TestDropPrintArtifacts:
    def test_a_matching_line_is_removed_with_a_furniture_entry_and_others_are_kept(self):
        elements = [_paragraph("1 First\nPage 2 of 9\nsecond line\nPage two", page=2)]

        result = _apply(elements, _drop_mapping(LINES, print_artifacts=[r"Page \d+ of \d+"]))

        assert _text(result.roots) == {"1": "First second line Page two"}
        assert result.dropped == [
            {
                "type": "furniture",
                "page": 2,
                "reason": "line matched document.drop.print_artifacts[0]; removed",
                "cause": "declared_drop",
            }
        ]

    def test_the_first_matching_rule_is_named_and_each_line_gets_an_entry(self):
        elements = [_list_item("Page 1 of 9", page=1), _paragraph("Draft\n1 A\nPage 2 of 9", page=2)]

        result = _apply(elements, _drop_mapping(LINES, print_artifacts=["Draft", r"Page \d+ of \d+", "Page.*"]))

        assert [(e["page"], e["reason"]) for e in result.dropped] == [
            (1, "line matched document.drop.print_artifacts[1]; removed"),
            (2, "line matched document.drop.print_artifacts[0]; removed"),
            (2, "line matched document.drop.print_artifacts[1]; removed"),
        ]
        assert _text(result.roots) == {"1": "A"}

    def test_a_removed_line_does_not_end_the_text_of_a_node_and_is_not_examined(self):
        elements = [_paragraph("1 First"), _paragraph("Page 2 of 9"), _paragraph("tail")]

        result = _apply(elements, _drop_mapping(LINES, print_artifacts=[r"Page \d+ of \d+"]))

        assert _text(result.roots) == {"1": "First tail"}
        assert result.roots[0].location == "page 1, line 1"

    def test_a_line_of_a_heading_is_removed_before_the_heading_is_matched(self):
        elements = [
            _heading("V1 Encoding\nPage 2 of 9"),
            _heading("V1.1 Architecture"),
            _asvs_table(["1.1.1", "Verify.", "1"]),
        ]

        result = _apply(elements, _drop_mapping(print_artifacts=[r"Page \d+ of \d+"]))

        assert _tree(result.roots) == [("V1", [("V1.1", [("V1.1.1", [])])])]
        assert len(result.dropped) == 1

    def test_a_heading_that_is_only_an_artifact_is_removed_but_still_counted(self):
        elements = [
            _heading("Page 2 of 9"),
            _heading("V1 Encoding"),
            _heading("V1.1 Architecture"),
            _asvs_table(["1.1.1", "Verify.", "1"]),
        ]

        result = _apply(elements, _drop_mapping(print_artifacts=[r"Page \d+ of \d+"]))

        assert result.roots[0].location == "page 1, heading 2"

    def test_a_heading_is_matched_without_its_artifact_lines_even_without_the_whitespace_fold(self):
        mapping = _mapping(
            ASVS,
            document={"text_folds": [], "drop": {"sections": ["Appendix .*"], "print_artifacts": [r"Page \d+ of \d+"]}},
        )
        elements = [
            _heading("V1 Encoding"),
            _heading("V1.1 Architecture"),
            _heading("Appendix A\nPage 4 of 9", page=2),
            _paragraph("text", page=2),
            _heading("V1.2 Other\nPage 5 of 9", page=3),
            _asvs_table(["1.2.1", "Verify.", "1"], page=3),
        ]

        result = _apply(elements, mapping)

        assert _tree(result.roots) == [("V1", [("V1.1", []), ("V1.2", [("V1.2.1", [])])])]
        assert [(e["type"], e["page"]) for e in result.dropped] == [("section", 2), ("furniture", 3)]

    def test_a_heading_left_blank_by_artifacts_does_not_end_a_removed_section(self):
        elements = [
            _paragraph("1 First"),
            _heading("Appendix A"),
            _heading("Page 5 of 9"),
            _paragraph("2 Dropped"),
        ]

        result = _apply(elements, _drop_mapping(LINES, sections=["Appendix .*"], print_artifacts=[r"Page \d+ of \d+"]))

        assert _text(result.roots) == {"1": "First"}
        assert [e["type"] for e in result.dropped] == ["section"]

    def test_the_line_is_matched_after_folding(self):
        elements = [_paragraph("1 First\n Page\u00a0 2  of 9 ")]

        result = _apply(elements, _drop_mapping(LINES, print_artifacts=[r"Page \d+ of \d+"]))

        assert _text(result.roots) == {"1": "First"}

    def test_a_pattern_is_a_full_match_of_the_line(self):
        elements = [_paragraph("1 First\nPage 2 of 9 and more")]

        result = _apply(elements, _drop_mapping(LINES, print_artifacts=[r"Page \d+ of \d+"]))

        assert result.dropped == []
        assert _text(result.roots) == {"1": "First Page 2 of 9 and more"}

    def test_blank_lines_never_match_a_pattern_that_matches_the_empty_string(self):
        result = _apply([_paragraph("1 First\n\nnext")], _drop_mapping(LINES, print_artifacts=[r"\s*"]))

        assert result.dropped == []
        assert _text(result.roots) == {"1": "First next"}


class TestNoDocumentTextLeaves:
    def test_sentinel_never_reaches_problems_dropped_reasons_or_logs(self, caplog):
        caplog.set_level(logging.DEBUG)
        dropping = [
            _heading(f"V1 Encoding {SENTINEL}"),
            _heading(f"V1.1 Architecture {SENTINEL}"),
            _paragraph(f"{SENTINEL}\n{SENTINEL}"),
            _table([[*ASVS_HEADER, SENTINEL], [SENTINEL, SENTINEL, SENTINEL, SENTINEL]]),
            _asvs_table(["1.1.1", SENTINEL, SENTINEL], [SENTINEL, SENTINEL, SENTINEL], ["1.1.2", "", SENTINEL]),
        ]
        result = _apply(dropping)
        assert len(result.dropped) == 3
        assert all(SENTINEL not in entry["reason"] for entry in result.dropped)
        removing = [*dropping, _heading(f"V1.2 Validation {SENTINEL}"), _asvs_table([SENTINEL, SENTINEL, SENTINEL])]
        result = _apply(removing, _mapping(group_levels=2))
        assert [entry["type"] for entry in result.dropped[3:]] == ["row", "heading"]
        assert all(SENTINEL not in entry["reason"] for entry in result.dropped)

        failing = [
            _heading(f"V1 {SENTINEL}"),
            _heading(f"V1 {SENTINEL}"),
            _heading(f"Intro {SENTINEL}"),
            _paragraph(f"{SENTINEL}\n{SENTINEL}"),
            _table([[SENTINEL], [SENTINEL]]),
            _asvs_table([SENTINEL, SENTINEL, SENTINEL], ["1.2.1", SENTINEL, SENTINEL]),
        ]
        error = _problems(failing, _mapping(group_levels=2))
        assert error.count >= 3
        assert SENTINEL not in repr(error.problems)
        assert SENTINEL not in str(error)
        assert SENTINEL not in caplog.text

        with pytest.raises(DocumentLimitError) as raised:
            _apply(
                [_heading("V1 E"), _heading("V1.1 A"), _asvs_table(["1.1.1", f"x{SENTINEL}", "1"])],
                limits=_limits(max_cell_length=len(SENTINEL)),
            )
        assert raised.value.setting == "max_cell_length"
        assert SENTINEL not in str(raised.value)
        assert SENTINEL not in caplog.text

    def test_sentinel_never_reaches_line_or_drop_output(self, caplog):
        caplog.set_level(logging.DEBUG)
        drops = {"sections": ["Appendix .*"], "print_artifacts": [r"Page \d+ .*"]}
        elements = [
            _paragraph(f"1 {SENTINEL}\nPage 2 {SENTINEL}\n{SENTINEL}"),
            _heading(f"Appendix {SENTINEL}"),
            _paragraph(f"2 {SENTINEL}"),
            _heading(f"Other {SENTINEL}"),
            _paragraph(f"3 {SENTINEL}\nPage 3 {SENTINEL}"),
        ]
        result = _apply(elements, _drop_mapping(LINES, **drops))
        assert [entry["type"] for entry in result.dropped] == ["furniture", "section", "furniture"]
        assert all(SENTINEL not in entry["reason"] for entry in result.dropped)

        error = _problems([_paragraph(f"{SENTINEL}\n{SENTINEL}")], _drop_mapping(LINES, **drops))
        assert error.problems == [Problem("line_rule_unmatched", selector="document.lines", total=2)]
        assert SENTINEL not in repr(error.problems) + str(error) + caplog.text

        idless = _lines_mapping(lines={"match": r"(?P<id>\d+)(?: (?P<text>.+))?"})
        result = _apply([_paragraph(f"{SENTINEL}\n1 a"), _paragraph("2")], idless)
        assert [e["type"] for e in result.dropped] == ["paragraph"]
        assert result.rows_dropped
        assert all(SENTINEL not in entry["reason"] for entry in result.dropped)

        error = _problems([_paragraph(f"1 {SENTINEL}"), _paragraph(f"1 {SENTINEL}")], _lines_mapping())
        assert SENTINEL not in repr(error.problems) + str(error) + caplog.text

        with pytest.raises(DocumentLimitError) as raised:
            _apply([_paragraph(f"1 {SENTINEL}\n{SENTINEL}")], _lines_mapping(), _limits(max_cell_length=len(SENTINEL)))
        assert SENTINEL not in str(raised.value) + caplog.text
