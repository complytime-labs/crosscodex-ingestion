"""Unit tests for the structured output schema and its validation."""

import json
import re
from importlib.resources import files

import pytest
from jsonschema import Draft202012Validator

from crosscodex_ingestion.output_schema import SCHEMA_VERSION, OutputSchemaError, validate_output
from crosscodex_ingestion.quality import measure_structure
from crosscodex_ingestion.structured import TreeNode, emit_elements
from tests.unit.output_samples import conforming_output, document_output, structured_output, unstructured_output
from tests.unit.redos_helpers import assert_linear_in_child, measure_factors


def _violation(output: dict) -> OutputSchemaError:
    with pytest.raises(OutputSchemaError) as excinfo:
        validate_output(output)
    return excinfo.value


def _at_version(output: dict, version: str) -> dict:
    """*output* declared as *version*, without the fields added after it: structure_method (1.4),
    structure.table_rejoin_count (1.5), and the cause and body_row_count of dropped entries (1.7)."""
    output["schema_version"] = version
    if version not in ("1.7", "1.8"):
        for entry in output["metadata"]["dropped"]:
            entry.pop("cause", None)
            entry.pop("body_row_count", None)
    if version not in ("1.5", "1.6", "1.7", "1.8"):
        output["metadata"].get("structure", {}).pop("table_rejoin_count", None)
    if version not in ("1.4", "1.5", "1.6", "1.7", "1.8"):
        output["metadata"].pop("structure_method")
    return output


class TestShippedSchema:
    def test_schema_is_package_data_and_a_valid_draft_2020_12_schema(self):
        schema = json.loads(files("crosscodex_ingestion").joinpath("schemas/structured-output-v1.json").read_text())

        Draft202012Validator.check_schema(schema)
        assert SCHEMA_VERSION in schema["properties"]["schema_version"]["enum"]

    def test_schema_version_is_major_dot_minor(self):
        major, minor = SCHEMA_VERSION.split(".")
        assert major == "1"
        assert minor.isdigit()

    def test_the_v1_file_accepts_every_released_1x_version(self):
        """One file per major: outputs stored under an earlier 1.x keep validating after a minor release."""
        schema = json.loads(files("crosscodex_ingestion").joinpath("schemas/structured-output-v1.json").read_text())
        released = schema["properties"]["schema_version"]["enum"]

        assert all(v.split(".")[0] == "1" and v.split(".")[1].isdigit() for v in released)
        for version in released:
            validate_output(_at_version(conforming_output(), version))


class TestConformingOutput:
    def test_conforming_output_passes(self):
        validate_output(conforming_output())

    def test_every_element_type_and_dropped_entry_passes(self):
        output = conforming_output()
        output["elements"] += [
            {
                "element_id": "e-003",
                "type": "list_item",
                "content": "Item",
                "page": None,
                "level": None,
                "parent_id": "e-001",
                "style": {},
            },
            {
                "element_id": "e-004",
                "type": "table",
                "content": "| a |\n|---|\n| 1 |",
                "page": 2,
                "level": None,
                "parent_id": None,
                "style": {},
            },
            {
                "element_id": "e-005",
                "type": "heading",
                "content": "Deep",
                "page": 2,
                "level": 100,
                "parent_id": "e-001",
                "style": {},
            },
        ]
        output["metadata"]["element_count"] = 5
        output["metadata"]["dropped"] = [
            {"type": "table", "page": 3, "reason": "table export failed (ValueError)", "cause": "export_failed"}
        ]

        validate_output(output)

    def test_empty_document_passes(self):
        output = conforming_output()
        output["elements"] = []
        output["metadata"].update(element_count=0, page_count=None)

        validate_output(output)


