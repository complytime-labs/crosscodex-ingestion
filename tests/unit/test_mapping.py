"""Tests for mapping.py — loading, validating and registering structured-source mappings."""

import copy
import hashlib
import shutil
import sys
from importlib.resources import files
from pathlib import Path

import pytest
import yaml

from crosscodex_ingestion.mapping import (
    MAX_PATTERN_LENGTH,
    Mapping,
    MappingError,
    MappingRegistry,
    compile_patterns,
    load_mapping_file,
    load_registry,
)

PACKAGED = Path(str(files("crosscodex_ingestion").joinpath("mappings")))
PACKAGED_IDS = [
    "mitre-attack-enterprise-17.1-techniques-xlsx",
    "nist-csf-2.0-core-xlsx",
    "nist-sp800-53b-pdf",
    "nist-sp800-53r5-catalog-xlsx",
    "owasp-asvs-5.0.0-csv",
    "owasp-asvs-5.0.0-json",
    "owasp-asvs-5.0.0-pdf",
]

TREE = """\
mapping_version: 1
id: example-1.0-json
title: Example
source: {format: json, release: "https://example.org/example.json"}
nodes: {select: Items, children: Items, id: Id, title: Name}
"""

TABLE = """\
mapping_version: 1
id: example-1.0-csv
title: Example
source: {format: csv, release: "https://example.org/example.csv", delimiter: ";"}
rows: {id: ID, text: Text, parent: {id_prefix: {separator: "("}}}
"""


def _write(directory: Path, name: str, text: str) -> Path:
    path = directory / name
    path.write_text(text, encoding="utf-8")
    return path


class TestLoadMappingFile:
    def test_tree_mapping_loads_with_its_file_hash(self, tmp_path):
        path = _write(tmp_path, "example-1.0-json.yaml", TREE)

        mapping = load_mapping_file(path)

        assert mapping.id == "example-1.0-json"
        assert mapping.format == "json"
        assert mapping.mapping_version == 1
        assert mapping.sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
        assert mapping.document["nodes"]["children"] == "Items"

    def test_table_mapping_loads(self, tmp_path):
        mapping = load_mapping_file(_write(tmp_path, "example-1.0-csv.yaml", TABLE))

        assert mapping.format == "csv"
        assert mapping.document["rows"]["parent"] == {"id_prefix": {"separator": "("}}

    def test_malformed_yaml_names_the_file_line_and_column(self, tmp_path):
        path = _write(tmp_path, "example-1.0-json.yaml", "mapping_version: 1\nid: [unclosed\n")

        with pytest.raises(MappingError) as exc_info:
            load_mapping_file(path)

        message = str(exc_info.value)
        assert str(path) in message
        assert "line 3" in message or "line 2" in message
        assert "column" in message

    def test_group_levels_and_version_load(self, tmp_path):
        text = TREE + 'group_levels: 2\nversion: "5.0.0"\n'

        mapping = load_mapping_file(_write(tmp_path, "example-1.0-json.yaml", text))

        assert mapping.document["group_levels"] == 2
        assert mapping.document["version"] == "5.0.0"

    @pytest.mark.parametrize("value", ["0", "-1", '"2"', "1.5", "101"])
    def test_group_levels_outside_one_to_one_hundred_or_not_an_integer_is_rejected(self, tmp_path, value):
        path = _write(tmp_path, "example-1.0-json.yaml", TREE + f"group_levels: {value}\n")

        with pytest.raises(MappingError, match="group_levels"):
            load_mapping_file(path)

    @pytest.mark.parametrize("value", ['""', '"  "'])
    def test_blank_version_is_rejected(self, tmp_path, value):
        path = _write(tmp_path, "example-1.0-json.yaml", TREE + f"version: {value}\n")

        with pytest.raises(MappingError, match="version"):
            load_mapping_file(path)

    def test_duplicate_yaml_key_is_rejected_with_its_line(self, tmp_path):
        path = _write(tmp_path, "example-1.0-json.yaml", TREE + "title: Again\n")

        with pytest.raises(MappingError, match=r"line 6, column 1: duplicate key 'title'"):
            load_mapping_file(path)

    def test_schema_violation_names_the_file_and_the_location(self, tmp_path):
        path = _write(
            tmp_path, "example-1.0-json.yaml", TREE.replace("children: Items, ", "children: Items, kids: X, ")
        )

        with pytest.raises(MappingError) as exc_info:
            load_mapping_file(path)

        assert str(path) in str(exc_info.value)
        assert "nodes" in str(exc_info.value)
        assert "kids" in str(exc_info.value)

    def test_unknown_mapping_version_is_rejected(self, tmp_path):
        path = _write(tmp_path, "example-1.0-json.yaml", TREE.replace("mapping_version: 1", "mapping_version: 2"))

        with pytest.raises(MappingError, match="mapping_version"):
            load_mapping_file(path)

    def test_json_source_with_rows_is_rejected(self, tmp_path):
        text = TREE.replace("nodes: {select: Items, children: Items, id: Id, title: Name}", "rows: {id: ID, title: T}")

        with pytest.raises(MappingError):
            load_mapping_file(_write(tmp_path, "example-1.0-json.yaml", text))

    def test_xlsx_source_requires_a_sheet(self, tmp_path):
        text = TABLE.replace(
            'format: csv, release: "https://example.org/example.csv", delimiter: ";"',
            'format: xlsx, release: "https://example.org/x.xlsx"',
        )

        with pytest.raises(MappingError, match="sheet"):
            load_mapping_file(_write(tmp_path, "example-1.0-csv.yaml", text))

    def test_csv_option_on_an_xlsx_source_is_rejected(self, tmp_path):
        text = TABLE.replace("format: csv", "format: xlsx, sheet: S")

        with pytest.raises(MappingError, match="delimiter"):
            load_mapping_file(_write(tmp_path, "example-1.0-csv.yaml", text))

    @pytest.mark.parametrize("delimiter", ['"\\""', '"\\n"', '"\\r"'])
    def test_csv_delimiter_cannot_be_a_quote_or_line_break(self, tmp_path, delimiter):
        text = TABLE.replace('delimiter: ";"', f"delimiter: {delimiter}")

        with pytest.raises(MappingError, match="delimiter"):
            load_mapping_file(_write(tmp_path, "example-1.0-csv.yaml", text))

    def test_mapping_without_title_or_text_is_rejected(self, tmp_path):
        text = TREE.replace(", title: Name", "")

        with pytest.raises(MappingError):
            load_mapping_file(_write(tmp_path, "example-1.0-json.yaml", text))

    def test_select_with_a_wildcard_segment_is_rejected(self, tmp_path):
        text = TREE.replace("select: Items", "select: Items..Sub")

        with pytest.raises(MappingError, match="select"):
            load_mapping_file(_write(tmp_path, "example-1.0-json.yaml", text))

    def test_plain_http_release_is_rejected(self, tmp_path):
        text = TREE.replace("https://example.org", "http://example.org")

        with pytest.raises(MappingError, match="release"):
            load_mapping_file(_write(tmp_path, "example-1.0-json.yaml", text))

    def test_file_name_must_be_the_mapping_id(self, tmp_path):
        path = _write(tmp_path, "other.yaml", TREE)

        with pytest.raises(MappingError, match=r"example-1\.0-json\.yaml"):
            load_mapping_file(path)

    def test_top_level_that_is_not_a_mapping_is_rejected(self, tmp_path):
        with pytest.raises(MappingError, match="must be a YAML mapping"):
            load_mapping_file(_write(tmp_path, "example-1.0-json.yaml", "- a\n- b\n"))


