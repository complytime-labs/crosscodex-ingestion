"""
Document mappings — the repaired layout elements of a PDF, DOCX, HTML or TXT document read into a tree.

Runs in the Docling worker after extract_elements (so after layout repair), in place of the fallback.
apply_mapping walks the layout elements in document order:

  1. Every string it reads (heading text, cell text, text lines) first passes through the mapping's
     text folds (fold), and every pattern is an RE2 full match. A string that cannot be encoded as UTF-8
     (a lone surrogate) matches nothing.
  2. A heading matching a `drop.sections` pattern is removed with everything after it (one `section`
     dropped entry), up to the next heading that matches `headings.match` or a `drop.sections` pattern,
     or up to the next heading of any kind when `headings` is absent. A text line of a heading,
     paragraph or list item matching a `drop.print_artifacts` pattern is removed (one `furniture` entry).
  3. A heading matching `headings.match` becomes a node. A layout table is tried against each
     `tables` entry in order; the first whose header guards hold claims it, and each of its body rows
     becomes a node, or a `row` dropped entry when it cannot be read.
  4. In paragraphs and list items, a line matching `lines.match` starts a node; its text is the `text`
     group plus the non-matching lines after it, up to the next matching line, heading or table.
  5. Parents come from `parent` (`id_prefix`, optionally `otherwise: nearest_heading`, or
     `nearest_heading`); then the tree checks and the fail-closed rules run.

Problems are collected over the whole walk and raised together as DocumentMappingError. They are
codes with integers and mapping paths only, as are the `dropped` reasons: no document text and no
IDs leave this module, so a sandbox compromised by a hostile document cannot put document text in a
client message, log line or audit record (spec R6). The parent process renders the messages. A
structured limit is fatal at once (DocumentLimitError).
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from crosscodex_ingestion.dropped import Cause, dropped_entry
from crosscodex_ingestion.fallback import go_fields, go_trim_space
from crosscodex_ingestion.structured import MAX_DEPTH, MAX_LISTED_PROBLEMS, StructuredLimits, TreeNode

# Reasons of the `dropped` entries this module records. Integers only, never document text. `_ON_PAGE` fills
# the `{where}` of a template when the page is known.
_ON_PAGE = " on page {page}"
_SECTION_DROPPED_REASON = (
    "section matched document.drop.sections[{rule}]; {elements} layout elements removed, its heading included"
)
_ARTIFACT_LINE_REASON = "line matched document.drop.print_artifacts[{rule}]; removed"
_LINE_UNREADABLE_REASON = "line {line}{where} matches document.lines but has no title or text; not read"
_TABLE_WIDTH_REASON = (
    "table matches the headers of document.tables[{shape}] but has {width} columns, not {expected}; "
    "its rows were not read"
)
_ROW_ID_MISMATCH_REASON = (
    "row {row} of table {table} does not match the ID pattern of document.tables[{shape}]; not read"
)
_ROW_REPEATS_HEADER_REASON = (
    "row {row} of table {table} repeats the ID column header of document.tables[{shape}]; removed as a header row"
)
_ROW_EMPTY_REASON = "row {row} of table {table} has no title or text under document.tables[{shape}]; not read"
_GROUP_EMPTIED_REASON = "group at heading {heading}{where} has no readable rows; not emitted"

_QUOTES = str.maketrans(
    dict.fromkeys(map(chr, (0x2018, 0x2019, 0x201A, 0x201B, 0x2032)), "'")
    | dict.fromkeys(map(chr, (0x201C, 0x201D, 0x201E, 0x201F, 0x2033)), '"')
)
_DASHES = str.maketrans(dict.fromkeys(map(chr, (*range(0x2010, 0x2016), 0x2212)), "-"))


def fold(text: str, folds: Sequence[str]) -> str:
    """Apply the declared *folds* to *text*, always in the order quotes, dashes, whitespace."""
    if "quotes" in folds:
        text = text.translate(_QUOTES)
    if "dashes" in folds:
        text = text.translate(_DASHES)
    if "whitespace" in folds:
        text = " ".join(go_fields(text))
    return text


def _fullmatch(pattern: Any, text: str) -> Any:
    """*pattern*'s full match of *text*, or None; a string RE2 cannot encode as UTF-8 matches nothing."""
    try:
        return pattern.fullmatch(text)
    except UnicodeEncodeError:
        return None