class TestSchemaViolations:
    @pytest.mark.parametrize("blank", ["", "   ", "\n\t"])
    def test_blank_heading_is_rejected_and_named(self, blank):
        output = conforming_output()
        output["elements"][0]["content"] = blank

        error = _violation(output)

        assert error.violations[0].element_index == 0
        assert error.violations[0].element_id == "e-001"
        assert "elements[0] (element_id 'e-001').content" in str(error)

    @pytest.mark.parametrize("level", [0, 101, None, "1"])
    def test_heading_level_outside_1_to_100_is_rejected(self, level):
        output = conforming_output()
        output["elements"][0]["level"] = level

        error = _violation(output)

        assert error.violations[0].element_id == "e-001"
        assert ".level" in str(error)

    def test_level_on_a_non_heading_is_rejected(self):
        output = conforming_output()
        output["elements"][1]["level"] = 2

        error = _violation(output)

        assert error.violations[0].element_id == "e-002"
        assert ".level" in str(error)

    def test_unknown_element_type_is_rejected(self):
        output = conforming_output()
        output["elements"][1]["type"] = "text"

        assert _violation(output).violations[0].element_index == 1

    def test_missing_field_is_rejected(self):
        output = conforming_output()
        del output["elements"][1]["parent_id"]

        assert "'parent_id' is a required property" in str(_violation(output))

    def test_unknown_field_is_rejected_by_the_producer_schema(self):
        """The service's own output must match the schema exactly; consumers are the ones who ignore extras."""
        output = conforming_output()
        output["elements"][0]["colour"] = "red"

        assert "unexpected property 'colour'" in str(_violation(output))

    def test_wrong_schema_version_is_rejected(self):
        output = conforming_output()
        output["schema_version"] = "0.9"

        error = _violation(output)

        assert error.violations[0].element_index is None
        assert "schema_version" in str(error)

    def test_dropped_entry_needs_a_reason(self):
        output = conforming_output()
        output["metadata"]["dropped"] = [{"type": "table", "page": 3, "reason": " ", "cause": "export_failed"}]

        assert "metadata.dropped[0].reason" in str(_violation(output))

    def test_message_does_not_echo_document_text(self):
        """Element content is tenant data; it must not end up in errors, logs or audit events."""
        output = conforming_output()
        output["elements"][1]["content"] = {"secret": "Confidential paragraph"}

        assert "Confidential paragraph" not in str(_violation(output))

    @pytest.mark.parametrize("hostile", ["Confidential paragraph", "e-001\n", "e-" + "1" * 40, ""])
    def test_element_id_outside_the_generated_form_is_rejected_and_not_quoted(self, hostile):
        output = conforming_output()
        output["elements"][1]["element_id"] = hostile

        error = _violation(output)

        assert error.violations[0].element_index == 1
        assert error.violations[0].element_id is None
        assert "elements[1].element_id" in str(error)
        if hostile:
            assert hostile not in str(error)

    def test_parent_id_outside_the_generated_form_is_rejected_and_not_quoted(self):
        output = conforming_output()
        output["elements"][1]["parent_id"] = "Confidential parent"

        error = _violation(output)

        assert "elements[1] (element_id 'e-002').parent_id" in str(error)
        assert "Confidential" not in str(error)

    def test_unexpected_property_with_a_non_identifier_name_is_not_quoted(self):
        output = conforming_output()
        output["elements"][0]["Confidential Key!"] = 1

        error = _violation(output)

        assert "unexpected property" in str(error)
        assert "Confidential" not in str(error)

    def test_every_violation_is_collected_in_document_order(self):
        output = conforming_output()
        output["elements"][1]["content"] = ""
        output["elements"][0]["content"] = ""

        error = _violation(output)

        assert [v.element_index for v in error.violations] == [0, 1]
        assert "(and 1 more)" in str(error)


class TestReferenceViolations:
    """JSON Schema can't relate one element to another, so validate_output checks references itself."""

    def test_dangling_parent_id_is_rejected(self):
        output = conforming_output()
        output["elements"][1]["parent_id"] = "e-999"

        error = _violation(output)

        assert error.violations[0].element_index == 1
        assert error.violations[0].element_id == "e-002"
        assert "'e-999' is not the element_id of an earlier element" in str(error)

    def test_parent_id_naming_a_later_element_is_rejected(self):
        output = conforming_output()
        output["elements"][0]["parent_id"] = "e-002"

        assert _violation(output).violations[0].element_index == 0

    def test_element_cannot_be_its_own_parent(self):
        output = conforming_output()
        output["elements"][1]["parent_id"] = "e-002"

        assert _violation(output).violations[0].element_index == 1

    def test_duplicate_element_id_is_rejected(self):
        output = conforming_output()
        output["elements"][1]["element_id"] = "e-001"
        output["elements"][1]["parent_id"] = None

        error = _violation(output)

        assert error.violations[0].element_index == 1
        assert "duplicates" in str(error)

    @pytest.mark.parametrize("count", [0, 3])
    def test_element_count_must_equal_the_number_of_elements(self, count):
        output = conforming_output()
        output["metadata"]["element_count"] = count

        error = _violation(output)

        assert error.violations[0].location == "metadata.element_count"
        assert error.violations[0].element_index is None
        assert "2" in error.violations[0].reason