class TestFromDocument:
    def test_round_trips_a_validated_document(self, tmp_path):
        original = load_mapping_file(_write(tmp_path, "example-1.0-json.yaml", TREE))

        rebuilt = Mapping.from_document(original.document, original.sha256, "job")

        assert rebuilt == original

    def test_revalidates_the_document(self):
        with pytest.raises(MappingError, match="job"):
            Mapping.from_document({"mapping_version": 1}, "0" * 64, "job")


class TestRegistry:
    def test_packaged_mappings_are_registered(self):
        registry = load_registry("")

        assert registry.ids() == PACKAGED_IDS
        assert registry.get("owasp-asvs-5.0.0-json").format == "json"

    def test_packaged_mappings_declare_versions(self):
        registry = load_registry("")
        documents = {i: registry.get(i).document for i in registry.ids()}

        assert {i: d.get("version") for i, d in documents.items()} == {
            "owasp-asvs-5.0.0-json": "5.0.0",
            "owasp-asvs-5.0.0-csv": "5.0.0",
            "nist-csf-2.0-core-xlsx": "2.0",
            "nist-sp800-53r5-catalog-xlsx": "Revision 5",
            "mitre-attack-enterprise-17.1-techniques-xlsx": "17.1",
            "owasp-asvs-5.0.0-pdf": "5.0.0",
            "nist-sp800-53b-pdf": "SP 800-53B",
        }
        assert {i: d.get("group_levels") for i, d in documents.items()} == {
            "owasp-asvs-5.0.0-json": 2,
            "owasp-asvs-5.0.0-csv": 2,
            "nist-csf-2.0-core-xlsx": 2,
            "nist-sp800-53r5-catalog-xlsx": None,
            "mitre-attack-enterprise-17.1-techniques-xlsx": None,
            "owasp-asvs-5.0.0-pdf": 2,
            "nist-sp800-53b-pdf": 1,
        }

    def test_unknown_id_is_none(self):
        assert load_registry("").get("nope") is None

    def test_operator_directory_adds_mappings(self, tmp_path):
        _write(tmp_path, "example-1.0-json.yaml", TREE)

        registry = load_registry(str(tmp_path))

        assert registry.ids() == sorted([*PACKAGED_IDS, "example-1.0-json"])

    def test_operator_directory_ignores_other_files(self, tmp_path):
        _write(tmp_path, "README.md", "not a mapping")

        assert load_registry(str(tmp_path)).ids() == PACKAGED_IDS

    def test_missing_operator_directory_fails(self, tmp_path):
        with pytest.raises(MappingError, match="MAPPINGS_PATH"):
            load_registry(str(tmp_path / "absent"))

    def test_invalid_operator_mapping_fails_the_whole_registry(self, tmp_path):
        _write(tmp_path, "example-1.0-json.yaml", "id: [\n")

        with pytest.raises(MappingError, match=r"example-1\.0-json\.yaml"):
            load_registry(str(tmp_path))

    def test_an_id_registered_twice_fails(self, tmp_path):
        shutil.copy(PACKAGED / "owasp-asvs-5.0.0-json.yaml", tmp_path / "owasp-asvs-5.0.0-json.yaml")

        with pytest.raises(MappingError, match=r"owasp-asvs-5\.0\.0-json.*registered twice"):
            load_registry(str(tmp_path))

    def test_empty_registry(self):
        registry = MappingRegistry({})

        assert registry.ids() == []
        assert registry.get("owasp-asvs-5.0.0-json") is None

    def test_ids_of_one_format(self):
        registry = load_registry("")

        assert registry.ids("json") == ["owasp-asvs-5.0.0-json"]
        assert registry.ids("csv") == ["owasp-asvs-5.0.0-csv"]
        assert registry.ids("pdf") == ["nist-sp800-53b-pdf", "owasp-asvs-5.0.0-pdf"]


