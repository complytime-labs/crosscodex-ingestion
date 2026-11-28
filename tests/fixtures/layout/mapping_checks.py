"""Checks of a document mapping's output against its publisher oracle (spec U4 comparison rules, #42).

Used by the end-to-end specs (committed excerpts over gRPC) and the acceptance spec (full documents); the unit
specs on captured layouts share `oracle_text`. An oracle is what `capture/make_oracle.py` derives from the publisher's
machine-readable release; the pinned exceptions are in `mapping_expectations`, and each check uses only the share
of them whose IDs the oracle holds, so an excerpt is checked against its own part of the full-document lists.

Comparison rules: both sides get the mapping's declared folds; the oracle side also loses Markdown backslash
escapes; a pinned value is the PDF side's exact text after the mapping's folds, compared without any further fold.

Each check returns failures, one line per differing ID or value, so the acceptance run can record them; a spec
asserts the list is empty.
"""

import re
from dataclasses import dataclass, field
from typing import Any

from tests.fixtures.layout.mapping_expectations import (
    ASVS_LEVEL_EXCEPTIONS,
    ASVS_LOST_IDS,
    ASVS_TEXT_EXCEPTIONS,
    NIST53B_BASELINE_EXCEPTIONS,
    NIST53B_LOST_IDS,
    NIST53B_TITLE_EXCEPTIONS,
)

from crosscodex_ingestion.document_mapping import fold
from crosscodex_ingestion.mapping import Mapping

# Markdown backslash escapes in publisher text (the ASVS JSON writes `Sec-Fetch-\*`).
MD_ESCAPE = re.compile(r"\\([!-/:-@\[-`{-~])")
NIST53B_BASELINES = ["privacy_baseline", "low", "moderate", "high"]


def oracle_text(text: str | None, mapping: Mapping) -> str | None:
    """*text* from an oracle under the comparison rules; a blank value is None, as a blank cell sets nothing."""
    if text is None:
        return None
    return fold(MD_ESCAPE.sub(r"\1", text), mapping.document["document"].get("text_folds", [])) or None


@dataclass(frozen=True)
class OutputNode:
    """A node of a stored output: an element with an ID, and the ID of the node it sits under."""

    parent: str | None
    role: str
    title: str | None
    text: str | None
    properties: dict[str, str] = field(default_factory=dict)


def output_nodes(elements: list[dict[str, Any]]) -> dict[str, OutputNode]:
    """Every node of a stored output by ID, in document order (a heading's own text paragraph has no ID)."""
    ids = {element["element_id"]: element["id"] for element in elements}
    return {
        element["id"]: OutputNode(
            parent=ids[element["parent_id"]] if element["parent_id"] else None,
            role=element["role"],
            title=element["title"],
            text=element["text"],
            properties=element["properties"],
        )
        for element in elements
        if element["id"] is not None
    }