class TestStructuredSourceFields:
    """Schema 1.1 adds source ids, titles, properties and metadata.source, all optional."""

    def test_this_service_emits_1_8(self):
        assert SCHEMA_VERSION == "1.8"

    def test_structured_output_passes(self):
        validate_output(structured_output())

    def test_an_output_without_the_new_fields_still_passes(self):
        output = _at_version(conforming_output(), "1.0")
        for element in output["elements"]:
            for field in ("id", "role", "title", "text", "properties"):
                del element[field]

        validate_output(output)

    def test_heading_without_an_id_cannot_carry_a_title(self):
        output = structured_output()
        output["elements"][0]["id"] = None
        output["elements"][0]["title"] = "Password Security"

        assert _violation(output).violations[0].element_index == 0

    @pytest.mark.parametrize("blank", ["", "   "])
    def test_blank_source_id_is_rejected(self, blank):
        output = structured_output()
        output["elements"][2]["id"] = blank

        assert _violation(output).violations[0].location.startswith("elements[2]")

    def test_property_values_must_be_strings(self):
        output = structured_output()
        output["elements"][2]["properties"]["level"] = 1

        assert _violation(output).violations[0].element_index == 2

    def test_property_names_must_be_identifiers(self):
        output = structured_output()
        output["elements"][2]["properties"] = {"Level 1": "x"}

        assert _violation(output).violations[0].element_index == 2

    def test_metadata_source_kind_must_be_structured(self):
        output = structured_output()
        output["metadata"]["source"]["kind"] = "document"

        assert _violation(output).violations[0].location.startswith("metadata.source")

    def test_mapping_sha256_must_be_a_hex_digest(self):
        output = structured_output()
        output["metadata"]["source"]["mapping"]["sha256"] = "not-a-digest"

        assert _violation(output).violations[0].location == "metadata.source.mapping.sha256"

    def test_duplicate_source_id_is_rejected_without_quoting_it(self):
        output = structured_output()
        output["elements"][2]["id"] = "V6.2"

        error = _violation(output)

        assert error.violations[0].element_index == 2
        assert error.violations[0].location == "elements[2] (element_id 'e-003').id"
        assert "elements[0]" in error.violations[0].reason
        assert "V6.2" not in str(error)

    def test_null_source_ids_may_repeat(self):
        output = structured_output()
        output["elements"][2]["id"] = None
        for field in ("role", "text"):
            del output["elements"][2][field]

        validate_output(output)


class TestElementRoles:
    """Schema 1.3 adds role, text and a nullable title on elements that have a source id."""

    def test_1_3_structured_output_validates(self):
        output = _at_version(structured_output(), "1.3")
        assert {e.get("role") for e in output["elements"] if e.get("id")} == {"control"}

        validate_output(output)

    def test_role_outside_enum_is_rejected(self):
        output = structured_output()
        output["elements"][2]["role"] = "part"

        assert _violation(output).violations[0].element_index == 2

    @pytest.mark.parametrize(("field", "value"), [("role", "group"), ("text", "Some text.")])
    @pytest.mark.parametrize("id_state", ["absent", "null"])
    def test_role_and_text_need_a_string_id(self, field, value, id_state):
        output = structured_output()
        leaf = output["elements"][1]  # the sample's paragraph with id None
        if id_state == "absent":
            del leaf["id"]
        leaf[field] = value

        assert _violation(output).violations[0].element_index == 1

    def test_heading_with_id_may_have_a_title(self):
        output = structured_output()
        output["elements"][0]["title"] = "Password Security"

        validate_output(output)

    def test_heading_without_id_and_with_title_is_rejected(self):
        output = structured_output()
        del output["elements"][0]["id"]
        output["elements"][0]["title"] = "Password Security"

        assert _violation(output).violations[0].element_index == 0

    @pytest.mark.parametrize("field", ["title", "text"])
    def test_title_and_text_may_be_null(self, field):
        output = structured_output()
        output["elements"][2][field] = None

        validate_output(output)

    @pytest.mark.parametrize("field", ["title", "text"])
    @pytest.mark.parametrize("blank", ["", "  "])
    def test_title_and_text_may_not_be_blank(self, field, blank):
        output = structured_output()
        output["elements"][2][field] = blank

        assert _violation(output).violations[0].element_index == 2

    def test_1_2_output_with_ids_and_no_role_validates(self):
        output = _at_version(structured_output(), "1.2")
        for element in output["elements"]:
            for field in ("role", "text", "title"):
                element.pop(field, None)

        validate_output(output)

    @pytest.mark.parametrize("version", ["5.0.0", None])
    def test_catalog_version_is_nullable(self, version):
        output = structured_output()
        output["metadata"]["source"]["catalog_version"] = version

        validate_output(output)

    @pytest.mark.parametrize("blank", ["", "  "])
    def test_blank_catalog_version_is_rejected(self, blank):
        output = structured_output()
        output["metadata"]["source"]["catalog_version"] = blank

        assert _violation(output).violations[0].location.startswith("metadata.source")