@dataclass(frozen=True)
class Location:
    """Where a node came from: its page, and its layout heading, its layout table and body row, or its text line.

    `heading` and `table` count all layout headings and tables of the document from 1, in document
    order (removed ones included); `row` counts a table's body rows from 1; `line` counts the
    document's non-blank text lines of paragraphs and list items from 1, after removals, in document
    order. `page` is None where the layout records none.
    """

    page: int | None
    heading: int | None = None
    table: int | None = None
    row: int | None = None
    line: int | None = None

    def __str__(self) -> str:
        parts = [] if self.page is None else [f"page {self.page}"]
        if self.heading is not None:
            parts.append(f"heading {self.heading}")
        if self.table is not None:
            parts.append(f"table {self.table}")
        if self.row is not None:
            parts.append(f"row {self.row}")
        if self.line is not None:
            parts.append(f"line {self.line}")
        return ", ".join(parts)


@dataclass(frozen=True)
class Problem:
    """One problem: a code from the spec's closed set, with a mapping selector and integer arguments only."""

    code: str
    selector: str | None = None
    location: Location | None = None
    other: Location | None = None  # the first occurrence, for duplicate_id
    total: int | None = None  # layout headings, tables or text lines, for the *_rule_unmatched problems


class DocumentMappingError(Exception):
    """The document does not fit the mapping.

    *problems* are the first MAX_LISTED_PROBLEMS, in document order; *count* is the total.
    """

    def __init__(self, problems: list[Problem], count: int) -> None:
        super().__init__(f"{count} document mapping problem{'' if count == 1 else 's'}")
        self.problems = problems
        self.count = count


class DocumentLimitError(Exception):
    """The document exceeds a structured limit.

    *setting* names it (max_structured_nodes, max_id_length or max_cell_length); *limit* is its value.
    """

    def __init__(self, setting: str, limit: int) -> None:
        super().__init__(f"the document exceeds {setting} ({limit})")
        self.setting = setting
        self.limit = limit


@dataclass
class MappingResult:
    """The tree's roots in document order, the `dropped` entries, and whether any row, line, table or group was lost."""

    roots: list[TreeNode]
    dropped: list[dict[str, Any]]
    rows_dropped: bool


@dataclass
class _Read:
    """A node as read, with what parents and problems need."""

    node: TreeNode
    location: Location
    position: int  # of its layout element, for document order
    is_heading: bool
    nearest_heading: TreeNode | None  # the nearest preceding heading node


@dataclass
class _OpenLine:
    """A `lines` node being read: its text is a list of parts until the next match, heading or table."""

    id: str
    title: str | None
    parts: list[str]
    length: int  # of the parts joined by single spaces
    position: int
    location: Location