LEVELS = TABLE.replace(
    'rows: {id: ID, text: Text, parent: {id_prefix: {separator: "("}}}',
    "rows: {levels: [{id: Chap, title: ChapName}], id: ID, text: Text}",
)


class TestLevels:
    def test_levels_are_accepted_and_kept(self, tmp_path):
        mapping = load_mapping_file(_write(tmp_path, "example-1.0-csv.yaml", LEVELS))

        assert mapping.document["rows"]["levels"] == [{"id": "Chap", "title": "ChapName"}]

    @pytest.mark.parametrize(
        "levels",
        ["[]", "[{id: Chap}]", "[{title: ChapName}]", "[{id: Chap, title: N, text: X}]", "[Chap]"],
    )
    def test_malformed_levels_are_rejected(self, tmp_path, levels):
        text = LEVELS.replace("[{id: Chap, title: ChapName}]", levels)

        with pytest.raises(MappingError, match="levels"):
            load_mapping_file(_write(tmp_path, "example-1.0-csv.yaml", text))

    def test_levels_with_a_parent_rule_are_rejected(self, tmp_path):
        text = LEVELS.replace("text: Text}", "text: Text, parent: {column: P}}")

        with pytest.raises(MappingError):
            load_mapping_file(_write(tmp_path, "example-1.0-csv.yaml", text))


CELLS = TABLE.replace(
    'rows: {id: ID, text: Text, parent: {id_prefix: {separator: "("}}}',
    'rows: {level_cells: {columns: [F, C, S], separator: ":"}}',
)


class TestLevelCells:
    def test_level_cells_are_accepted(self, tmp_path):
        mapping = load_mapping_file(_write(tmp_path, "example-1.0-csv.yaml", CELLS))

        assert mapping.document["rows"]["level_cells"]["columns"] == ["F", "C", "S"]

    def test_brackets_are_accepted(self, tmp_path):
        text = CELLS.replace('separator: ":"}', 'separator: ":", id_brackets: {open: "(", close: ")"}}')

        load_mapping_file(_write(tmp_path, "example-1.0-csv.yaml", text))

    @pytest.mark.parametrize(
        "change",
        [
            ("columns: [F, C, S]", "columns: []"),
            ("columns: [F, C, S]", "columns: [F, F]"),
            ('separator: ":"', 'separator: ""'),
            ('separator: ":"}', 'separator: ":", id_brackets: {open: "("}}'),
            ('separator: ":"}', 'separator: ":", pattern: x}'),
            ("level_cells: {", "id: ID, level_cells: {"),
            ("level_cells: {", "levels: [{id: A, title: B}], level_cells: {"),
            ("level_cells: {", "parent: {column: P}, level_cells: {"),
        ],
    )
    def test_malformed_level_cells_are_rejected(self, tmp_path, change):
        with pytest.raises(MappingError):
            load_mapping_file(_write(tmp_path, "example-1.0-csv.yaml", CELLS.replace(*change)))