class TestStructureFields:
    """Schema 1.2 adds optional metadata.structure and metadata.html_profile."""

    def test_structure_and_html_profile_validate(self):
        output = conforming_output()
        output["metadata"]["structure"] = measure_structure(output["elements"])
        output["metadata"]["html_profile"] = {"id": "eur-lex-oj", "sha256": "0" * 64}

        validate_output(output)

    @pytest.mark.parametrize("version", ["1.0", "1.1", "1.2"])
    def test_older_versions_still_validate(self, version):
        validate_output(_at_version(conforming_output(), version))

    @pytest.mark.parametrize(
        "mutate",
        [
            lambda m: m["structure"].update(heading_count=-1),
            lambda m: m["structure"].update(warnings=[3]),
            lambda m: m["structure"].update(warnings=["No-Headings"]),
            lambda m: m["structure"].update(ratio=0.5),
            lambda m: m["structure"].pop("warnings"),
            lambda m: m["html_profile"].pop("sha256"),
        ],
        ids=["negative_count", "non_string_warning", "bad_warning_code", "extra_key", "missing_warnings", "no_sha256"],
    )
    def test_invalid_shapes_are_rejected(self, mutate):
        output = conforming_output()
        output["metadata"]["structure"] = measure_structure(output["elements"])
        output["metadata"]["html_profile"] = {"id": "eur-lex-oj", "sha256": "0" * 64}
        mutate(output["metadata"])

        _violation(output)


class TestStructureMethod:
    """Schema 1.4 adds metadata.structure_method: how the elements' structure was found."""

    @pytest.mark.parametrize("output", [conforming_output(), structured_output()], ids=["heading", "mapping"])
    def test_1_4_output_with_a_method_validates(self, output):
        validate_output(output)

    def test_1_4_requires_the_method(self):
        output = conforming_output()
        del output["metadata"]["structure_method"]

        error = _violation(output)

        assert error.violations[0].location == "metadata"
        assert "structure_method" in error.violations[0].reason

    def test_unknown_method_is_rejected(self):
        output = conforming_output()
        output["metadata"]["structure_method"] = "llm"

        assert _violation(output).violations[0].location == "metadata.structure_method"

    def test_method_below_1_4_is_rejected(self):
        output = conforming_output()
        output["schema_version"] = "1.3"
        del output["metadata"]["structure"]["table_rejoin_count"]

        assert _violation(output).violations[0].location == "metadata.structure_method"

    def test_mapping_without_a_source_mapping_is_rejected(self):
        output = conforming_output()
        output["metadata"]["structure_method"] = "mapping"

        assert _violation(output).violations[0].location.startswith("metadata")

    def test_guessed_method_with_a_source_mapping_is_rejected(self):
        output = structured_output()
        output["metadata"]["structure_method"] = "heading"

        assert _violation(output).violations[0].location == "metadata.structure_method"


class TestSchema15:
    """Schema 1.5 adds dropped types row, furniture and paragraph, and structure.table_rejoin_count."""

    @pytest.mark.parametrize("dropped_type", ["row", "furniture", "paragraph"])
    def test_v15_accepts_new_dropped_types(self, dropped_type):
        output = conforming_output()
        output["metadata"]["dropped"] = [{"type": dropped_type, "page": 2, "reason": "removed", "cause": "empty"}]

        validate_output(output)

    @pytest.mark.parametrize("dropped_type", ["row", "furniture", "paragraph"])
    def test_v14_rejects_new_dropped_types(self, dropped_type):
        output = _at_version(conforming_output(), "1.4")
        output["metadata"]["dropped"] = [{"type": dropped_type, "page": 2, "reason": "removed"}]

        assert _violation(output).violations[0].location == "metadata.dropped[0].type"

    def test_v14_still_accepts_heading_and_table_dropped_types(self):
        output = _at_version(conforming_output(), "1.4")
        output["metadata"]["dropped"] = [
            {"type": "heading", "page": 1, "reason": "empty"},
            {"type": "table", "page": 2, "reason": "empty"},
        ]

        validate_output(output)

    def test_v14_rejects_table_rejoin_count(self):
        output = _at_version(conforming_output(), "1.4")
        output["metadata"]["structure"]["table_rejoin_count"] = 0

        assert _violation(output).violations[0].location == "metadata.structure.table_rejoin_count"

    def test_v15_requires_table_rejoin_count(self):
        output = conforming_output()
        del output["metadata"]["structure"]["table_rejoin_count"]

        error = _violation(output)

        assert error.violations[0].location == "metadata.structure"
        assert "table_rejoin_count" in error.violations[0].reason

    @pytest.mark.parametrize("count", [-1, 1.5, "0"])
    def test_v15_rejects_a_bad_table_rejoin_count(self, count):
        output = conforming_output()
        output["metadata"]["structure"]["table_rejoin_count"] = count

        assert _violation(output).violations[0].location == "metadata.structure.table_rejoin_count"

    def test_v15_requires_structure_method(self):
        output = conforming_output()
        del output["metadata"]["structure_method"]

        error = _violation(output)

        assert error.violations[0].location == "metadata"
        assert "structure_method" in error.violations[0].reason

    def test_v13_needs_no_structure_method(self):
        validate_output(_at_version(conforming_output(), "1.3"))


