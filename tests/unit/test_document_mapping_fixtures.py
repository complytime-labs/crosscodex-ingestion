"""Document mappings on real layouts (spec U4 "Where it runs", unit level; #42).

The PDF cases are DoclingDocuments captured from excerpt PDFs in tests/fixtures/documents with the backend
their mapping declares (tests/fixtures/layout/PROVENANCE.md), so they need no converter or models. The HTML and
DOCX documents are converted in process with the worker's own converter builder (Docling's HTML and DOCX
backends need no models); the TXT document goes through the real worker. Comparisons follow the acceptance
rules: both sides get the mapping's folds, the oracle side also loses Markdown backslash escapes, and a pinned
exception is the PDF side's exact text after the mapping's folds.
"""

import copy
import functools
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from docling_core.types.doc import DoclingDocument

from crosscodex_ingestion.config import IngestionSettings
from crosscodex_ingestion.converter import build_document_converter, convert_document
from crosscodex_ingestion.document_mapping import (
    DocumentMappingError,
    Location,
    MappingResult,
    Problem,
    apply_mapping,
)
from crosscodex_ingestion.extractor import extract_elements
from crosscodex_ingestion.html_backend import html_backend_for
from crosscodex_ingestion.html_profile import load_html_profiles
from crosscodex_ingestion.mapping import Mapping, MappingRegistry, load_mapping_file
from crosscodex_ingestion.structured import StructuredLimits, TreeNode
from tests.fixtures.layout.mapping_checks import oracle_text
from tests.fixtures.layout.mapping_expectations import (
    ASVS_LEVEL_EXCEPTIONS,
    ASVS_LOST_IDS,
    ASVS_TEXT_EXCEPTIONS,
    NIST53B_BASELINE_EXCEPTIONS,
    NIST53B_LOST_IDS,
    NIST53B_TITLE_EXCEPTIONS,
)
from tests.fixtures.lfs import read_lfs_fixture

FIXTURES = Path(__file__).parent.parent / "fixtures"
DOCUMENTS = FIXTURES / "documents"
LAYOUTS = FIXTURES / "layout"
TEST_MAPPINGS = FIXTURES / "mappings"
SHIPPED_MAPPINGS = Path(__file__).parent.parent.parent / "src" / "crosscodex_ingestion" / "mappings"
ASVS_PDF = SHIPPED_MAPPINGS / "owasp-asvs-5.0.0-pdf.yaml"
NIST53B_PDF = SHIPPED_MAPPINGS / "nist-sp800-53b-pdf.yaml"
LIMITS = StructuredLimits.from_settings(IngestionSettings())
NIST53B_BASELINES = ["privacy_baseline", "low", "moderate", "high"]


@functools.cache
def _mapping(path: Path) -> Mapping:
    return load_mapping_file(path)


@functools.cache
def _layout(case: str) -> list[dict[str, Any]]:
    doc = DoclingDocument.model_validate(json.loads((LAYOUTS / case / "docling.json").read_text(encoding="utf-8")))
    return extract_elements(doc, None, "pdf").elements


@functools.cache
def _converted(path: Path, format_hint: str) -> list[dict[str, Any]]:
    """Layout elements of a committed HTML or DOCX document, converted as the worker does (no models needed).

    Binary fixtures are in Git LFS, so every document is read through read_lfs_fixture first.
    """
    read_lfs_fixture(path)
    profiles = load_html_profiles("").profiles
    converter = build_document_converter(format_hint, "", html_backend_for(profiles), "docling_parse")
    return extract_elements(converter.convert(path).document, None, format_hint).elements


def _apply(elements: list[dict[str, Any]], mapping: Mapping) -> MappingResult:
    return apply_mapping(elements, mapping.document, mapping.patterns, LIMITS)