DOC = {
    "mapping_version": 1,
    "id": "example-1.0-pdf",
    "title": "Example",
    "source": {"format": "pdf", "release": "https://example.org/example.pdf"},
    "group_levels": 2,
    "document": {
        "pdf_backend": "pypdfium2",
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
                    {"property": "privacy_baseline"},
                    {"property": "low"},
                    {"property": "moderate"},
                    {"property": "high"},
                ]
            }
        ],
        "parent": {"id_prefix": {"separator": "(", "otherwise": "nearest_heading"}},
    },
}


def _doc(base: dict = DOC, *, drop: tuple[str, ...] = (), **changes) -> dict:
    """A copy of *base*; ``document`` keys in *changes* replace the document block's, others the top level."""
    out = copy.deepcopy(base)
    out["document"].update(changes.pop("document", {}))
    out.update(changes)
    for key in drop:
        out["document"].pop(key, None)
    return out


def _load_doc(tmp_path: Path, document: dict) -> Mapping:
    return load_mapping_file(_write(tmp_path, "example-1.0-pdf.yaml", yaml.safe_dump(document)))


def _table(*columns: dict) -> dict:
    return {"document": {"tables": [{"columns": list(columns)}]}}


ID_COL = {"header": "#", "role": "id", "pattern": r"\d+"}
TEXT_COL = {"header": "Text", "role": "text"}


class TestDocumentMapping:
    @pytest.mark.parametrize("base", [DOC, SP800_53B], ids=["asvs-shape", "sp800-53b-shape"])
    def test_shipped_shapes_load(self, tmp_path, base):
        mapping = _load_doc(tmp_path, base)

        assert mapping.is_document
        assert mapping.format == "pdf"

    def test_structured_mapping_is_not_a_document_and_has_no_patterns(self, tmp_path):
        mapping = load_mapping_file(_write(tmp_path, "example-1.0-json.yaml", TREE))

        assert not mapping.is_document
        assert mapping.patterns == {}

    def test_patterns_are_re2_objects(self, tmp_path):
        import re2

        mapping = _load_doc(tmp_path, DOC)

        assert set(mapping.patterns) == {"document.headings.match", "document.tables[0].columns[0].pattern"}
        assert all(isinstance(p, type(re2.compile("a"))) for p in mapping.patterns.values())
        heading = mapping.patterns["document.headings.match"].fullmatch("V1.2 Title")
        assert heading.groupdict() == {"id": "V1.2", "title": "Title"}
        assert mapping.patterns["document.headings.match"].fullmatch("V1.2 Title\nmore") is None

    @pytest.mark.parametrize("fmt", ["pdf", "docx", "html", "txt"])
    def test_every_document_format_loads(self, tmp_path, fmt):
        document = _doc(source={"format": fmt, "release": "https://example.org/x"}, drop=("pdf_backend",))

        assert _load_doc(tmp_path, document).format == fmt

    def test_64_columns_load(self, tmp_path):
        columns = [ID_COL, TEXT_COL] + [{"property": f"p{i}"} for i in range(62)]

        assert _load_doc(tmp_path, _doc(**_table(*columns))).is_document

    def test_a_one_column_shape_cannot_satisfy_both_id_and_title_or_text(self, tmp_path):
        with pytest.raises(MappingError, match="role 'title' or 'text'"):
            _load_doc(tmp_path, _doc(**_table(ID_COL)))

    @pytest.mark.parametrize("count", [1, 16])
    def test_tables_at_bounds_load(self, tmp_path, count):
        shape = {"columns": [ID_COL, TEXT_COL]}

        assert _load_doc(tmp_path, _doc(document={"tables": [shape] * count})).is_document

    def test_prepend_of_32_characters_loads(self, tmp_path):
        column = dict(ID_COL, prepend="P" * 32)

        assert _load_doc(tmp_path, _doc(**_table(column, TEXT_COL))).is_document

    def test_pattern_of_512_characters_loads(self, tmp_path):
        column = dict(ID_COL, pattern="a" * MAX_PATTERN_LENGTH)

        assert _load_doc(tmp_path, _doc(**_table(column, TEXT_COL))).is_document

    def test_re2_only_syntax_loads(self, tmp_path):
        column = dict(ID_COL, pattern=r"\d+\z")

        assert _load_doc(tmp_path, _doc(**_table(column, TEXT_COL))).is_document

    def test_re2_named_group_form_without_p_loads(self, tmp_path):
        heading = {"match": r"(?<id>V\d+) (?<title>.+)"}

        assert _load_doc(tmp_path, _doc(document={"headings": heading})).is_document

    @pytest.mark.parametrize(
        ("match", "line", "groups"),
        [
            (r"(?P<id>\d+)", "7", {"id": "7"}),
            (r"(?P<id>\d+) (?P<text>.+)", "7 words", {"id": "7", "text": "words"}),
            (r"(?P<title>[A-Z]+) (?P<id>\d+)", "ABC 7", {"title": "ABC", "id": "7"}),
            (r"(?P<id>\d+) (?P<title>\w+) (?P<text>.+)", "7 a b", {"id": "7", "title": "a", "text": "b"}),
        ],
        ids=["id-only", "id-text", "title-id", "all-three"],
    )
    def test_lines_match_accepts_id_with_optional_title_and_text(self, tmp_path, match, line, groups):
        mapping = _load_doc(tmp_path, _doc(document={"lines": {"match": match}}))

        assert mapping.patterns["document.lines.match"].fullmatch(line).groupdict() == groups

    def test_lines_alone_is_enough(self, tmp_path):
        document = _doc(document={"lines": {"match": r"(?P<id>\d+) (?P<text>.+)"}}, drop=("headings", "tables"))

        assert _load_doc(tmp_path, document).is_document

    @pytest.mark.parametrize("count", [1, 16])
    def test_drop_lists_at_bounds_load(self, tmp_path, count):
        drop = {"sections": [f"Appendix {i}" for i in range(count)], "print_artifacts": [r"Page \d+"] * count}

        mapping = _load_doc(tmp_path, _doc(document={"drop": drop}))

        assert f"document.drop.sections[{count - 1}]" in mapping.patterns
        assert f"document.drop.print_artifacts[{count - 1}]" in mapping.patterns

    def test_drop_with_only_one_list_loads(self, tmp_path):
        assert _load_doc(tmp_path, _doc(document={"drop": {"print_artifacts": [r"Page \d+"]}})).is_document

    def test_drop_patterns_are_full_matches_without_groups(self, tmp_path):
        mapping = _load_doc(tmp_path, _doc(document={"drop": {"sections": [r"Appendix (?:A|B)"]}}))

        pattern = mapping.patterns["document.drop.sections[0]"]
        assert pattern.fullmatch("Appendix B") is not None
        assert pattern.fullmatch("Appendix B and more") is None

    def test_compile_patterns_runs_on_a_bare_document_block(self):
        patterns = compile_patterns(DOC["document"])

        assert "document.headings.match" in patterns


