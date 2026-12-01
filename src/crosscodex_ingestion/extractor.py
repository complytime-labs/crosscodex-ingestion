"""
Document extractor — converts Docling output to structured elements.

Extraction strategy (two-stage):

  Primary — _parse_docling_document():
    Iterates the DoclingDocument object using typed DocItemLabel elements.
    PAGE_HEADER/PAGE_FOOTER items are skipped. SECTION_HEADER items drive
    hierarchy via level (1-100). PDF headings, which Docling leaves all at
    level 1, get levels from their section numbering (heading_levels.py).
    Each element records the page it starts on,
    and the first TITLE item becomes the document title in metadata.
    Blank headings and tables that can't be exported are not emitted;
    each is recorded in metadata["dropped"] with its page, its cause and the reason.

  Fallback — _parse_markdown() cascade (runs when primary finds no elements):
    Used for .txt files, scanned PDFs, and documents where Docling emits no
    SECTION_HEADER elements. Tiers in order:
      1. Markdown headings: ## markers
      2. Repeating-pattern detection: scan first tokens for recurring prefix
      3. Paragraph splitting: final fallback (blank-line split)
"""

import re
from dataclasses import dataclass
from typing import Any

from crosscodex_ingestion.dropped import Cause, dropped_entry
from crosscodex_ingestion.heading_levels import infer_heading_levels
from crosscodex_ingestion.layout_repair import find_furniture, plan_rejoins, render_chain, table_cells

# Reasons of the `dropped` entries this module records. Integers and a bounded class name only, never document text.
_MARGIN_TEXT_REASON = (
    "text repeated in the page margin on {pages} pages; removed as an unlabelled running header or footer"
)
_EMPTY_HEADING_ATTACHED_REASON = "heading has no text; its content is attached to the heading above"
_EMPTY_HEADING_TOP_LEVEL_REASON = "heading has no text; its content stays at the top level"
_REPEATED_HEADER_REASON = (
    "repeated header row of a table continued from page {tail_page}; removed when the parts were rejoined"
)
_TABLE_EXPORT_FAILED_NAMED_REASON = "table could not be exported to Markdown ({exception_name})"
_TABLE_EXPORT_FAILED_REASON = "table could not be exported to Markdown"
_TABLE_EMPTY_REASON = "table exported no content"
_SHORT_PARAGRAPH_REASON = "paragraph has fewer than 5 words"

# An exception class name safe to put in a reason: a plain identifier, short enough for the reason bound.
_EXCEPTION_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")

# Markdown heading pattern
_HEADING_PATTERN = re.compile(r"^(#{1,6})\s+(.+)$")

# Candidate section-numbering patterns for auto-detection (Tier 3).
# Each tuple: (regex_str, label). The regex must have exactly one capture group
# that extracts the section identifier.
_CANDIDATE_PATTERNS = [
    (r"^([A-Z]\d+)\.", "letter-number-dot"),  # B26. A5. C12.
    (r"^(\d+\.\d+)", "dotted-number"),  # 4.1  10.3
    (r"^((?:Art|Article)\.\s*\d+)", "article"),  # Art. 5  Article. 12
    (r"^((?:Section|SECTION)\s+\d+)", "section"),  # Section 3
    (r"^((?:Rule|RULE)\s+[\d\-]+)", "rule"),  # Rule 3-101
    (r"^(§\s*\d+[\.\d]*)", "section-sign"),  # §4.1  §302
    (r"^(\([a-z]+\))", "paren-letter"),  # (a) (b) (iv)
    (r"^(\(\d+\))", "paren-number"),  # (1) (2)
    (r"^([ivxIVX]+)\.\s+(?=\S)", "roman-lower"),  # i. ii. iii.
    (r"^([a-z])\.\s+(?=\S)", "letter-lower"),  # a. b. c.
    (r"^([A-Z])\.\s+(?=\S)", "letter-upper"),  # A. B. C.
    (r"^(\d{1,4})\.\s+(?=\S)", "plain-number"),  # 24. Title  1. Item
]

# Minimum distinct section IDs a candidate pattern must match to be accepted.
_MIN_PATTERN_MATCHES = 3

# Maximum allowed heading repeats before filtering as spurious (page artifacts)
_MAX_HEADING_REPEATS = 3


@dataclass
class ExtractionResult:
    """Result of document extraction."""

    elements: list[dict]
    metadata: dict