class TestSchema16:
    """Schema 1.6 adds documentSource and dropped type section; the 1.4/1.5 gates extend to it."""

    def test_v16_document_output_with_a_section_drop_validates(self):
        output = document_output()
        output["metadata"]["dropped"] = [
            {"type": "section", "page": 3, "reason": "no child element with an id", "cause": "declared_drop"}
        ]

        validate_output(output)

    def test_document_output_is_at_the_current_version(self):
        assert document_output()["schema_version"] == SCHEMA_VERSION == "1.8"

    def test_v15_rejects_a_document_source(self):
        output = document_output()
        output["schema_version"] = "1.5"

        assert _violation(output).violations[0].location.startswith("metadata.source")

    def test_v15_rejects_a_section_drop(self):
        output = _at_version(conforming_output(), "1.5")
        output["metadata"]["dropped"] = [{"type": "section", "page": 3, "reason": "removed"}]

        assert _violation(output).violations[0].location == "metadata.dropped[0].type"

    def test_v15_still_accepts_its_dropped_types(self):
        output = _at_version(conforming_output(), "1.5")
        output["metadata"]["dropped"] = [
            {"type": t, "page": 1, "reason": "removed"} for t in ("heading", "table", "row", "furniture", "paragraph")
        ]

        validate_output(output)

    def test_document_source_rejects_unmapped_fields(self):
        output = document_output()
        output["metadata"]["source"]["unmapped_fields"] = []

        assert _violation(output).violations[0].location.startswith("metadata.source")

    @pytest.mark.parametrize("field", ["format", "mapping", "node_count", "catalog_version"])
    def test_document_source_needs_its_fields(self, field):
        output = document_output()
        del output["metadata"]["source"][field]

        assert _violation(output).violations[0].location.startswith("metadata.source")

    @pytest.mark.parametrize("fmt", ["json", "csv", "xlsx", "md", ""])
    def test_document_source_format_is_a_document_format(self, fmt):
        output = document_output()
        output["metadata"]["source"]["format"] = fmt

        assert _violation(output).violations[0].location.startswith("metadata.source")

    @pytest.mark.parametrize("fmt", ["pdf", "docx", "html", "txt"])
    def test_document_source_accepts_each_document_format(self, fmt):
        output = document_output()
        output["metadata"]["source"]["format"] = fmt

        validate_output(output)

    def test_document_source_reuses_the_mapping_shape(self):
        output = document_output()
        output["metadata"]["source"]["mapping"]["sha256"] = "xyz"

        assert _violation(output).violations[0].location.startswith("metadata.source")

    def test_mapping_method_without_a_source_is_rejected(self):
        output = conforming_output()
        output["metadata"]["structure_method"] = "mapping"

        assert _violation(output).violations[0].location.startswith("metadata")

    def test_a_source_mapping_without_the_mapping_method_is_rejected(self):
        output = document_output()
        output["metadata"]["structure_method"] = "heading"

        assert _violation(output).violations[0].location == "metadata.structure_method"

    def test_v16_requires_structure_method_and_table_rejoin_count(self):
        output = conforming_output()
        del output["metadata"]["structure_method"]
        del output["metadata"]["structure"]["table_rejoin_count"]

        assert {v.location for v in _violation(output).violations} == {"metadata", "metadata.structure"}

    def test_document_metadata_keeps_html_profile(self):
        output = document_output()
        output["metadata"]["detected_format"] = "html"
        output["metadata"]["source"]["format"] = "html"
        output["metadata"]["html_profile"] = {"id": "p", "sha256": "b" * 64}

        validate_output(output)