def _nodes(roots: list[TreeNode]) -> dict[str, tuple[TreeNode, str | None]]:
    """Every node by ID, with its parent's ID, in document order."""
    nodes: dict[str, tuple[TreeNode, str | None]] = {}
    stack: list[tuple[TreeNode, str | None]] = [(root, None) for root in reversed(roots)]
    while stack:
        node, parent = stack.pop()
        nodes[node.id] = (node, parent)
        stack.extend((child, node.id) for child in reversed(node.children))
    return nodes


def _oracle(case: str) -> dict[str, Any]:
    oracle: dict[str, Any] = json.loads((LAYOUTS / case / "oracle.json").read_text(encoding="utf-8"))
    return oracle


def _summary(nodes: dict[str, tuple[TreeNode, str | None]]) -> list[tuple[Any, ...]]:
    """(id, parent, title, SHA-256 of the UTF-8 text, text length) of each node; a node without text has ""."""
    rows = []
    for node_id, (node, parent) in nodes.items():
        text = node.text or ""
        rows.append((node_id, parent, node.title, hashlib.sha256(text.encode()).hexdigest(), len(text)))
    return rows


# ---- OWASP ASVS 5.0.0 through owasp-asvs-5.0.0-pdf (pypdfium2) ----

ASVS_MAPPING_EXCERPT = "owasp-asvs-5.0.0-mapping-excerpt"
ASVS_EXCERPT_PYPDFIUM2 = "owasp-asvs-5.0.0-excerpt-pypdfium2"


@functools.cache
def _asvs() -> MappingResult:
    return _apply(_layout(ASVS_MAPPING_EXCERPT), _mapping(ASVS_PDF))


def test_asvs_excerpt_ids_and_parents_equal_the_oracle() -> None:
    oracle = _oracle(ASVS_MAPPING_EXCERPT)
    nodes = _nodes(_asvs().roots)
    assert set(nodes) == set(oracle) - ASVS_LOST_IDS
    assert {i: parent for i, (_, parent) in nodes.items()} == {i: oracle[i]["parent"] for i in nodes}


def test_asvs_excerpt_groups_and_titles() -> None:
    oracle = _oracle(ASVS_MAPPING_EXCERPT)
    mapping = _mapping(ASVS_PDF)
    nodes = _nodes(_asvs().roots)
    groups = {i for i, record in oracle.items() if "title" in record}
    assert {i for i, (node, _) in nodes.items() if node.role == "group"} == groups
    assert {i: nodes[i][0].title for i in groups} == {i: oracle_text(oracle[i]["title"], mapping) for i in groups}


def test_asvs_excerpt_levels_equal_the_oracle() -> None:
    oracle = _oracle(ASVS_MAPPING_EXCERPT)
    nodes = _nodes(_asvs().roots)
    requirements = [i for i, record in oracle.items() if "level" in record and i in nodes]
    expected = {i: ASVS_LEVEL_EXCEPTIONS.get(i, oracle[i]["level"]) for i in requirements}
    assert {i: nodes[i][0].properties.get("level") for i in requirements} == expected


def test_asvs_excerpt_texts_equal_the_oracle_except_pinned() -> None:
    oracle = _oracle(ASVS_MAPPING_EXCERPT)
    mapping = _mapping(ASVS_PDF)
    nodes = _nodes(_asvs().roots)
    requirements = [i for i, record in oracle.items() if "text" in record and i in nodes]
    exceptions = {i: text for i, text in ASVS_TEXT_EXCEPTIONS.items() if i in requirements}
    assert exceptions, "the excerpt must hold some of the pinned text exceptions for this spec to bind them"
    expected = {i: exceptions.get(i, oracle_text(oracle[i]["text"], mapping)) for i in requirements}
    assert {i: nodes[i][0].text for i in requirements} == expected


def test_asvs_excerpt_drops_nothing() -> None:
    assert (_asvs().dropped, _asvs().rows_dropped) == ([], False)