class _Reader:
    def __init__(self, document: dict[str, Any], patterns: dict[str, Any], limits: StructuredLimits) -> None:
        self.document = document
        self.spec: dict[str, Any] = document["document"]
        self.folds: Sequence[str] = self.spec.get("text_folds", ())
        self.patterns = patterns
        self.limits = limits
        self.shapes: list[dict[str, Any]] = self.spec.get("tables", [])
        self.reads: list[_Read] = []
        self.dropped: list[dict[str, Any]] = []
        self.rows_dropped = False
        self.counted = 0  # nodes plus row entries, for max_structured_nodes
        self.headings = 0
        self.tables = 0
        self.examined = 0  # non-blank text lines of paragraphs and list items, for `lines`
        self.lines_read = 0
        self.open_line: _OpenLine | None = None
        drop = self.spec.get("drop", {})
        sections: list[str] = drop.get("sections", [])
        artifacts: list[str] = drop.get("print_artifacts", [])
        self.sections = [(i, self.patterns[f"document.drop.sections[{i}]"]) for i in range(len(sections))]
        self.artifacts = [(i, self.patterns[f"document.drop.print_artifacts[{i}]"]) for i in range(len(artifacts))]
        self.section: tuple[dict[str, Any], int] | None = None  # the open dropped range: its entry, its rule
        self.section_elements = 0
        self.last_heading: TreeNode | None = None
        # Heading nodes (by read index) whose range, up to the next heading node, had a row or line dropped unread.
        self.unreadable: set[int] = set()
        # The first table each entry claimed, with its element's position.
        self.claimed: list[tuple[int, Location] | None] = [None] * len(self.shapes)
        self.rows_read = [0] * len(self.shapes)
        self.problems: list[tuple[int, int, Problem]] = []  # (position, row, problem), for document order

    def problem(self, problem: Problem, position: int, row: int = 0) -> None:
        self.problems.append((position, row, problem))

    def count(self) -> None:
        self.counted += 1
        if self.counted > self.limits.max_structured_nodes:
            raise DocumentLimitError("max_structured_nodes", self.limits.max_structured_nodes)

    def value(self, value: str) -> str:
        """A folded title, text or property *value*, once checked against max_cell_length."""
        if len(value) > self.limits.max_cell_length:
            raise DocumentLimitError("max_cell_length", self.limits.max_cell_length)
        return value

    def add(self, read: _Read) -> None:
        if len(read.node.id) > self.limits.max_id_length:
            raise DocumentLimitError("max_id_length", self.limits.max_id_length)
        self.count()
        self.reads.append(read)

    def element(self, position: int, element: dict[str, Any]) -> None:
        """Read one layout element: count it, apply the drop rules, then read what is left."""
        kind = element["type"]
        if kind not in ("heading", "table", "paragraph", "list_item"):
            return
        if kind in ("heading", "table"):
            self.close_line()  # a heading or table ends the text of an open `lines` node
            if kind == "heading":
                self.headings += 1
            else:
                self.tables += 1
        if kind == "table":
            if not self.drops_with_section(kind, element, ""):
                self.table(position, element)
            return
        kept, removed = self.split_artifacts(element)
        # A heading is matched against `drop.sections` and `headings.match` as heading() sees it, artifact lines gone.
        content = "\n".join(kept)
        if self.drops_with_section(kind, element, fold(content, self.folds) if kind == "heading" else ""):
            return
        self.report_artifacts(element, removed)
        if kind == "heading":
            if go_trim_space(content):
                self.heading(position, {**element, "content": content})
        else:
            self.lines(position, element, kept)

    def drops_with_section(self, kind: str, element: dict[str, Any], text: str) -> bool:
        """Whether a `drop.sections` range removes *element*; opens and closes ranges at their headings.

        *text* is a heading's folded text, artifact lines removed; a heading left blank by that opens and ends
        no range.
        """
        if kind == "heading" and go_trim_space(text):
            rule = next((i for i, pattern in self.sections if _fullmatch(pattern, text) is not None), None)
            if rule is not None:
                self.close_section()
                entry = dropped_entry("section", element["page"], Cause.DECLARED_DROP, "")
                self.dropped.append(entry)
                self.section = (entry, rule)
                self.section_elements = 1
                return True
            heading_rule = self.patterns.get("document.headings.match")
            if heading_rule is None or _fullmatch(heading_rule, text) is not None:
                self.close_section()
        if self.section is None:
            return False
        self.section_elements += 1
        return True

    def close_section(self) -> None:
        if self.section is None:
            return
        entry, rule = self.section
        entry["reason"] = _SECTION_DROPPED_REASON.format(rule=rule, elements=self.section_elements)
        self.section = None

    def split_artifacts(self, element: dict[str, Any]) -> tuple[list[str], list[int]]:
        """The raw lines of *element* no `drop.print_artifacts` pattern removes, and the rule of each removed one."""
        lines: list[str] = element["content"].split("\n")
        kept: list[str] = []
        removed: list[int] = []
        for line in lines:
            text = fold(line, self.folds)
            rule = None
            if go_trim_space(text):
                rule = next((i for i, pattern in self.artifacts if _fullmatch(pattern, text) is not None), None)
            if rule is None:
                kept.append(line)
            else:
                removed.append(rule)
        return kept, removed

    def report_artifacts(self, element: dict[str, Any], removed: list[int]) -> None:
        for rule in removed:
            self.dropped.append(
                dropped_entry(
                    "furniture", element["page"], Cause.DECLARED_DROP, _ARTIFACT_LINE_REASON.format(rule=rule)
                )
            )

    def lines(self, position: int, element: dict[str, Any], kept: list[str]) -> None:
        pattern = self.patterns.get("document.lines.match")
        if pattern is None:
            return
        for raw in kept:
            text = fold(raw, self.folds)
            if not go_trim_space(text):
                continue
            self.examined += 1
            match = _fullmatch(pattern, text)
            groups = {} if match is None else match.groupdict()
            if groups.get("id") and go_trim_space(groups["id"]):
                self.close_line()
                title = groups.get("title")
                first = groups.get("text")
                self.open_line = _OpenLine(
                    groups["id"],
                    self.value(title) if title and go_trim_space(title) else None,
                    [],
                    0,
                    position,
                    Location(element["page"], line=self.examined),
                )
                text = first if first and go_trim_space(first) else ""
            if text and self.open_line is not None:
                self.append_part(self.open_line, text)

    def append_part(self, line: _OpenLine, part: str) -> None:
        """Add *part* to *line*'s text, checking max_cell_length on the joined length before anything is joined."""
        line.length += len(part) + (1 if line.parts else 0)
        if line.length > self.limits.max_cell_length:
            raise DocumentLimitError("max_cell_length", self.limits.max_cell_length)
        line.parts.append(part)

    def close_line(self) -> None:
        """End the open `lines` node, if any: a node, or a `paragraph` dropped entry when it has no title or text."""
        line, self.open_line = self.open_line, None
        if line is None:
            return
        if line.title is None and not line.parts:
            where = "" if line.location.page is None else _ON_PAGE.format(page=line.location.page)
            self.count()
            self.dropped.append(
                dropped_entry(
                    "paragraph",
                    line.location.page,
                    Cause.UNREADABLE,
                    _LINE_UNREADABLE_REASON.format(line=line.location.line, where=where),
                )
            )
            self.mark_unreadable()
            return
        node = TreeNode(
            str(line.location),
            len(self.reads),
            line.id,
            line.title,
            " ".join(line.parts) if line.parts else None,
            {},
            page=line.location.page,
        )
        self.add(_Read(node, line.location, line.position, False, self.last_heading))
        self.lines_read += 1

    def heading(self, position: int, element: dict[str, Any]) -> None:
        pattern = self.patterns.get("document.headings.match")
        if pattern is None:
            return
        match = _fullmatch(pattern, fold(element["content"], self.folds))
        if match is None:
            return
        node_id = match.group("id") or ""
        title = match.group("title") or ""
        if not go_trim_space(node_id) or not go_trim_space(title):
            return
        page = element["page"]
        location = Location(page, heading=self.headings)
        node = TreeNode(str(location), len(self.reads), node_id, self.value(title), None, {}, page=page)
        self.add(_Read(node, location, position, True, None))
        self.last_heading = node

    def table(self, position: int, element: dict[str, Any]) -> None:
        cells: list[list[str]] = element["cells"]
        header_rows: int = element["header_rows"]
        width = len(cells[0]) if cells else 0
        mismatched: int | None = None  # the first entry whose guards held but whose width differs
        for t, shape in enumerate(self.shapes):
            columns = shape["columns"]
            if not self.guards_hold(columns, cells, header_rows, width):
                continue
            if width != len(columns):
                if mismatched is None:
                    mismatched = t
                continue
            if self.claimed[t] is None:
                self.claimed[t] = (position, Location(element["page"], table=self.tables))
            id_column = next(c for c, column in enumerate(columns) if column.get("role") == "id")
            header_ids = {fold(cells[h][id_column], self.folds) for h in range(header_rows)}
            for r, row in enumerate(cells[header_rows:], start=1):
                self.row(position, element["row_pages"][header_rows + r - 1], t, id_column, r, row, header_ids)
            return
        if mismatched is not None:
            # Not mark_unreadable(): that would let prune remove a group whose only table was dropped,
            # turning a group_without_children failure into a success.
            self.rows_dropped = True
            self.dropped.append(
                dropped_entry(
                    "table",
                    element["page"],
                    Cause.UNREADABLE,
                    _TABLE_WIDTH_REASON.format(
                        shape=mismatched, width=width, expected=len(self.shapes[mismatched]["columns"])
                    ),
                    body_row_count=len(cells) - header_rows,
                )
            )

    def guards_hold(self, columns: list[dict[str, Any]], cells: list[list[str]], header_rows: int, width: int) -> bool:
        if header_rows == 0:
            return False
        for c, column in enumerate(columns):
            if "header" not in column and "header_contains" not in column:
                continue
            if c >= width:
                return False
            header = fold(" ".join(cells[h][c] for h in range(header_rows)), self.folds)
            if "header" in column and header != column["header"]:
                return False
            if "header_contains" in column and column["header_contains"] not in header:
                return False
        return True

    def row(
        self, position: int, page: int | None, t: int, id_column: int, r: int, row: list[str], header_ids: set[str]
    ) -> None:
        columns = self.shapes[t]["columns"]
        cell = fold(row[id_column], self.folds)
        pattern = self.patterns[f"document.tables[{t}].columns[{id_column}].pattern"]
        if not cell or _fullmatch(pattern, cell) is None:
            if cell and cell in header_ids:
                # A header row the converter did not flag as one. It holds no node, so it is reported
                # as a routine drop and does not set the rows-dropped warning.
                self.count()
                reason = _ROW_REPEATS_HEADER_REASON.format(row=r, table=self.tables, shape=t)
                self.dropped.append(dropped_entry("row", page, Cause.REJOIN_HEADER, reason))
                return
            self.drop_row(page, _ROW_ID_MISMATCH_REASON.format(row=r, table=self.tables, shape=t))
            return
        title: str | None = None
        text: str | None = None
        properties: dict[str, str] = {}
        for c, column in enumerate(columns):
            role = column.get("role")
            if role not in ("title", "text") and "property" not in column:
                continue
            value = self.value(fold(row[c], self.folds))
            if not go_trim_space(value):
                continue
            if role == "title":
                title = value
            elif role == "text":
                text = value
            else:
                properties[column["property"]] = value
        if title is None and text is None:
            self.drop_row(page, _ROW_EMPTY_REASON.format(row=r, table=self.tables, shape=t))
            return
        node_id = columns[id_column].get("prepend", "") + cell
        location = Location(page, table=self.tables, row=r)
        node = TreeNode(str(location), len(self.reads), node_id, title, text, properties, page=page)
        self.add(_Read(node, location, position, False, self.last_heading))
        self.rows_read[t] += 1

    def drop_row(self, page: int | None, reason: str) -> None:
        self.count()
        self.dropped.append(dropped_entry("row", page, Cause.UNREADABLE, reason))
        self.mark_unreadable()

    def mark_unreadable(self) -> None:
        """Record a row or line dropped unread, in the range of the nearest preceding heading node.

        A table dropped whole sets rows_dropped without this: its group must stay a problem, not be pruned.
        """
        self.rows_dropped = True
        if self.last_heading is not None:
            self.unreadable.add(self.last_heading.index)

    def prune(self, nodes: list[TreeNode], depth: int, group_levels: int, removed: list[_Read]) -> list[TreeNode]:
        """*nodes* without the groups left childless only by unreadable rows, which go to *removed*.

        A group is removed when it has no children and either its range had a row or line dropped unread or all its
        children were removed here (the cascade). Any other childless group stays, for the group_without_children
        problem.
        """
        kept: list[TreeNode] = []
        for node in nodes:
            if depth <= group_levels:
                had_children = bool(node.children)
                node.children = self.prune(node.children, depth + 1, group_levels, removed)
                if not node.children and (had_children or node.index in self.unreadable):
                    removed.append(self.reads[node.index])
                    continue
            kept.append(node)
        return kept

    def tree(self, end: int) -> list[TreeNode]:
        """Resolve parents, run the tree checks and fail-closed rules; return the roots.

        *end* is the position after the last element, where problems without a location are ordered.
        """
        by_id: dict[str, _Read] = {}
        for read in self.reads:
            first = by_id.get(read.node.id)
            if first is None:
                by_id[read.node.id] = read
            else:
                self.problem(Problem("duplicate_id", location=read.location, other=first.location), *_at(read))

        roots: list[TreeNode] = []
        id_prefix: dict[str, str] | None = self.spec["parent"].get("id_prefix")
        nested = False
        for read in self.reads:
            parent: TreeNode | None = None
            if id_prefix is not None:
                separator = id_prefix["separator"]
                if separator in read.node.id:
                    nested = True
                    parent_read = by_id.get(read.node.id.rpartition(separator)[0])
                    if parent_read is None:
                        self.problem(
                            Problem("missing_prefix_parent", selector="document.parent", location=read.location),
                            *_at(read),
                        )
                    else:
                        parent = parent_read.node
                elif id_prefix.get("otherwise") == "nearest_heading" and not read.is_heading:
                    parent = read.nearest_heading
            elif not read.is_heading:
                parent = read.nearest_heading
            (roots if parent is None else parent.children).append(read.node)

        for read in self.reads:
            if read.node.children and read.node.title is None:
                self.problem(Problem("parent_without_title", location=read.location), *_at(read))

        group_levels = int(self.document.get("group_levels", 0))
        removed: list[_Read] = []
        roots = self.prune(roots, 1, group_levels, removed)
        for read in sorted(removed, key=lambda read: read.node.index):
            page = read.location.page
            where = "" if page is None else _ON_PAGE.format(page=page)
            self.dropped.append(
                dropped_entry(
                    "heading",
                    page,
                    Cause.EMPTIED,
                    _GROUP_EMPTIED_REASON.format(heading=read.location.heading, where=where),
                )
            )
            self.rows_dropped = True
        stack = [(root, 1) for root in reversed(roots)]
        while stack:
            node, depth = stack.pop()
            read = self.reads[node.index]
            if depth <= group_levels:
                node.role = "group"
                if not node.children:
                    self.problem(Problem("group_without_children", location=read.location), *_at(read))
            if depth > MAX_DEPTH:
                self.problem(Problem("too_deep", location=read.location), *_at(read))
                continue
            stack.extend((child, depth + 1) for child in reversed(node.children))

        if "headings" in self.spec and not any(read.is_heading for read in self.reads):
            self.problem(Problem("heading_rule_unmatched", selector="document.headings", total=self.headings), end)
        for t, claimed in enumerate(self.claimed):
            selector = f"document.tables[{t}]"
            if claimed is None:
                self.problem(Problem("table_rule_unmatched", selector=selector, total=self.tables), end)
            elif self.rows_read[t] == 0:
                position, location = claimed
                self.problem(Problem("table_rule_no_rows", selector=selector, location=location), position)
        if "lines" in self.spec and self.lines_read == 0:
            self.problem(Problem("line_rule_unmatched", selector="document.lines", total=self.examined), end)
        if id_prefix is not None and not nested:
            self.problem(Problem("prefix_rule_unmatched", selector="document.parent"), end)
        return roots


def _at(read: _Read) -> tuple[int, int]:
    # Ties within one element break by the node's row, or its line, so problems stay in document order.
    return read.position, read.location.row or read.location.line or 0


def apply_mapping(
    elements: list[dict[str, Any]], document: dict[str, Any], patterns: dict[str, Any], limits: StructuredLimits
) -> MappingResult:
    """Read the layout *elements* through the mapping *document* (a Mapping's parsed YAML) and its compiled *patterns*.

    Raises DocumentMappingError with every problem found, after the full walk, or DocumentLimitError at once.
    """
    reader = _Reader(document, patterns, limits)
    for position, element in enumerate(elements):
        reader.element(position, element)
    reader.close_section()
    reader.close_line()
    roots = reader.tree(len(elements))
    if reader.problems:
        ordered = [problem for _, _, problem in sorted(reader.problems, key=lambda entry: entry[:2])]
        raise DocumentMappingError(ordered[:MAX_LISTED_PROBLEMS], len(ordered))
    return MappingResult(roots, reader.dropped, reader.rows_dropped)