class DocumentExtractor:
    """Extracts structured elements from Docling documents or markdown text."""

    def __init__(self) -> None:
        self.elements: list[dict] = []
        self.dropped: list[dict] = []
        self.title: str | None = None
        self._element_counter = 0

    def _next_element_id(self) -> str:
        """Generate the next sequential element ID."""
        self._element_counter += 1
        return f"e-{self._element_counter:03d}"

    @staticmethod
    def _page_of(item: Any) -> int | None:
        """Return the page an item starts on, or None when Docling recorded no provenance."""
        prov = getattr(item, "prov", None)
        return int(prov[0].page_no) if prov else None

    def _clean_text(self, text: str) -> str:
        """Clean text: remove HTML comments, collapse whitespace."""
        # Strip HTML comments
        text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
        # Remove hyphenation across line breaks
        text = re.sub(r"(\w+)-\n(\w+)", r"\1\2", text)
        # Collapse multiple spaces/tabs to single space (preserve newlines)
        return re.sub(r"[ \t]+", " ", text)

    def _parse_docling_document(self, doc: Any, format_hint: str) -> None:
        """Primary extraction: process DoclingDocument using typed elements.

        Uses DocItemLabel types to classify content. PAGE_HEADER and PAGE_FOOTER
        elements are skipped. SectionHeaderItem.level drives hierarchy.

        Unlike the markdown fallback, repeated headings are kept: Docling already
        labels running page headers as PAGE_HEADER, and real documents repeat
        section headings on purpose (NIST SP 800-171r3 has a DISCUSSION and a
        REFERENCES section under each of its 98 requirements). Dropping them
        merged informative discussion into the normative text above it.

        Docling's PDF pipeline sets every SECTION_HEADER to level 1. When a PDF's headings are all
        level 1, their levels are inferred from section numbering instead (see heading_levels).
        """
        try:
            from docling_core.types.doc import DocItemLabel
        except ImportError:
            # Docling not installed — this is fine for unit tests
            # Try to use the mock instead
            DocItemLabel = type(  # type: ignore[misc,assignment]
                "DocItemLabel",
                (),
                {
                    "SECTION_HEADER": "section_header",
                    "TEXT": "text",
                    "PARAGRAPH": "paragraph",
                    "LIST_ITEM": "list_item",
                    "TABLE": "table",
                    "PAGE_HEADER": "page_header",
                    "PAGE_FOOTER": "page_footer",
                    "PICTURE": "picture",
                    "CHART": "chart",
                    "FORMULA": "formula",
                    "TITLE": "title",
                    "DOCUMENT_INDEX": "document_index",
                    "EMPTY_VALUE": "empty_value",
                    "GRADING_SCALE": "grading_scale",
                    "HANDWRITTEN_TEXT": "handwritten_text",
                    "FORM": "form",
                    "KEY_VALUE_REGION": "key_value_region",
                    "CHECKBOX_SELECTED": "checkbox_selected",
                    "CHECKBOX_UNSELECTED": "checkbox_unselected",
                },
            )

        # Labels explicitly skipped
        SKIP_LABELS = {
            DocItemLabel.PAGE_HEADER,
            DocItemLabel.PAGE_FOOTER,
            DocItemLabel.PICTURE,
            DocItemLabel.CHART,
            DocItemLabel.FORMULA,
            DocItemLabel.TITLE,
            DocItemLabel.DOCUMENT_INDEX,
            DocItemLabel.EMPTY_VALUE,
            DocItemLabel.GRADING_SCALE,
            DocItemLabel.HANDWRITTEN_TEXT,
            DocItemLabel.FORM,
            DocItemLabel.KEY_VALUE_REGION,
            DocItemLabel.CHECKBOX_SELECTED,
            DocItemLabel.CHECKBOX_UNSELECTED,
        }
        HEADING_LABELS = {DocItemLabel.SECTION_HEADER}
        TEXT_LABELS = {
            DocItemLabel.TEXT,
            DocItemLabel.PARAGRAPH,
            DocItemLabel.LIST_ITEM,
        }

        # Levels of the non-blank headings, keyed by item; inferred from numbering for flat PDFs.
        headings = [
            item
            for item, _depth in doc.iterate_items()
            if getattr(item, "label", None) in HEADING_LABELS and getattr(item, "text", "").strip()
        ]
        heading_levels = [getattr(item, "level", 1) for item in headings]
        if format_hint == "pdf" and set(heading_levels) == {1}:
            heading_levels = infer_heading_levels([item.text for item in headings])
        level_of = {id(item): level for item, level in zip(headings, heading_levels, strict=True)}

        # Unlabelled running headers and footers (PDF only; other formats have no pages).
        furniture = find_furniture(doc) if format_hint == "pdf" else {}
        # Tables continued on the next page: each chain is emitted at its first part, later parts emit nothing.
        chains = plan_rejoins(doc, furniture, format_hint)
        continued = {part.self_ref for chain in chains.values() for part in chain.parts[1:]}

        # Build elements from typed items
        current_heading_id = None  # The current heading element ID (for text content parent)
        heading_stack: list[tuple] = []  # (level, element_id)

        for item, _depth in doc.iterate_items():
            label = getattr(item, "label", None)
            if label == DocItemLabel.TITLE and self.title is None:
                self.title = getattr(item, "text", "").strip() or None
            if label is None or label in SKIP_LABELS:
                continue

            if furniture and item.self_ref in furniture:
                self.dropped.append(
                    dropped_entry(
                        "furniture",
                        self._page_of(item),
                        Cause.PAGE_FURNITURE,
                        _MARGIN_TEXT_REASON.format(pages=furniture[item.self_ref]),
                    )
                )
                continue

            if label in HEADING_LABELS:
                title = getattr(item, "text", "").strip()
                if not title:
                    # Leaving the heading stack untouched attaches what follows to the heading above.
                    self.dropped.append(
                        dropped_entry(
                            "heading",
                            self._page_of(item),
                            Cause.EMPTY,
                            _EMPTY_HEADING_ATTACHED_REASON if current_heading_id else _EMPTY_HEADING_TOP_LEVEL_REASON,
                        )
                    )
                    continue
                level = level_of[id(item)]
                element_id = self._next_element_id()

                # Update heading stack
                while heading_stack and heading_stack[-1][0] >= level:
                    heading_stack.pop()
                parent_id = heading_stack[-1][1] if heading_stack else None
                heading_stack.append((level, element_id))

                # Track current heading for text content
                current_heading_id = element_id

                self.elements.append(
                    {
                        "element_id": element_id,
                        "type": "heading",
                        "content": title,
                        "page": self._page_of(item),
                        "level": level,
                        "parent_id": parent_id,
                        "style": {},
                    }
                )

            elif label in TEXT_LABELS:
                text = getattr(item, "text", "").strip()
                if text:
                    element_id = self._next_element_id()
                    elem_type = "list_item" if label == DocItemLabel.LIST_ITEM else "paragraph"
                    self.elements.append(
                        {
                            "element_id": element_id,
                            "type": elem_type,
                            "content": text,
                            "page": self._page_of(item),
                            "level": None,
                            "parent_id": current_heading_id,
                            "style": {},
                        }
                    )

            elif label == DocItemLabel.TABLE:
                if continued and item.self_ref in continued:
                    continue
                chain = chains.get(item.self_ref) if chains else None
                if chain is not None:
                    self.elements.append(
                        {
                            "element_id": self._next_element_id(),
                            "type": "table",
                            "content": render_chain(chain, doc),
                            "page": self._page_of(item),
                            "level": None,
                            "parent_id": current_heading_id,
                            "style": {},
                            "cells": chain.cells,
                            "header_rows": chain.header_rows,
                            "row_pages": chain.row_pages,
                        }
                    )
                    self.dropped.extend(
                        dropped_entry(
                            "row",
                            page,
                            Cause.REJOIN_HEADER,
                            _REPEATED_HEADER_REASON.format(tail_page=tail_page),
                        )
                        for page, tail_page in chain.removed_header_pages
                    )
                    continue
                try:
                    table_md = item.export_to_markdown(doc=doc).strip()
                    cells = table_cells(item, doc)
                except Exception as exc:
                    # Only the exception type: its message may quote document text.
                    # It is kept only when it is a plain, short identifier: a class name is not bounded or ASCII-only.
                    name = type(exc).__name__
                    reason = (
                        _TABLE_EXPORT_FAILED_NAMED_REASON.format(exception_name=name)
                        if _EXCEPTION_NAME.fullmatch(name)
                        else _TABLE_EXPORT_FAILED_REASON
                    )
                    self.dropped.append(dropped_entry("table", self._page_of(item), Cause.EXPORT_FAILED, reason))
                    continue
                if not table_md:
                    self.dropped.append(
                        dropped_entry("table", self._page_of(item), Cause.EXPORT_FAILED, _TABLE_EMPTY_REASON)
                    )
                    continue
                element_id = self._next_element_id()
                page = self._page_of(item)
                self.elements.append(
                    {
                        "element_id": element_id,
                        "type": "table",
                        "content": table_md,
                        "page": page,
                        "level": None,
                        "parent_id": current_heading_id,
                        "style": {},
                        "cells": cells.cells,
                        "header_rows": cells.header_rows,
                        "row_pages": [page] * len(cells.cells),
                    }
                )

    def _parse_markdown(self, text: str) -> None:
        """Fallback extraction: parse markdown text using detection cascade.

        1. Markdown headings (## markers)
        2. Repeating-pattern auto-detection
        3. Paragraph splitting fallback
        """
        # Tier 1: markdown headings
        self._parse_headings(text)

        # Strip markdown heading markers for pattern detection
        stripped = re.sub(r"^#+\s*", "", text, flags=re.MULTILINE)

        # Tier 2: repeating-pattern auto-detection
        if not self.elements:
            detected = self._detect_section_pattern(stripped)
            if detected:
                self._parse_with_pattern(stripped, detected)

        # Tier 3: paragraph splitting fallback
        if not self.elements:
            self._parse_paragraphs(stripped)

    def _parse_headings(self, text: str) -> None:
        """Parse markdown heading markers (# H1, ## H2, etc.).

        Maintains heading stack for parent-child relationships. Headings that
        appear >= _MAX_HEADING_REPEATS times are filtered as page artifacts.
        """
        lines = text.split("\n")

        # Pre-scan: identify spurious heading titles
        heading_title_counts: dict = {}
        for line in lines:
            m = _HEADING_PATTERN.match(line.strip())
            if m:
                t = m.group(2).strip()
                heading_title_counts[t] = heading_title_counts.get(t, 0) + 1
        spurious_titles = {t for t, c in heading_title_counts.items() if c >= _MAX_HEADING_REPEATS}

        current_heading_id = None  # Current heading for text content parent
        heading_stack: list[tuple[int, str]] = []  # (level, element_id)
        preamble: list[str] = []  # Text before the first heading; emitted once a heading exists

        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue

            match = _HEADING_PATTERN.match(stripped)
            if match:
                title = match.group(2).strip()
                if title in spurious_titles:
                    continue  # page artifact

                for preamble_line in preamble:
                    self.elements.append(
                        {
                            "element_id": self._next_element_id(),
                            "type": "paragraph",
                            "content": preamble_line,
                            "page": None,
                            "level": None,
                            "parent_id": None,
                            "style": {},
                        }
                    )
                preamble.clear()

                level = len(match.group(1))  # number of # chars
                element_id = self._next_element_id()

                # Update heading stack
                while heading_stack and heading_stack[-1][0] >= level:
                    heading_stack.pop()
                parent_id = heading_stack[-1][1] if heading_stack else None
                heading_stack.append((level, element_id))

                # Track current heading for text content
                current_heading_id = element_id

                self.elements.append(
                    {
                        "element_id": element_id,
                        "type": "heading",
                        "content": title,
                        "page": None,
                        "level": level,
                        "parent_id": parent_id,
                        "style": {},
                    }
                )
            elif current_heading_id:
                # Content under current heading
                element_id = self._next_element_id()
                self.elements.append(
                    {
                        "element_id": element_id,
                        "type": "paragraph",
                        "content": stripped,
                        "page": None,
                        "level": None,
                        "parent_id": current_heading_id,
                        "style": {},
                    }
                )
            else:
                preamble.append(stripped)

    def _detect_section_pattern(self, text: str) -> re.Pattern | None:
        """Auto-detect repeating section numbering pattern.

        Returns compiled regex with one capture group, or None.
        """
        first_lines = self._extract_first_lines(text)

        for pattern_str, _label in _CANDIDATE_PATTERNS:
            pat = re.compile(pattern_str, re.IGNORECASE)
            if len(self._count_pattern_matches(pat, first_lines)) >= _MIN_PATTERN_MATCHES:
                return pat

        return None

    def _parse_with_pattern(self, text: str, pattern: re.Pattern) -> None:  # type: ignore[type-arg]
        """Parse using a detected regex pattern.

        Content after the section identifier on the matched line is preserved.
        """
        lines = text.split("\n")
        current_id = None
        current_title = None
        current_text: list[str] = []

        for raw_line in lines:
            line = raw_line.strip()
            if not line:
                continue

            match = pattern.match(line)
            if match:
                # Save previous section
                if current_id:
                    content = "\n".join(current_text)
                    element_id = self._next_element_id()
                    self.elements.append(
                        {
                            "element_id": element_id,
                            "type": "heading",
                            "content": current_title or current_id,
                            "page": None,
                            "level": 1,
                            "parent_id": None,
                            "style": {},
                        }
                    )
                    if content:
                        para_id = self._next_element_id()
                        self.elements.append(
                            {
                                "element_id": para_id,
                                "type": "paragraph",
                                "content": content,
                                "page": None,
                                "level": None,
                                "parent_id": element_id,
                                "style": {},
                            }
                        )

                current_id = match.group(1).strip()
                current_text = []
                # Preserve text after section identifier
                remainder = line[match.end() :].strip()
                current_title = remainder or current_id
                if remainder:
                    current_text.append(remainder)
            elif current_id:
                current_text.append(line)
            else:
                # Text before the first section is kept as top-level paragraphs.
                self.elements.append(
                    {
                        "element_id": self._next_element_id(),
                        "type": "paragraph",
                        "content": line,
                        "page": None,
                        "level": None,
                        "parent_id": None,
                        "style": {},
                    }
                )

        # Save final section
        if current_id:
            content = "\n".join(current_text)
            element_id = self._next_element_id()
            self.elements.append(
                {
                    "element_id": element_id,
                    "type": "heading",
                    "content": current_title or current_id,
                    "page": None,
                    "level": 1,
                    "parent_id": None,
                    "style": {},
                }
            )
            if content:
                para_id = self._next_element_id()
                self.elements.append(
                    {
                        "element_id": para_id,
                        "type": "paragraph",
                        "content": content,
                        "page": None,
                        "level": None,
                        "parent_id": element_id,
                        "style": {},
                    }
                )

    def _parse_paragraphs(self, text: str) -> None:
        """Fallback: split on blank lines, each paragraph becomes an element."""
        raw = re.split(r"\n\s*\n", text)

        # Merge list continuations
        merged: list[str] = []
        for raw_chunk in raw:
            chunk = raw_chunk.strip()
            if not chunk:
                continue
            if merged and re.search(r"[\-:;]\s*$", merged[-1]) and re.match(r"\s*[-*+]|\s*\d+[.)]\s", chunk):
                merged[-1] = merged[-1] + "\n" + chunk
            else:
                merged.append(chunk)

        for para in merged:
            if len(para.split()) < 5:
                self.dropped.append(dropped_entry("paragraph", None, Cause.TOO_SHORT, _SHORT_PARAGRAPH_REASON))
                continue
            element_id = self._next_element_id()
            self.elements.append(
                {
                    "element_id": element_id,
                    "type": "paragraph",
                    "content": para,
                    "page": None,
                    "level": None,
                    "parent_id": None,
                    "style": {},
                }
            )

    @staticmethod
    def _extract_first_lines(text: str) -> list:
        """Split on blank lines and return each paragraph's first line."""
        first_lines = []
        for block in re.split(r"\n\s*\n", text):
            paragraph = block.strip()
            if paragraph:
                first_lines.append(paragraph.split("\n")[0].strip())
        return first_lines

    @staticmethod
    def _count_pattern_matches(pat: re.Pattern, first_lines: list) -> set:
        """Return set of distinct captured IDs from matching pattern."""
        matched_ids = set()
        for line in first_lines:
            m = pat.match(line)
            if m:
                matched_ids.add(m.group(1))
        return matched_ids