CAUSES = (
    "rejoin_header",
    "page_furniture",
    "declared_drop",
    "empty",
    "too_short",
    "unreadable",
    "export_failed",
    "emptied",
    "outside_structure",
)
INT32_MAX = 2147483647


def _with_dropped(*entries: dict) -> dict:
    """A conforming output (at the current version) whose dropped list is *entries*."""
    output = conforming_output()
    output["metadata"]["dropped"] = list(entries)
    return output


def _entry(type_: str = "heading", cause: str = "empty", **fields) -> dict:
    return {"type": type_, "page": 1, "reason": "removed", "cause": cause, **fields}


def _reason_pattern() -> str:
    schema = json.loads(files("crosscodex_ingestion").joinpath("schemas/structured-output-v1.json").read_text())
    return schema["$defs"]["droppedReason"]["pattern"]


def _reason_factors(queue) -> None:
    pattern = re.compile(_reason_pattern())
    queue.put(measure_factors(pattern.search, {"spaces-then-newline": lambda n: " " * (2 * n - 1) + "\n"}))


class TestSchema17:
    """Schema 1.7 adds dropped cause and body_row_count, and bounds on reason, page and warnings."""

    @pytest.mark.parametrize("cause", CAUSES)
    def test_each_cause_is_accepted(self, cause):
        entry = _entry("table", cause, body_row_count=4) if cause == "unreadable" else _entry(cause=cause)

        validate_output(_with_dropped(entry))

    def test_an_unreadable_table_with_a_row_count_is_accepted(self):
        validate_output(
            _with_dropped(
                {"type": "table", "page": None, "reason": "width mismatch", "cause": "unreadable", "body_row_count": 31}
            )
        )

    @pytest.mark.parametrize("count", [0, INT32_MAX])
    def test_body_row_count_accepts_its_bounds(self, count):
        validate_output(_with_dropped(_entry("table", "unreadable", body_row_count=count)))

    @pytest.mark.parametrize(
        "reason", ["x" * 256, " a ", "~" * 256, " " * 255 + "a"], ids=["256-chars", "padded", "tilde-256", "last-char"]
    )
    def test_reason_accepts_printable_ascii_up_to_256(self, reason):
        validate_output(_with_dropped(_entry(reason=reason)))

    def test_warning_code_of_64_characters_and_32_distinct_codes_are_accepted(self):
        output = conforming_output()
        output["metadata"]["structure"]["warnings"] = ["a" * 64] + [f"w{i}" for i in range(31)]

        validate_output(output)

    def test_page_accepts_the_int32_maximum(self):
        validate_output(_with_dropped(_entry(page=INT32_MAX)))

    def test_a_dropped_entry_without_cause_is_rejected(self):
        output = _with_dropped(_entry())
        del output["metadata"]["dropped"][0]["cause"]

        assert _violation(output).violations[0].location == "metadata.dropped[0]"

    def test_an_unknown_cause_is_rejected(self):
        assert _violation(_with_dropped(_entry(cause="other"))).violations[0].location == "metadata.dropped[0].cause"

    def test_an_unreadable_table_without_a_row_count_is_rejected(self):
        output = _with_dropped(_entry("table", "unreadable"))

        assert _violation(output).violations[0].location == "metadata.dropped[0]"

    @pytest.mark.parametrize(
        "entry",
        [_entry("table", "export_failed"), _entry("row", "unreadable"), _entry("heading", "emptied")],
        ids=["table-export_failed", "row-unreadable", "heading-emptied"],
    )
    def test_a_row_count_on_any_other_entry_is_rejected(self, entry):
        output = _with_dropped({**entry, "body_row_count": 3})

        assert _violation(output).violations[0].location == "metadata.dropped[0].body_row_count"

    @pytest.mark.parametrize("count", [-1, INT32_MAX + 1, 1.5, "3"], ids=["negative", "over-int32", "float", "string"])
    def test_a_bad_row_count_is_rejected(self, count):
        output = _with_dropped(_entry("table", "unreadable", body_row_count=count))

        assert _violation(output).violations[0].location == "metadata.dropped[0].body_row_count"

    @pytest.mark.parametrize(
        "reason",
        ["   ", "x" * 257, "a\x7fb", "a\tb", "caf\u00e9", "a\nb", "ab\n"],
        ids=["blank", "257-chars", "del", "tab", "non-ascii", "inner-newline", "trailing-newline"],
    )
    def test_a_bad_reason_is_rejected(self, reason):
        output = _with_dropped(_entry(reason=reason))

        assert _violation(output).violations[0].location == "metadata.dropped[0].reason"

    def test_a_page_over_the_int32_maximum_is_rejected(self):
        output = _with_dropped(_entry(page=INT32_MAX + 1))

        assert _violation(output).violations[0].location == "metadata.dropped[0].page"

    @pytest.mark.parametrize(
        ("warnings", "location"),
        [
            (["a" * 65], "metadata.structure.warnings[0]"),
            ([f"w{i}" for i in range(33)], "metadata.structure.warnings"),
        ],
        ids=["65-char-code", "33-codes"],
    )
    def test_oversized_warnings_are_rejected(self, warnings, location):
        output = conforming_output()
        output["metadata"]["structure"]["warnings"] = warnings

        assert _violation(output).violations[0].location == location

    def test_v16_rejects_a_cause(self):
        output = _at_version(conforming_output(), "1.6")
        output["metadata"]["dropped"] = [{"type": "heading", "page": 1, "reason": "removed", "cause": "empty"}]

        assert _violation(output).violations[0].location == "metadata.dropped[0].cause"

    def test_v16_rejects_a_row_count(self):
        output = _at_version(conforming_output(), "1.6")
        output["metadata"]["dropped"] = [{"type": "table", "page": 1, "reason": "removed", "body_row_count": 3}]

        assert _violation(output).violations[0].location == "metadata.dropped[0].body_row_count"

    def test_v16_keeps_its_unbounded_reason_warnings_and_causeless_entries(self):
        output = _at_version(conforming_output(), "1.6")
        output["metadata"]["dropped"] = [{"type": "heading", "page": 1, "reason": "caf\u00e9" * 500}]
        output["metadata"]["structure"]["warnings"] = [f"w{i % 20}" for i in range(40)]

        validate_output(output)

    def test_v17_still_requires_structure_method(self):
        output = conforming_output()
        del output["metadata"]["structure_method"]

        assert _violation(output).violations[0].location == "metadata"

    def test_v17_still_requires_table_rejoin_count(self):
        output = conforming_output()
        del output["metadata"]["structure"]["table_rejoin_count"]

        assert _violation(output).violations[0].location == "metadata.structure"

    def test_every_constraint_node_added_for_1_7_states_its_rule(self):
        schema = json.loads(files("crosscodex_ingestion").joinpath("schemas/structured-output-v1.json").read_text())
        defs = schema["$defs"]
        gate = next(item for item in schema["allOf"] if "Since 1.7" in item.get("description", ""))
        bounds = gate["else"]["properties"]["metadata"]["properties"]
        nodes = {
            "gate": gate,
            "gate.then.cause": gate["then"]["properties"]["metadata"]["properties"]["dropped"]["items"]["properties"][
                "cause"
            ],
            "gate.else.dropped": bounds["dropped"]["items"],
            "gate.else.reason": bounds["dropped"]["items"]["properties"]["reason"],
            "gate.else.page": bounds["dropped"]["items"]["properties"]["page"],
            "gate.else.warnings": bounds["structure"]["properties"]["warnings"],
            "gate.else.warning_code": bounds["structure"]["properties"]["warnings"]["items"],
            "droppedReason": defs["droppedReason"],
            "dropped.then": defs["dropped"]["then"],
            "cause": defs["dropped"]["properties"]["cause"],
            "body_row_count": defs["dropped"]["properties"]["body_row_count"],
            "dropped.else": defs["dropped"]["else"]["properties"]["body_row_count"],
        }

        missing = [name for name, node in nodes.items() if not node.get("description")]
        assert not missing

    def test_the_reason_pattern_is_linear_on_spaces_before_a_newline(self):
        assert_linear_in_child(_reason_factors, (), "droppedReason pattern")