def test_asvs_excerpt_starting_mid_chapter_fails_closed() -> None:
    # The layout-repair excerpt starts on page 66, inside V10 (page 62) and V10.3 (page 65): two rows and the
    # V10.4 heading name a parent the excerpt lacks, and V10.4 and its requirements then sit at group depth.
    with pytest.raises(DocumentMappingError) as excinfo:
        _apply(_layout(ASVS_EXCERPT_PYPDFIUM2), _mapping(ASVS_PDF))

    missing = Problem("missing_prefix_parent", selector="document.parent")
    assert excinfo.value.count == 34
    assert [p.code for p in excinfo.value.problems] == [
        "missing_prefix_parent",
        "group_without_children",
        "missing_prefix_parent",
        "group_without_children",
        "missing_prefix_parent",
        *["group_without_children"] * 15,
    ]
    assert [p for p in excinfo.value.problems if p.code == missing.code] == [
        Problem(missing.code, missing.selector, Location(page=1, table=1, row=1)),
        Problem(missing.code, missing.selector, Location(page=1, table=1, row=2)),
        Problem(missing.code, missing.selector, Location(page=1, heading=1)),
    ]


# ---- NIST SP 800-53B through nist-sp800-53b-pdf (docling_parse) ----

NIST53B_MAPPING_EXCERPT = "nist-sp800-53b-mapping-excerpt"
# The excerpt's pages are SP 800-53B pages 50-52: PL (a header_rows=1 part), PM's 5-column part, its 6-column
# continuation (a split layout repair cannot rejoin), and the PL/PM family boundary.
NIST53B_FAMILIES = {"3.12": ("PLANNING", "PL"), "3.13": ("PROGRAM MANAGEMENT", "PM")}


@functools.cache
def _nist53b() -> MappingResult:
    return _apply(_layout(NIST53B_MAPPING_EXCERPT), _mapping(NIST53B_PDF))


def test_nist53b_excerpt_ids_equal_the_oracle() -> None:
    oracle = _oracle(NIST53B_MAPPING_EXCERPT)
    nodes = _nodes(_nist53b().roots)
    # The excerpt holds none of the IDs the pinned Docling makes the mapping lose (IA-2(6), SC-45(1), SC-45(2)).
    assert not set(oracle) & NIST53B_LOST_IDS
    assert set(nodes) == set(oracle) | set(NIST53B_FAMILIES)


def test_nist53b_excerpt_drops_only_the_leaked_header_row() -> None:
    # The page-51 5-column part is read by document.tables[1], so no `table` entry remains.
    assert _nist53b().dropped == [
        {
            "type": "row",
            "page": 1,
            "reason": "row 1 of table 1 repeats the ID column header of document.tables[0]; removed as a header row",
            "cause": "rejoin_header",
        },
    ]
    # A header row is not lost content, so the excerpt, read completely, sets no warning.
    assert not _nist53b().rows_dropped


def test_nist53b_mapping_without_its_five_column_shape_still_drops_the_part_whole() -> None:
    # The behaviour before the second shape: document.tables[0] skips the 5-column PM table and drops it.
    # It shows what document.tables[1] buys.
    document = copy.deepcopy(_mapping(NIST53B_PDF).document)
    document["document"]["tables"] = document["document"]["tables"][:1]
    six_only = Mapping.from_document(document, "0" * 64, "test")

    result = _apply(_layout(NIST53B_MAPPING_EXCERPT), six_only)

    tables = [e for e in result.dropped if e["type"] == "table"]
    assert [(e["page"], e["cause"], e["body_row_count"]) for e in tables] == [(2, "unreadable", 31)]
    assert {i for i in _nodes(result.roots) if i.startswith("PM-")} == {
        "PM-28",
        "PM-29",
        "PM-30",
        "PM-30(1)",
        "PM-31",
        "PM-32",
    }  # the 6-column continuation on page 52 only


