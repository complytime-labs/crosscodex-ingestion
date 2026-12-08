"""The fallback structurer keeps every element's text in a control or reports it as `outside_structure`."""

import json
import random
import re
from typing import Any

import pytest

from crosscodex_ingestion.dropped import Cause
from crosscodex_ingestion.fallback import (
    adapt_layout,
    outside_structure_entries,
    structure_layout,
    tier_pattern,
    to_tree,
)
from crosscodex_ingestion.structured import emit_elements
from tests.unit.fallback_golden import PATTERN_BODY_DEPARTURES, load_case


def element(
    element_id: str,
    kind: str,
    content: str,
    *,
    level: int | None = None,
    parent: str | None = None,
    page: int | None = None,
) -> dict[str, Any]:
    return {
        "element_id": element_id,
        "type": kind,
        "content": content,
        "page": page,
        "level": level,
        "parent_id": parent,
        "style": {},
    }


def paragraphs(*texts: str) -> list[dict[str, Any]]:
    return [element(f"e-{n:03d}", "paragraph", text) for n, text in enumerate(texts, start=1)]


class TestPatternTierKeepsTheBody:
    def test_a_numbered_line_and_the_paragraph_after_it_are_one_control(self):
        items = tier_pattern(
            adapt_layout(
                paragraphs(
                    "1. Account Management",
                    "Manage accounts with care.",
                    "2. Access Enforcement",
                    "Enforce access.",
                    "3. Audit Events",
                    "Log events.",
                )
            )
        )

        assert items is not None
        assert [(i.id, i.title, i.text) for i in items] == [
            ("1.", "Account Management", "Manage accounts with care."),
            ("2.", "Access Enforcement", "Enforce access."),
            ("3.", "Audit Events", "Log events."),
        ]

    def test_a_body_spans_every_line_up_to_the_next_numbered_line(self):
        items = tier_pattern(
            adapt_layout(
                [
                    *paragraphs("1. One\nfirst\nsecond", "third", "2. Two", "3. Three\nlast", ""),
                    element("e-9", "list_item", "4. Four"),
                ]
            )
        )

        assert items is not None
        assert [(i.id, i.title, i.text) for i in items] == [
            ("1.", "One", "first\nsecond\n\nthird"),
            ("2.", "", "2. Two"),
            ("3.", "Three", "last"),
            ("4.", "", "4. Four"),
        ]

    def test_a_control_without_a_body_keeps_the_line_as_its_text_and_no_title(self):
        items = tier_pattern(adapt_layout(paragraphs("1.1 First", "1.2 Second", "2.1 Third")))

        assert items is not None
        assert [(i.id, i.title, i.text) for i in items] == [
            ("1.1", "", "1.1 First"),
            ("1.2", "", "1.2 Second"),
            ("2.1", "", "2.1 Third"),
        ]

    def test_a_body_that_is_long_enough_decomposes_into_clauses(self):
        words = " ".join(f"w{n}" for n in range(40))
        elements = paragraphs("1. Scope", f"(a) first {words}\n(b) second {words}", "2. Two", "3. Three")

        items, method, outside = structure_layout(elements)

        assert (method, outside) == ("pattern", [])
        assert [i.id for i in items] == ["1..a", "1..b", "2.", "3."]
        assert {i.title for i in items[:2]} == {"Scope"}

    def test_each_departure_from_the_go_golden_is_a_real_difference(self):
        for case, departures in PATTERN_BODY_DEPARTURES.items():
            golden = {g["ID"]: (g["Title"], g["Text"]) for g in load_case(case)[1]["items"]}
            assert set(departures) <= set(golden)
            assert all(departures[id_] != golden[id_] for id_ in departures), case


class TestWhatIsOutsideTheStructure:
    def test_lines_before_the_first_numbered_line_are_outside(self):
        elements = paragraphs("Preface", "1. One", "2. Two", "3. Three")

        _, method, outside = structure_layout(elements)

        assert (method, outside) == ("pattern", [0])

    def test_an_element_that_starts_before_the_first_numbered_line_is_outside_even_when_it_holds_one(self):
        elements = paragraphs("Intro\n1. One", "2. Two", "3. Three")

        _, _, outside = structure_layout(elements)

        assert outside == [0]

    def test_text_before_the_first_heading_is_outside(self):
        elements = [
            element("e-001", "paragraph", "Preface text"),
            element("e-002", "heading", "Scope", level=1),
            element("e-003", "paragraph", "Body", parent="e-002"),
        ]

        items, method, outside = structure_layout(elements)

        assert (method, [i.id for i in items], outside) == ("heading", ["sec-1"], [0])

    def test_a_heading_that_repeats_is_skipped_with_the_text_under_it(self):
        elements = [element("e-001", "heading", "Real", level=1), element("e-002", "paragraph", "Kept", parent="e-001")]
        for n in range(4):
            elements += [
                element(f"h-{n}", "heading", "Running header", level=1),
                element(f"p-{n}", "paragraph", f"Furniture {n}", parent=f"h-{n}"),
            ]

        items, _, outside = structure_layout(elements)

        assert [i.id for i in items] == ["sec-1"]
        assert outside == list(range(2, 10))

    def test_the_table_tier_reports_the_text_around_the_tables(self):
        table = "| id | text |\n|---|---|\n| R-1 | a |\n| R-2 | b |\n| R-3 | c |"
        elements = [
            element("e-001", "paragraph", "Preface"),
            element("e-002", "table", table),
            element("e-003", "table", "| id |\n|---|"),
            element("e-004", "paragraph", "Afterword"),
        ]

        items, method, outside = structure_layout(elements)

        assert (method, [i.id for i in items], outside) == ("table", ["R-1", "R-2", "R-3"], [0, 2, 3])

    def test_blank_elements_are_not_reported(self):
        _, _, outside = structure_layout(paragraphs(" \u00a0", "1. One", "2. Two", "3. Three"))

        assert outside == []

    def test_a_clause_of_a_decomposed_control_still_holds_its_elements(self):
        words = " ".join(f"w{n}" for n in range(40))
        elements = [
            element("e-001", "heading", "Scope", level=1),
            element("e-002", "paragraph", f"(a) one {words}\n(b) two {words}", parent="e-001"),
        ]

        items, _, outside = structure_layout(elements)

        assert len(items) == 2
        assert outside == []