def _tree_output(roots: list[TreeNode]) -> dict:
    """A 1.4 document output whose elements emit_elements made from *roots*."""
    output = conforming_output()
    output["elements"] = emit_elements(roots)
    output["metadata"]["element_count"] = len(output["elements"])
    return output


def _node(node_id: str, role: str, children: list[TreeNode] | None = None) -> TreeNode:
    return TreeNode(f"items[{node_id}]", 0, node_id, f"Title {node_id}", f"Text {node_id}", {}, children or [], role)


class TestSectionRole:
    """Schema 1.4 adds role section: a lead-in with children that is not itself a requirement."""

    @pytest.mark.parametrize(
        "roots",
        [
            [_node("s", "section", [_node("c", "control")])],
            [_node("g", "group", [_node("s", "section", [_node("c", "control")])])],
            [_node("s", "section", [_node("s.1", "section", [_node("c", "control")])])],
        ],
        ids=["top_level", "under_a_group", "under_a_section"],
    )
    def test_section_with_children_is_accepted(self, roots):
        validate_output(_tree_output(roots))

    def test_section_without_children_is_rejected(self):
        output = _tree_output([_node("c", "control"), _node("s", "section")])

        error = _violation(output)

        assert [(v.location, v.element_index) for v in error.violations] == [
            ("elements[1] (element_id 'e-002').role", 1)
        ]
        assert "no child" in error.violations[0].reason

    def test_section_whose_only_child_is_its_text_is_rejected(self):
        output = _tree_output([_node("s", "section", [_node("c", "control")])])
        del output["elements"][2:]  # leaves the heading and its id-less text paragraph
        output["metadata"]["element_count"] = 2

        assert _violation(output).violations[0].element_index == 0

    def test_section_under_a_control_is_rejected(self):
        output = _tree_output([_node("c", "control", [_node("s", "section", [_node("c.1", "control")])])])

        error = _violation(output)

        assert [(v.location, v.element_index) for v in error.violations] == [
            ("elements[2] (element_id 'e-003').role", 2)
        ]
        assert "under a control" in error.violations[0].reason
        assert "Title" not in str(error)