def mapping_row_entries(dropped: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The `row` entries of `metadata.dropped` written by a mapping's table rule (they name `document.tables[t]`).

    The extractor's own `row` entries (repeated header rows) do not.
    """
    return [
        entry
        for entry in dropped
        if entry["type"] == "row" and "document.tables[" in entry["reason"] and entry["reason"].endswith("; not read")
    ]


def _id_set_failures(found: set[str], expected: set[str]) -> list[str]:
    missing, extra = sorted(expected - found), sorted(found - expected)
    return [f"missing IDs: {', '.join(missing)}"] * bool(missing) + [f"extra IDs: {', '.join(extra)}"] * bool(extra)


def _value_failures(what: str, actual: dict[str, Any], expected: dict[str, Any]) -> list[str]:
    return [
        f"{node_id} {what}: expected {expected[node_id]!r}, got {actual[node_id]!r}"
        for node_id in expected
        if actual[node_id] != expected[node_id]
    ]


def asvs_failures(nodes: dict[str, OutputNode], oracle: dict[str, Any], mapping: Mapping) -> list[str]:
    """ASVS criteria 1 to 4 (spec U4): IDs, parents, groups and their titles, levels, texts.

    *oracle* is `make_oracle.asvs_nodes` output: a group has a `title`, a requirement a `text` and a `level`.
    """
    failures = _id_set_failures(set(nodes), set(oracle) - ASVS_LOST_IDS)
    common = [i for i in oracle if i in nodes]
    groups = [i for i in common if "title" in oracle[i]]
    requirements = [i for i in common if "text" in oracle[i]]
    failures += _value_failures(
        "parent", {i: nodes[i].parent for i in common}, {i: oracle[i]["parent"] for i in common}
    )
    failures += _value_failures(
        "role",
        {i: nodes[i].role for i in common},
        {i: "group" if "title" in oracle[i] else "control" for i in common},
    )
    failures += _value_failures(
        "title", {i: nodes[i].title for i in groups}, {i: oracle_text(oracle[i]["title"], mapping) for i in groups}
    )
    failures += _value_failures(
        "level",
        {i: nodes[i].properties.get("level") for i in requirements},
        {i: ASVS_LEVEL_EXCEPTIONS.get(i, oracle[i]["level"]) for i in requirements},
    )
    failures += _value_failures(
        "text",
        {i: nodes[i].text for i in requirements},
        {i: ASVS_TEXT_EXCEPTIONS.get(i, oracle_text(oracle[i]["text"], mapping)) for i in requirements},
    )
    return failures


def nist53b_failures(
    nodes: dict[str, OutputNode], oracle: dict[str, Any], mapping: Mapping, families: int
) -> list[str]:
    """SP 800-53B criteria 1 to 3 (spec U4) on the controls, with *families* family groups expected.

    *oracle* is `make_oracle.sp800_53b` output. The family groups are the mapping's headings, which the xlsx lacks;
    every other node is a control the xlsx lists.
    """
    groups = {i for i, node in nodes.items() if node.role == "group"}
    controls = {i: node for i, node in nodes.items() if i not in groups}
    failures = _id_set_failures(set(controls), set(oracle) - NIST53B_LOST_IDS)
    if len(groups) != families:
        failures.append(f"expected {families} family groups, got {len(groups)}: {', '.join(sorted(groups))}")
    failures += [f"{i} parent: a family group sits under {nodes[i].parent!r}" for i in groups if nodes[i].parent]
    failures += [f"{i} role: expected 'control', got {n.role!r}" for i, n in controls.items() if n.role != "control"]
    prefixes: dict[str, set[str]] = {group: set() for group in groups}
    for node_id, node in controls.items():
        if "(" in node_id:
            if node.parent != node_id.partition("(")[0]:
                failures.append(f"{node_id} parent: expected its base control, got {node.parent!r}")
        elif node.parent in prefixes:
            prefixes[node.parent].add(node_id.split("-", 1)[0])
        else:
            failures.append(f"{node_id} parent: expected a family group, got {node.parent!r}")
    failures += [f"{g}: its controls have ID prefixes {sorted(p)}" for g, p in prefixes.items() if len(p) != 1]
    owners: dict[str, set[str]] = {}
    for group, group_prefixes in prefixes.items():
        for prefix in group_prefixes:
            owners.setdefault(prefix, set()).add(group)
    failures += [f"ID prefix {p} is split over family groups {sorted(g)}" for p, g in owners.items() if len(g) > 1]

    common = [i for i in oracle if i in controls]
    titled = [i for i in common if i not in NIST53B_TITLE_EXCEPTIONS]
    failures += _value_failures(
        "title (case-insensitive)",
        {i: controls[i].title and controls[i].title.casefold() for i in titled},
        {i: (oracle_text(oracle[i]["title"], mapping) or "").casefold() for i in titled},
    )
    pinned = [i for i in common if i in NIST53B_TITLE_EXCEPTIONS]
    failures += _value_failures(
        "title", {i: controls[i].title for i in pinned}, {i: NIST53B_TITLE_EXCEPTIONS[i] for i in pinned}
    )
    failures += _value_failures(
        "baselines",
        {i: {p: controls[i].properties.get(p) for p in NIST53B_BASELINES} for i in common},
        {
            i: {
                **{p: oracle_text(oracle[i][p], mapping) for p in NIST53B_BASELINES},
                **NIST53B_BASELINE_EXCEPTIONS.get(i, {}),
            }
            for i in common
        },
    )
    return failures