def extract_elements(
    doc: Any,
    markdown: str | None,
    format_hint: str,
) -> ExtractionResult:
    """Extract structured elements from Docling document or markdown text.

    Parameters
    ----------
    doc : DoclingDocument or None
        Docling document object (if available).
    markdown : str or None
        Markdown text for the fallback. None exports it from *doc*, and only if the fallback runs.
    format_hint : str
        Format hint (e.g., 'pdf', 'html', 'txt').

    Returns
    -------
    ExtractionResult
        Elements and metadata.
    """
    extractor = DocumentExtractor()

    # Primary: typed Docling document traversal
    if doc is not None:
        extractor._parse_docling_document(doc, format_hint)

    # Fallback: markdown pattern cascade
    if not extractor.elements:
        if markdown is None:
            # Exported only here: Docling renders tables in it with the serializer the typed pass
            # uses, so one unexportable table would otherwise fail a conversion the typed pass
            # handles. That table can't appear in this Markdown either, so the typed pass's drops
            # still describe the output and are kept.
            markdown = doc.export_to_markdown() if doc is not None else ""
        extractor._parse_markdown(extractor._clean_text(markdown))

    # Build metadata
    metadata = {
        "element_count": len(extractor.elements),
        "detected_format": format_hint,
        # Docling reports 0 pages for unpaginated formats (HTML, DOCX).
        "page_count": (doc.num_pages() or None) if doc is not None else None,
        "title": extractor.title,
        "dropped": extractor.dropped,
    }

    return ExtractionResult(elements=extractor.elements, metadata=metadata)