def test_nist53b_mapping_fails_closed_when_no_table_is_read_at_five_columns() -> None:
    # document.tables[1] is a selector like any other: a converter that reads the PM table at 6 columns, or an
    # excerpt without it, fails the conversion instead of reading the table through document.tables[0].
    layout = copy.deepcopy(_layout(NIST53B_MAPPING_EXCERPT))
    tables = [e for e in layout if e["type"] == "table"]
    five = [e for e in tables if len(e["cells"][0]) == 5]
    assert len(five) == 1
    layout.remove(five[0])

    with pytest.raises(DocumentMappingError) as excinfo:
        _apply(layout, _mapping(NIST53B_PDF))

    assert excinfo.value.problems == [
        Problem("table_rule_unmatched", selector="document.tables[1]", total=len(tables) - 1)
    ]


def test_nist53b_mapping_fails_closed_when_the_converter_reads_the_pm_table_at_six_columns() -> None:
    # A converter upgrade that reads the PM table correctly gives it separate MOD and HIGH columns. The first
    # shape then claims it and document.tables[1] matches nothing, so the conversion fails instead of reading
    # the block cell's words into the baselines.
    layout = copy.deepcopy(_layout(NIST53B_MAPPING_EXCERPT))
    tables = [e for e in layout if e["type"] == "table"]
    (five,) = [e for e in tables if len(e["cells"][0]) == 5]
    first, second, *body = five["cells"]
    five["cells"] = [
        [*first, first[-1]],
        [*second[:-1], *second[-1].split(" ")],
        *[[*row, ""] for row in body],
    ]

    with pytest.raises(DocumentMappingError) as excinfo:
        _apply(layout, _mapping(NIST53B_PDF))

    assert excinfo.value.problems == [Problem("table_rule_unmatched", selector="document.tables[1]", total=len(tables))]


def test_nist53b_excerpt_parents() -> None:
    nodes = _nodes(_nist53b().roots)
    families = {i: (node.title, node.role, parent) for i, (node, parent) in nodes.items() if i in NIST53B_FAMILIES}
    assert families == {i: (title, "group", None) for i, (title, _) in NIST53B_FAMILIES.items()}
    for node_id, (node, parent) in nodes.items():
        if node_id in NIST53B_FAMILIES:
            continue
        assert node.role == "control"
        if "(" in node_id:
            assert parent == node_id.partition("(")[0]
        else:
            assert parent is not None
            assert node_id.split("-")[0] == NIST53B_FAMILIES[parent][1]


def test_nist53b_excerpt_titles_and_baselines_equal_the_oracle_except_pinned() -> None:
    oracle = _oracle(NIST53B_MAPPING_EXCERPT)
    mapping = _mapping(NIST53B_PDF)
    nodes = {i: node for i, (node, _) in _nodes(_nist53b().roots).items() if i in oracle}
    for node_id, node in nodes.items():
        expected_title = NIST53B_TITLE_EXCEPTIONS.get(node_id, oracle_text(oracle[node_id]["title"], mapping))
        if node_id in NIST53B_TITLE_EXCEPTIONS:
            assert node.title == expected_title
        else:
            assert node.title is not None
            assert node.title.casefold() == expected_title.casefold()
    expected = {
        i: {
            **{p: oracle_text(oracle[i][p], mapping) for p in NIST53B_BASELINES},
            **NIST53B_BASELINE_EXCEPTIONS.get(i, {}),
        }
        for i in nodes
    }
    assert {i: {p: node.properties.get(p) for p in NIST53B_BASELINES} for i, node in nodes.items()} == expected
    assert any(i in NIST53B_BASELINE_EXCEPTIONS for i in nodes), "the excerpt must hold pinned baseline exceptions"


# ---- Line and drop rules on real HTML documents (test mappings in tests/fixtures/mappings) ----