def _without(key: str):
    def build() -> dict:
        document = _doc()
        del document[key]
        return document

    return build


def _headings_only(headings: dict) -> dict:
    return _doc(document={"headings": headings}, drop=("tables",))


COLUMNS_BASE = (ID_COL, TEXT_COL)

REJECTED = {
    "document-on-json": (lambda: {**yaml.safe_load(TREE), "document": DOC["document"]}, "document"),
    "document-on-csv": (lambda: {**yaml.safe_load(TABLE), "document": DOC["document"]}, "document"),
    "document-on-xlsx": (
        lambda: {
            **yaml.safe_load(TABLE),
            "document": DOC["document"],
            "source": {"format": "xlsx", "release": "https://e.org/x", "sheet": "S"},
        },
        "document",
    ),
    "rows-on-pdf": (lambda: _doc(rows={"id": "ID", "text": "T"}), "rows"),
    "nodes-on-pdf": (lambda: _doc(nodes={"select": "", "id": "I", "title": "T"}), "nodes"),
    "source-key-on-pdf": (lambda: _doc(source={"format": "pdf", "release": "https://e.org/x", "sheet": "S"}), "source"),
    "document-missing-on-pdf": (_without("document"), "document"),
    "pdf-backend-on-html": (
        lambda: _doc(source={"format": "html", "release": "https://e.org/x"}),
        "document.pdf_backend",
    ),
    "unknown-backend": (lambda: _doc(document={"pdf_backend": "poppler"}), "document.pdf_backend"),
    "unknown-fold": (lambda: _doc(document={"text_folds": ["case"]}), "document.text_folds[0]"),
    "duplicate-fold": (lambda: _doc(document={"text_folds": ["quotes", "quotes"]}), "document.text_folds"),
    "parent-both": (
        lambda: _doc(document={"parent": {"id_prefix": {"separator": "."}, "nearest_heading": {}}}),
        "document.parent",
    ),
    "parent-neither": (lambda: _doc(document={"parent": {}}), "document.parent"),
    "parent-missing": (lambda: _doc(drop=("parent",)), "document"),
    "parent-bad-otherwise": (
        lambda: _doc(document={"parent": {"id_prefix": {"separator": ".", "otherwise": "drop"}}}),
        "document.parent.id_prefix.otherwise",
    ),
    "parent-long-separator": (
        lambda: _doc(document={"parent": {"id_prefix": {"separator": "123456789"}}}),
        "document.parent.id_prefix.separator",
    ),
    "no-headings-tables-or-lines": (lambda: _doc(drop=("headings", "tables")), "document"),
    "lines-without-match": (lambda: _doc(document={"lines": {}}), "document.lines"),
    "lines-unknown-key": (
        lambda: _doc(document={"lines": {"match": r"(?P<id>\d+)", "multiline": True}}),
        "document.lines",
    ),
    "lines-without-id-group": (
        lambda: _doc(document={"lines": {"match": r"(?P<text>.+)"}}),
        "document.lines.match",
    ),
    "lines-extra-named-group": (
        lambda: _doc(document={"lines": {"match": r"(?P<id>\d+) (?P<body>.+)"}}),
        "document.lines.match",
    ),
    "lines-unnamed-group": (
        lambda: _doc(document={"lines": {"match": r"(?P<id>\d+) (.+)"}}),
        "document.lines.match",
    ),
    "lines-backreference": (
        lambda: _doc(document={"lines": {"match": r"(?P<id>\d+) (?P<text>.+)\1"}}),
        "document.lines.match",
    ),
    "drop-empty": (lambda: _doc(document={"drop": {}}), "document.drop"),
    "drop-unknown-key": (lambda: _doc(document={"drop": {"headers": ["A"]}}), "document.drop"),
    "drop-sections-empty-list": (lambda: _doc(document={"drop": {"sections": []}}), "document.drop.sections"),
    "drop-17-sections": (lambda: _doc(document={"drop": {"sections": ["A"] * 17}}), "document.drop.sections"),
    "drop-print-artifacts-empty-list": (
        lambda: _doc(document={"drop": {"print_artifacts": []}}),
        "document.drop.print_artifacts",
    ),
    "drop-17-print-artifacts": (
        lambda: _doc(document={"drop": {"print_artifacts": ["A"] * 17}}),
        "document.drop.print_artifacts",
    ),
    "drop-section-capturing-group": (
        lambda: _doc(document={"drop": {"sections": ["A", r"(Appendix) .*"]}}),
        "document.drop.sections[1]",
    ),
    "drop-print-artifact-named-group": (
        lambda: _doc(document={"drop": {"print_artifacts": [r"(?P<id>Page) \d+"]}}),
        "document.drop.print_artifacts[0]",
    ),
    "drop-print-artifact-lookahead": (
        lambda: _doc(document={"drop": {"print_artifacts": [r"Page(?= 1)"]}}),
        "document.drop.print_artifacts[0]",
    ),
    "drop-section-513-characters": (
        lambda: _doc(document={"drop": {"sections": ["a" * 513]}}),
        "document.drop.sections[0]",
    ),
    "drop-section-non-string": (lambda: _doc(document={"drop": {"sections": [5]}}), "document.drop.sections[0]"),
    "no-tables-entries": (lambda: _doc(document={"tables": []}), "document.tables"),
    "17-table-entries": (
        lambda: _doc(document={"tables": [{"columns": list(COLUMNS_BASE)}] * 17}),
        "document.tables",
    ),
    "65-columns": (
        lambda: _doc(**_table(*COLUMNS_BASE, *[{"property": f"p{i}"} for i in range(63)])),
        "document.tables[0].columns",
    ),
    "no-columns": (lambda: _doc(**_table()), "document.tables[0].columns"),
    "two-id-columns": (lambda: _doc(**_table(ID_COL, ID_COL, TEXT_COL)), "document.tables[0].columns"),
    "no-id-column": (lambda: _doc(**_table(TEXT_COL)), "document.tables[0].columns"),
    "two-title-columns": (
        lambda: _doc(**_table(ID_COL, {"header": "A", "role": "title"}, {"header": "B", "role": "title"})),
        "document.tables[0].columns",
    ),
    "two-text-columns": (
        lambda: _doc(**_table(ID_COL, TEXT_COL, {"header": "B", "role": "text"})),
        "document.tables[0].columns",
    ),
    "neither-title-nor-text": (
        lambda: _doc(**_table(ID_COL, {"header": "L", "property": "level"})),
        "document.tables[0].columns",
    ),
    "prepend-on-non-id": (
        lambda: _doc(**_table(ID_COL, dict(TEXT_COL, prepend="V"))),
        "document.tables[0].columns[1]",
    ),
    "pattern-on-non-id": (
        lambda: _doc(**_table(ID_COL, dict(TEXT_COL, pattern=r"\d"))),
        "document.tables[0].columns[1]",
    ),
    "id-without-pattern": (
        lambda: _doc(**_table({"header": "#", "role": "id"}, TEXT_COL)),
        "document.tables[0].columns[0]",
    ),
    "empty-prepend": (
        lambda: _doc(**_table(dict(ID_COL, prepend=""), TEXT_COL)),
        "document.tables[0].columns[0].prepend",
    ),
    "33-char-prepend": (
        lambda: _doc(**_table(dict(ID_COL, prepend="P" * 33), TEXT_COL)),
        "document.tables[0].columns[0].prepend",
    ),
    "role-and-property": (
        lambda: _doc(**_table(ID_COL, dict(TEXT_COL, property="x"))),
        "document.tables[0].columns[1]",
    ),
    "unknown-role": (
        lambda: _doc(**_table(ID_COL, {"header": "T", "role": "body"})),
        "document.tables[0].columns[1].role",
    ),
    "header-and-header-contains": (
        lambda: _doc(**_table(ID_COL, dict(TEXT_COL, header_contains="x"))),
        "document.tables[0].columns[1]",
    ),
    "entry-without-guard": (
        lambda: _doc(**_table({"role": "id", "pattern": r"\d+"}, {"role": "text"})),
        "document.tables[0].columns",
    ),
    "duplicate-property": (
        lambda: _doc(
            **_table(ID_COL, TEXT_COL, {"header": "A", "property": "level"}, {"header": "B", "property": "level"})
        ),
        "document.tables[0].columns[3].property",
    ),
    "bad-property-name": (
        lambda: _doc(**_table(ID_COL, TEXT_COL, {"header": "A", "property": "Level"})),
        "document.tables[0].columns[2].property",
    ),
    "unknown-column-key": (lambda: _doc(**_table(ID_COL, dict(TEXT_COL, regex="x"))), "document.tables[0].columns[1]"),
    "backreference": (
        lambda: _doc(document={"headings": {"match": r"(?P<id>a)(?P<title>b)\1"}}),
        "document.headings.match",
    ),
    "lookahead": (
        lambda: _doc(document={"headings": {"match": r"(?P<id>a)(?P<title>b)(?=c)"}}),
        "document.headings.match",
    ),
    "lookbehind": (
        lambda: _doc(document={"headings": {"match": r"(?<=c)(?P<id>a)(?P<title>b)"}}),
        "document.headings.match",
    ),
    "python-only-named-backreference": (
        lambda: _doc(document={"headings": {"match": r"(?P<id>a)(?P<title>b)(?P=id)"}}),
        "document.headings.match",
    ),
    "unterminated-class": (
        lambda: _doc(document={"headings": {"match": r"(?P<id>[a)(?P<title>b)"}}),
        "document.headings.match",
    ),
    "513-characters": (
        lambda: _doc(document={"headings": {"match": "(?P<id>a)(?P<title>b)" + "c" * (513 - 20)}}),
        "document.headings.match",
    ),
    "over-max-mem": (
        lambda: _doc(document={"headings": {"match": r"(?P<id>\pL{1000})(?P<title>b)"}}),
        "document.headings.match",
    ),
    "headings-without-title": (lambda: _headings_only({"match": r"(?P<id>\d+)"}), "document.headings.match"),
    "headings-extra-group": (
        lambda: _headings_only({"match": r"(?P<id>\d+) (?P<title>.+) (?P<x>.*)"}),
        "document.headings.match",
    ),
    "headings-unnamed-group": (
        lambda: _headings_only({"match": r"(?P<id>\d+) (?P<title>.+)(a)"}),
        "document.headings.match",
    ),
    "headings-empty-pattern": (lambda: _headings_only({"match": ""}), "document.headings.match"),
    "headings-non-string-pattern": (lambda: _headings_only({"match": 5}), "document.headings.match"),
    "table-pattern-with-capturing-group": (
        lambda: _doc(**_table(dict(ID_COL, pattern=r"(\d+)"), TEXT_COL)),
        "document.tables[0].columns[0].pattern",
    ),
    "table-pattern-with-named-group": (
        lambda: _doc(**_table(dict(ID_COL, pattern=r"(?P<id>\d+)"), TEXT_COL)),
        "document.tables[0].columns[0].pattern",
    ),
}