class TestSchema18:
    """Schema 1.8 adds the dropped cause outside_structure."""

    @pytest.mark.parametrize("type_", ["heading", "table", "paragraph"])
    def test_outside_structure_is_accepted_for_the_types_it_is_reported_for(self, type_):
        validate_output(_with_dropped(_entry(type_, "outside_structure")))

    def test_v17_rejects_outside_structure(self):
        output = _at_version(_with_dropped(_entry("paragraph", "outside_structure")), "1.7")

        assert _violation(output).violations[0].location == "metadata.dropped[0].cause"

    def test_v17_still_accepts_its_own_causes(self):
        output = _at_version(_with_dropped(_entry("paragraph", "too_short")), "1.7")

        validate_output(output)

    def test_v18_still_requires_the_fields_earlier_minors_made_required(self):
        output = conforming_output()
        del output["metadata"]["structure_method"]
        del output["metadata"]["structure"]["table_rejoin_count"]
        output["metadata"]["dropped"] = [{"type": "heading", "page": 1, "reason": "removed"}]

        assert {v.location for v in _violation(output).violations} == {
            "metadata",
            "metadata.structure",
            "metadata.dropped[0]",
        }

    def test_the_1_8_gate_states_its_rule(self):
        schema = json.loads(files("crosscodex_ingestion").joinpath("schemas/structured-output-v1.json").read_text())
        gates = [item for item in schema["allOf"] if "Since 1.8" in item.get("description", "")]
        by_version = next(item for item in gates if "outside_structure" in item["description"])
        properties = by_version["then"]["properties"]["metadata"]["properties"]
        no_roles = next(item for item in gates if "no element role" in item["description"])

        assert len(gates) == 2
        assert properties["dropped"]["items"]["properties"]["cause"]["description"]
        assert properties["structure_method"]["description"]
        assert no_roles["then"]["properties"]["elements"]["items"]["properties"]["role"]["description"]

    def test_an_unstructured_document_passes(self):
        validate_output(unstructured_output())

    def test_every_element_of_an_unstructured_document_may_lack_an_id(self):
        output = unstructured_output()
        assert all("id" not in element for element in output["elements"])

        validate_output(output)

    @pytest.mark.parametrize("role", ["group", "control", "section"])
    def test_a_role_under_method_none_is_rejected(self, role):
        output = unstructured_output()
        output["elements"][1].update(id="x-1", role=role)

        violation = _violation(output).violations[0]
        assert (violation.element_index, violation.location.endswith(".role")) == (1, True)

    def test_a_role_on_the_other_methods_is_still_accepted(self):
        for method in ("heading", "table", "pattern"):
            output = conforming_output()
            output["metadata"]["structure_method"] = method

            validate_output(output)

    def test_method_none_needs_no_source_and_refuses_a_mapping_source(self):
        output = unstructured_output()
        output["metadata"]["source"] = document_output()["metadata"]["source"]

        assert _violation(output).violations[0].location == "metadata.structure_method"

    def test_v17_rejects_method_none(self):
        output = _at_version(unstructured_output(), "1.7")

        assert _violation(output).violations[0].location == "metadata.structure_method"

    def test_v17_accepts_the_methods_it_had(self):
        output = _at_version(conforming_output(), "1.7")

        validate_output(output)

    def test_an_unknown_method_is_still_rejected(self):
        output = unstructured_output()
        output["metadata"]["structure_method"] = "guess"

        assert _violation(output).violations[0].location == "metadata.structure_method"