GDPR_DEFINITIONS = [
    ("1", None, "personal data", "125397cf51dd728b21b5970412e68149b4bb1d1ace9ec9833efcd81acbf2db3e", 449),
    ("2", None, "processing", "05f4248680fb05fd6e7bfabba6f9496998a7b920778d82b6fb892796fe1e0c4c", 399),
    ("3", None, "restriction of processing", "7b5cc29835b9bf70b391242d7255fc679c6c53cf29d198a1b3bd15f9796d7728", 98),
    ("4", None, "profiling", "7e26238a9b2cdf3a1a0cd66e1bd44aa2ff8546d3201cb80b2daa9da47a89ff3e", 367),
    ("5", None, "pseudonymisation", "8113ebd69794f42d1eb91df03407d3f0e61267c318eb1fab991645d7736cc4da", 393),
    ("6", None, "filing system", "1585676b6f8519ec7b271e8b25f3b907983d58675cbb14b8511454eb81b037fe", 181),
    ("7", None, "controller", "dee4dd1e813902c42fe0613549333798a49618bf05a636ab3249a21b2b09ab57", 382),
    ("8", None, "processor", "482543edb7b250c813051b606876d89e156f9d3f2d354fb005d7419d290569ae", 130),
    ("9", None, "recipient", "07ff9fab9914d3639aab836ac9032b619d82b3d19d25218b8a5fe788fed9570e", 496),
    ("10", None, "third party", "750bc9a0b2921bbc29cdd4e2d0261ef05c1e3579134dcd41fcd4fd59b7fddf4e", 233),
    ("11", None, "consent", "0c7caccc123f1a62d83b8d4c37473d9659961dad44c49e8399769f0e3f1bd974", 266),
    ("12", None, "personal data breach", "e939e199720e3236ffeb63ae88e19a630eeddb0b045de599f6c351d978b446a7", 195),
    ("13", None, "genetic data", "7073afcefad46efc4efe3c8e82819bc0e8515a2fded65fc599cb76bbbc6e8172", 299),
    ("14", None, "biometric data", "d0962babd14549faca1bf14510ca4580082205b52e527e7e7f8690f36e3f1572", 274),
    ("15", None, "data concerning health", "8ffe9cd2b6664e6eca6cb54564af7865a1ee5c806399e3ed36af241c3f918f17", 187),
    ("16", None, "main establishment", "4f3f63d315c001645b6426ed20cee7c25ce44b92a45081a6864c33c8296e5721", 930),
    ("17", None, "representative", "b39be86f6de47b1b7754eec201c14beedc632a377b0fdd60a61cd9547850792b", 244),
    ("18", None, "enterprise", "56ea431d0e60dff8292053c10a601b2c6aef0d1e8cac3206bbe561fb2927e052", 178),
    ("19", None, "group of undertakings", "660b81003ae50ea52963b3000a021eabdeb07fc7d7b937ae468cddf101b45dc9", 64),
    ("20", None, "binding corporate rules", "3c18fa6be8f95b6b99e9e574e6ce1216e8d4fdf490c926c582128f90b15aace6", 343),
    ("21", None, "supervisory authority", "efd0fc67a170d3def9f24bb97ffc79ca11c262525a91cf2a269535096f73900f", 100),
    (
        "22",
        None,
        "supervisory authority concerned",
        "344745603b8a882b7f7613de88d01a830958a5f10adf8da24d182cb6ac120619",
        437,
    ),
    ("23", None, "cross-border processing", "24ad8bc36e8dba2e8c8a11718a0fa31cb13e9158b52e44716d38238e45ad9b04", 534),
    (
        "24",
        None,
        "relevant and reasoned objection",
        "c1e77d0b77e359ce98da8ee6d0fe7a4a7fda9bbabd2577cd8b380ccdfbcda301",
        420,
    ),
    (
        "25",
        None,
        "information society service",
        "01ef5e613dbdac01377db5340a25b514862afbea2262e8a433ee3fb9e2617e06",
        135,
    ),
    ("26", None, "international organisation", "e0352303f55005d0e68774fdcfb7c131a6b2202ee4414f870ab3eacb4522a9c7", 188),
]
NIS2_ARTICLE_2 = [
    ("Article 2", None, "Scope", "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855", 0),
    ("1", "Article 2", None, "90ad427774ca116c28b49b61e182fac0dfca0dd9913532790cba58df915efd3f", 472),
    ("2", "Article 2", None, "6cef01fb8b3a62f1380b621731e6d26b3166e28b2949e7661da6f57c1a35abde", 1418),
    ("3", "Article 2", None, "17fdd3561a60f55cd2496d901b17567a5bf444d377ffe851224af31d206ee3b7", 124),
    ("4", "Article 2", None, "a8990276f94fd83f7e8c4aa6ab5aaebe91cea8195d3045304635d2bdb4950dc6", 105),
    ("5", "Article 2", None, "14a8ac8dfe66de53b2c07a372b60f268e17adbfea69fe613548fd05c7fe24d84", 201),
    ("6", "Article 2", None, "b0799bf3108c1963160f6bfa03a08f7b32cb920e8e387ddec81867185a56776b", 258),
    ("7", "Article 2", None, "b15b646cf2cb4aee64e888dc4cf6d4bb7feefe9914fab14129ce86fe1c28bde4", 264),
    ("8", "Article 2", None, "16c525fcd1a47f4fcd512319020afdcd828ce078a9be2e7d72d6feec5b14d6b7", 830),
    ("9", "Article 2", None, "4b202c874e0469e967e9a4141a70442d4eb008df735398a49622297fc86172b0", 84),
    ("10", "Article 2", None, "8101add2f5c288b1cae06207ee7eb4972d86782d1699e1329ecba99f4cf29183", 171),
    ("11", "Article 2", None, "2979173df72c23ee0a37ae6f28d56e698c82768efdb5e0eb63f2ec79bf1515c8", 220),
    ("12", "Article 2", None, "f133fb89b8219e185d72bc8741e19f84ca7a75df8d525e07066de62d46e37961", 214),
    ("13", "Article 2", None, "784e8aa5460e724294bae1343ba629a4e129c1ee36e0b65e8a955dc0d06dc189", 608),
    ("14", "Article 2", None, "94106b4ba39dea4b8aa97bec6c2a3e9aaf113856d163913897f96d5aac41b3a2", 1294),
]