class TestOutsideStructureEntries:
    def test_each_element_is_one_entry_of_its_type_and_page(self):
        elements = [
            element("e-001", "heading", "H", level=1, page=3),
            element("e-002", "table", "| a |\n|---|", page=4),
            element("e-003", "list_item", "- x", page=None),
            element("e-004", "paragraph", "p", page=7),
        ]

        entries = outside_structure_entries(elements, [0, 1, 2, 3], "heading")

        assert [(e["type"], e["page"], e["cause"]) for e in entries] == [
            ("heading", 3, "outside_structure"),
            ("table", 4, "outside_structure"),
            ("paragraph", None, "outside_structure"),
            ("paragraph", 7, "outside_structure"),
        ]
        assert Cause.OUTSIDE_STRUCTURE.value == "outside_structure"

    @pytest.mark.parametrize("method", ["heading", "table", "pattern"])
    def test_the_reason_is_a_fixed_printable_ascii_sentence_without_document_text(self, method):
        canary = "CANARY-TEXT"
        entries = outside_structure_entries([element("e-001", "paragraph", canary, page=1)], [0], method)

        reason = entries[0]["reason"]
        assert canary not in reason
        assert re.fullmatch(r"[\x20-\x7e]{1,256}", reason)
        assert reason.endswith("not part of any control")

    def test_no_element_outside_gives_no_entry(self):
        assert outside_structure_entries(paragraphs("x"), [], "pattern") == []


class _Layout:
    """Builds a layout whose every element has a unique page and a unique bracketed marker in its text."""

    def __init__(self) -> None:
        self.elements: list[dict[str, Any]] = []

    def add(self, kind: str, text: str, **fields: Any) -> str:
        n = len(self.elements)
        element_id = f"e-{n:03d}"
        self.elements.append(element(element_id, kind, text.replace("@", f"[{n}]"), page=n + 1, **fields))
        return element_id


def _heading_document(rng: random.Random) -> list[dict[str, Any]]:
    layout = _Layout()
    for _ in range(rng.randint(0, 2)):
        layout.add("paragraph", "Preface @")
    for _ in range(rng.randint(1, 4)):
        heading = layout.add("heading", "Topic @", level=1)
        for _ in range(rng.randint(0, 2)):
            layout.add("paragraph", "Body @", parent=heading)
    # A title that repeats more than 3 times is skipped, with the text under it; it carries no marker.
    for _ in range(4):
        heading = layout.add("heading", "Running header", level=1)
        if rng.random() < 0.5:
            layout.add("paragraph", "Footer @", parent=heading)
    return layout.elements


def _pattern_document(rng: random.Random) -> list[dict[str, Any]]:
    layout = _Layout()
    for _ in range(rng.randint(0, 3)):
        layout.add("paragraph", "Preface @")
    for number in range(1, rng.randint(3, 6) + 1):
        layout.add("paragraph", f"{number}. Title @")
        for _ in range(rng.randint(0, 3)):
            layout.add(rng.choice(["paragraph", "list_item"]), "Body @")
    return layout.elements


def _table_document(rng: random.Random) -> list[dict[str, Any]]:
    layout = _Layout()
    for _ in range(rng.randint(1, 3)):
        layout.add("paragraph", "Prose @")
        n = len(layout.elements)
        rows = "\n".join(f"| R-{n}-{r} | cell [{n}x{r}] |" for r in range(rng.randint(1, 3)))
        layout.add("table", f"| id | text |\n|---|---|\n{rows}")
    return layout.elements


GENERATORS = {"heading": _heading_document, "pattern": _pattern_document, "table": _table_document}


class TestNothingIsLostSilently:
    """Property: every non-empty layout element is in some output element, or has an `outside_structure` entry."""

    @pytest.mark.parametrize("seed", range(40))
    @pytest.mark.parametrize("shape", sorted(GENERATORS))
    def test_every_element_is_kept_or_reported(self, shape, seed):
        elements = GENERATORS[shape](random.Random(seed))  # noqa: S311 (a reproducible test layout, not a secret)

        items, method, outside = structure_layout(elements)

        assert method == shape
        output = json.dumps(emit_elements(to_tree(items)))
        entries = outside_structure_entries(elements, outside, method)
        reported_pages = [entry["page"] for entry in entries]
        for index, source in enumerate(elements):
            marker = re.search(r"\[\d+(?:x\d+)?\]", source["content"])
            if marker is None:  # a repeated heading carries no marker; it must be reported
                assert index in outside
                continue
            kept = marker.group(0) in output
            reported = source["page"] in reported_pages
            assert kept != reported, f"element {index} ({source['content']!r}): kept={kept} reported={reported}"
