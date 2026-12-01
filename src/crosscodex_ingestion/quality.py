"""Structure signals measured from extracted elements.

`measure_structure` is a pure function over the element dicts produced by the
extractor (keys: element_id, type, content, page, level, parent_id, style).

Counts:
- heading_count: elements of type "heading".
- table_count: elements of type "table".
- max_heading_depth: highest heading `level`; 0 when there are no headings.
- unparented_count: non-heading elements whose `parent_id` is None.
- fragment_count: paragraph/list_item elements whose stripped content is at
  most FRAGMENT_MAX_CHARS characters (e.g. stray "(a)" or "12" list markers).
- table_rejoin_count: page breaks across which table parts were rejoined: per
  table element, the distinct pages in its `row_pages` (page of each grid row;
  None entries ignored) minus one, floored at 0, summed.
- warnings: fixed-order list of warning codes: "no_headings"
  (NO_HEADINGS_MIN_ELEMENTS or more elements, zero headings), then
  "table_rejoined" (table_rejoin_count above 0).
"""

from typing import Any

NO_HEADINGS_MIN_ELEMENTS = 50
NO_HEADINGS_WARNING = "no_headings"
TABLE_REJOINED_WARNING = "table_rejoined"
FRAGMENT_MAX_CHARS = 4


def measure_structure(elements: list[dict[str, Any]]) -> dict[str, Any]:
    """Return structure counts and warnings for a list of extracted elements."""
    heading_count = 0
    table_count = 0
    max_heading_depth = 0
    unparented_count = 0
    fragment_count = 0
    table_rejoin_count = 0

    for element in elements:
        kind = element["type"]
        if kind == "heading":
            heading_count += 1
            max_heading_depth = max(max_heading_depth, element["level"] or 0)
            continue
        if kind == "table":
            table_count += 1
            pages = {page for page in element.get("row_pages") or [] if page is not None}
            table_rejoin_count += max(len(pages) - 1, 0)
        elif len(element["content"].strip()) <= FRAGMENT_MAX_CHARS:
            fragment_count += 1
        if element["parent_id"] is None:
            unparented_count += 1

    warnings: list[str] = []
    if len(elements) >= NO_HEADINGS_MIN_ELEMENTS and heading_count == 0:
        warnings.append(NO_HEADINGS_WARNING)
    if table_rejoin_count > 0:
        warnings.append(TABLE_REJOINED_WARNING)

    return {
        "heading_count": heading_count,
        "table_count": table_count,
        "max_heading_depth": max_heading_depth,
        "unparented_count": unparented_count,
        "fragment_count": fragment_count,
        "table_rejoin_count": table_rejoin_count,
        "warnings": warnings,
    }