class TestDocumentMappingRejected:
    @pytest.mark.parametrize("name", list(REJECTED))
    def test_rejected_with_file_and_field_path(self, tmp_path, name):
        build, field_path = REJECTED[name]
        path = _write(tmp_path, "example-1.0-pdf.yaml", yaml.safe_dump(build()))

        with pytest.raises(MappingError) as exc_info:
            load_mapping_file(path)

        message = str(exc_info.value)
        assert str(path) in message
        assert field_path in message

    @pytest.mark.parametrize(
        "pattern",
        [
            "(?P<id>a)(?P<title>b)\\1SECRETWORD",
            "(?P<id>SECRETWORD)(?P<title>b)(?=c)",
            "(?P<id>SECRETWORD)(?P<title>b)(a)",
            "(?P<id>SECRETWORD)[",
            "(?P<id>SECRETWORD)(?P<title>b)" + "c" * 600,
        ],
    )
    def test_errors_never_quote_the_pattern(self, tmp_path, pattern):
        document = _doc(document={"headings": {"match": pattern}})
        path = _write(tmp_path, "example-1.0-pdf.yaml", yaml.safe_dump(document))

        with pytest.raises(MappingError) as exc_info:
            load_mapping_file(path)

        assert "SECRETWORD" not in str(exc_info.value)

    def test_schema_errors_never_quote_the_pattern(self, tmp_path):
        column = {"header": "#", "role": "id", "pattern": "SECRETWORD", "property": "x"}
        path = _write(tmp_path, "example-1.0-pdf.yaml", yaml.safe_dump(_doc(**_table(column, TEXT_COL))))

        with pytest.raises(MappingError) as exc_info:
            load_mapping_file(path)

        assert "SECRETWORD" not in str(exc_info.value)

    @pytest.mark.parametrize(
        ("name", "field_path"),
        [
            ("17-tables", "document.tables"),
            ("65-columns", "document.tables[0].columns"),
            ("0-columns", "document.tables[0].columns"),
            ("duplicate-fold", "document.text_folds"),
        ],
    )
    def test_bound_errors_name_the_path_and_never_quote_content(self, tmp_path, name, field_path):
        canary = {"header": "SECRETWORD", "role": "id", "pattern": "SECRETWORD", "prepend": "SECRETWORD"}
        shape = {"columns": [canary, TEXT_COL]}
        document = {
            "17-tables": _doc(document={"tables": [shape] * 17}),
            "65-columns": _doc(**_table(canary, TEXT_COL, *[{"property": f"p{i}"} for i in range(63)])),
            "0-columns": _doc(**_table()),
            "duplicate-fold": _doc(
                document={"text_folds": ["quotes", "quotes"], "headings": {"match": "(?P<id>SECRETWORD)(?P<title>x)"}}
            ),
        }[name]
        path = _write(tmp_path, "example-1.0-pdf.yaml", yaml.safe_dump(document))

        with pytest.raises(MappingError) as exc_info:
            load_mapping_file(path)

        assert field_path in str(exc_info.value)
        assert "SECRETWORD" not in str(exc_info.value)

    @pytest.mark.parametrize(
        "block",
        [
            {"lines": {"match": "(?P<id>SECRETWORD)(?P<body>x)"}},
            {"drop": {"sections": ["SECRETWORD", "(SECRETWORD)"]}},
            {"drop": {"print_artifacts": ["SECRETWORD"] * 17}},
            {"drop": {"sections": ["SECRETWORD"], "extra": ["SECRETWORD"]}},
        ],
        ids=["lines-group", "section-group", "17-artifacts", "unknown-drop-key"],
    )
    def test_lines_and_drop_errors_never_quote_the_pattern(self, tmp_path, block):
        path = _write(tmp_path, "example-1.0-pdf.yaml", yaml.safe_dump(_doc(document=block)))

        with pytest.raises(MappingError) as exc_info:
            load_mapping_file(path)

        assert "SECRETWORD" not in str(exc_info.value)

    def test_failing_pattern_leaks_nothing_to_stderr_or_the_exception_chain(self, tmp_path, capfd):
        import traceback

        document = _doc(document={"headings": {"match": "(?P<id>SECRETWORD)(?P<title>x)[SECRETWORD"}})
        path = _write(tmp_path, "example-1.0-pdf.yaml", yaml.safe_dump(document))

        with pytest.raises(MappingError) as exc_info:
            load_mapping_file(path)

        err = exc_info.value
        formatted = "".join(traceback.format_exception(err))
        assert capfd.readouterr().err == ""
        assert "SECRETWORD" not in str(err) + repr(err) + formatted
        link = err
        while link is not None:  # every exception in the chain is ours, none is RE2's
            assert isinstance(link, MappingError)
            link = link.__cause__ or (None if link.__suppress_context__ else link.__context__)

    def test_error_states_the_broken_rule(self, tmp_path):
        with pytest.raises(MappingError, match="at most one of 'role' and 'property'"):
            _load_doc(tmp_path, _doc(**_table(ID_COL, dict(TEXT_COL, property="x"))))

    def test_re2_import_failure_refuses_every_load(self, tmp_path, monkeypatch):
        monkeypatch.setitem(sys.modules, "re2", None)
        path = _write(tmp_path, "example-1.0-json.yaml", TREE)

        with pytest.raises(MappingError) as exc_info:
            load_mapping_file(path)

        assert str(exc_info.value) == (
            "google-re2 is not installed or failed to import; document mappings need it. "
            "Install the locked dependencies (uv sync)."
        )