# NIS2 numbers paragraphs afresh in every article, and a line ID cannot be qualified by its heading, so a lines
# rule can read one article's paragraphs only: two articles give duplicate_id. The test mapping therefore drops
# Article 1 and the annexes and reads Article 2 (a known limitation, recorded as a follow-up of #42).
NIS2_DROPPED = [
    {
        "type": "section",
        "page": None,
        "reason": f"section matched document.drop.sections[{i}]; {n} layout elements removed, its heading included",
        "cause": "declared_drop",
    }
    for i, n in ((0, 7), (1, 7), (1, 2))
]


def test_gdpr_definitions_through_a_line_rule_with_titles() -> None:
    result = _apply(
        _converted(DOCUMENTS / "eurlex-gdpr-32016R0679.html", "html"),
        _mapping(TEST_MAPPINGS / "eurlex-gdpr-definitions-html.yaml"),
    )

    nodes = _nodes(result.roots)
    assert _summary(nodes) == GDPR_DEFINITIONS
    assert {node.role for node, _ in nodes.values()} == {"control"}
    assert (result.dropped, result.rows_dropped) == ([], False)


def test_nis2_article_2_through_line_and_drop_rules() -> None:
    result = _apply(
        _converted(DOCUMENTS / "eurlex-nis2-32022L2555.html", "html"),
        _mapping(TEST_MAPPINGS / "eurlex-nis2-article-2-html.yaml"),
    )

    assert _summary(_nodes(result.roots)) == NIS2_ARTICLE_2
    assert (result.dropped, result.rows_dropped) == (NIS2_DROPPED, False)


# ---- Line rules on a DOCX and a TXT document ----


