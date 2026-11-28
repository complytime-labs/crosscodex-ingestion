"""Write a layout case's oracle.json from the publisher's machine-readable release.

Usage:
    python make_oracle.py asvs-parents <release.json> <oracle.json> <shortcode> [<shortcode> ...]
    python make_oracle.py asvs <release.json> <oracle.json> <shortcode> [<shortcode> ...]
    python make_oracle.py sp800-53b <baselines.xlsx> <oracle.json> <family> [<family> ...]

asvs-parents: <release.json> is an ASVS JSON release (Requirements -> chapter Items -> section Items ->
requirements). Each <shortcode> names a section (for example V10.4), which selects all of its requirements, or a
single requirement (for example V10.3.4). The oracle maps each selected requirement's Shortcode to its section's
Shortcode.

asvs: each <shortcode> names a chapter (for example V3), which selects it, its sections and their requirements,
or a section, which selects it and its requirements. The oracle maps each selected node's Shortcode to
`{"parent": ..., "title": Name}` for a chapter or section (a chapter's parent is null) and to
`{"parent": ..., "text": Description, "level": str(L)}` for a requirement.

sp800-53b: <baselines.xlsx> is NIST's sp800-53b-control-baselines.xlsx (sheet "SP 800-53B": Control
Identifier, Control (or Control Enhancement) Name, Withdrawn, then the privacy, low, moderate and high
baselines). Each <family> is an ID prefix (for example PL), which selects every row whose identifier starts
with it and "-". The oracle maps each identifier to `{"title", "privacy_baseline", "low", "moderate", "high"}`.
An enhancement's title is its name after the first "|" (the xlsx prefixes the base control's name), stripped.
A withdrawn row's four baselines are its withdrawal text, which the PDF prints in all four cells; otherwise a
blank cell is null. Values are otherwise the xlsx's own text; the specs apply the mapping's folds.

The oracle lists nodes in release order, so the output is the same whatever order the arguments are given in.
A shortcode or family the release does not hold fails the run.
"""

import argparse
import json
from pathlib import Path
from typing import Any

import openpyxl

BASELINES = ["privacy_baseline", "low", "moderate", "high"]
NIST_SHEET = "SP 800-53B"


def asvs_parents(release: dict[str, Any], wanted: set[str]) -> tuple[dict[str, Any], set[str]]:
    oracle: dict[str, Any] = {}
    known: set[str] = set()
    for chapter in release["Requirements"]:
        for section in chapter["Items"]:
            known.add(section["Shortcode"])
            for requirement in section["Items"]:
                known.add(requirement["Shortcode"])
                if section["Shortcode"] in wanted or requirement["Shortcode"] in wanted:
                    oracle[requirement["Shortcode"]] = section["Shortcode"]
    return oracle, known


def asvs_nodes(release: dict[str, Any], wanted: set[str]) -> tuple[dict[str, Any], set[str]]:
    oracle: dict[str, Any] = {}
    known: set[str] = set()
    for chapter in release["Requirements"]:
        known.add(chapter["Shortcode"])
        chapter_wanted = chapter["Shortcode"] in wanted
        if chapter_wanted:
            oracle[chapter["Shortcode"]] = {"parent": None, "title": chapter["Name"]}
        for section in chapter["Items"]:
            known.add(section["Shortcode"])
            if not (chapter_wanted or section["Shortcode"] in wanted):
                continue
            oracle[section["Shortcode"]] = {"parent": chapter["Shortcode"], "title": section["Name"]}
            for requirement in section["Items"]:
                oracle[requirement["Shortcode"]] = {
                    "parent": section["Shortcode"],
                    "text": requirement["Description"],
                    "level": str(requirement["L"]),
                }
    return oracle, known


def sp800_53b(path: Path, wanted: set[str]) -> tuple[dict[str, Any], set[str]]:
    oracle: dict[str, Any] = {}
    known: set[str] = set()
    workbook = openpyxl.load_workbook(path, read_only=True)
    try:
        rows = workbook[NIST_SHEET].iter_rows(min_row=2, values_only=True)
        for _, identifier, name, withdrawn, *baselines in rows:
            if not identifier:
                continue
            family = identifier.split("-", 1)[0]
            known.add(family)
            if family not in wanted:
                continue
            title = name.split("|", 1)[1].strip() if "(" in identifier and "|" in name else name
            values = [withdrawn] * len(BASELINES) if withdrawn else baselines[: len(BASELINES)]
            oracle[identifier] = {"title": title, **dict(zip(BASELINES, values, strict=True))}
    finally:
        workbook.close()
    return oracle, known


def main() -> None:
    parser = argparse.ArgumentParser(description="Write a layout case's oracle.json.")
    parser.add_argument("mode", choices=["asvs-parents", "asvs", "sp800-53b"])
    parser.add_argument("release", type=Path, help="the ASVS release JSON or the SP 800-53B baselines xlsx")
    parser.add_argument("oracle", type=Path, help="the oracle.json to write")
    parser.add_argument("selectors", nargs="+", help="ASVS shortcodes or SP 800-53B families")
    args = parser.parse_args()
    wanted = set(args.selectors)
    if args.mode == "sp800-53b":
        oracle, known = sp800_53b(args.release, wanted)
    else:
        release = json.loads(args.release.read_text(encoding="utf-8"))
        oracle, known = (asvs_parents if args.mode == "asvs-parents" else asvs_nodes)(release, wanted)
    unknown = sorted(wanted - known)
    if unknown:
        parser.exit(1, f"the release holds no {', '.join(unknown)}\n")
    args.oracle.write_text(json.dumps(oracle, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