def test_numbered_docx_through_heading_and_line_rules() -> None:
    result = _apply(
        _converted(DOCUMENTS / "numbered-lines.docx", "docx"), _mapping(TEST_MAPPINGS / "numbered-lines-docx.yaml")
    )

    nodes = _nodes(result.roots)
    assert [(i, parent, node.role, node.title, node.text) for i, (node, parent) in nodes.items()] == [
        ("1", None, "group", "Access Control", None),
        ("1.1", "1", "control", None, "Define the types of system accounts allowed and prohibited."),
        (
            "1.2",
            "1",
            "control",
            None,
            "Review accounts for compliance with account management requirements. "
            "Reviews are recorded and kept for one year.",
        ),
        ("2", None, "group", "Audit Logging", None),
        ("2.1", "2", "control", None, "Log access events with user identification and timestamp."),
    ]
    assert result.dropped == []


async def test_sample_txt_through_a_line_rule_in_the_real_worker() -> None:
    mapping = _mapping(TEST_MAPPINGS / "sample-sections-txt.yaml")

    result = await convert_document(
        str(DOCUMENTS / "sample.txt"),
        "txt",
        IngestionSettings(),
        load_html_profiles(""),
        MappingRegistry({mapping.id: mapping}),
        mapping=mapping,
    )

    assert result["metadata"]["structure_method"] == "mapping"
    assert [(e["id"], e["title"], e["text"]) for e in result["elements"]] == [
        ("1", "Introduction", "This document provides guidance for compliance requirements."),
        ("2", "Access Control", "Organizations shall implement access control mechanisms."),
        ("3", "Audit Logging", "All access events must be logged and monitored."),
    ]


# ---- Committed sources (Git LFS) ----

COMMITTED_SOURCES = {
    DOCUMENTS / "nist-sp800-53b.pdf": "8a9dae903c2e4924d7b67c246faa32757d15f9731abb85922fad63f9ea0e02fa",
    FIXTURES / "structured" / "sp800-53b-control-baselines.xlsx": (
        "0b6c2bfe0ffc9f3a7af9a5bad9375cf1b7ac5fb19402109a5bb41e3bba950335"
    ),
    DOCUMENTS
    / "nist-sp800-53b-mapping-excerpt.pdf": "c161fa1b748650dc85bfe028e8788c765a375f6cb2acda42309964a52c406cf0",
    DOCUMENTS
    / "owasp-asvs-5.0.0-mapping-excerpt.pdf": "cdbdb77307a54b291ddda67c98ecd6e2bc3d8ea6942e542131de413f6c077ff6",
}


@pytest.mark.parametrize("path", list(COMMITTED_SOURCES), ids=lambda path: path.name)
def test_committed_source_matches_its_pinned_sha256(path: Path) -> None:
    assert hashlib.sha256(read_lfs_fixture(path)).hexdigest() == COMMITTED_SOURCES[path]


def test_an_lfs_pointer_fails_with_the_remedy(tmp_path: Path) -> None:
    pointer = tmp_path / "source.pdf"
    pointer.write_text("version https://git-lfs.github.com/spec/v1\noid sha256:" + "0" * 64 + "\nsize 1\n")

    with pytest.raises(pytest.fail.Exception) as excinfo:
        read_lfs_fixture(pointer)

    assert str(excinfo.value) == f"{pointer} is a Git LFS pointer, not the file: run `git lfs pull`"


def test_a_converted_document_that_is_an_lfs_pointer_fails_with_the_remedy(tmp_path: Path) -> None:
    pointer = tmp_path / "numbered-lines.docx"
    pointer.write_text("version https://git-lfs.github.com/spec/v1\noid sha256:" + "0" * 64 + "\nsize 1\n")

    with pytest.raises(pytest.fail.Exception) as excinfo:
        _converted(pointer, "docx")

    assert str(excinfo.value) == f"{pointer} is a Git LFS pointer, not the file: run `git lfs pull`"


def test_a_real_file_is_read_whole(tmp_path: Path) -> None:
    source = tmp_path / "source.pdf"
    source.write_bytes(b"%PDF-1.7 version https://git-lfs.github.com/spec/v1")

    assert read_lfs_fixture(source) == source.read_bytes()
