"""
Structured-source mappings — loading, validation and the registry.

A mapping is a reviewed YAML file that tells the structured converter (structured.py) where the
nodes of one publisher release are and which fields carry an element's ID, title, text and
properties. Mappings ship as package data (mappings/*.yaml) and, optionally, in an operator
directory (MAPPINGS_PATH). All of them are loaded and validated against
schemas/mapping-v1.schema.json at server startup; one invalid file stops the server, so a request
can only ever name a mapping that was valid when the server started.

A request names a mapping by ID; there are no inline mappings and no mapping URLs.
"""

import hashlib
import json
from dataclasses import dataclass, field
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator

MAPPING_VERSION = 1
DOCUMENT_FORMATS = ("pdf", "docx", "html", "txt")
MAX_PATTERN_LENGTH = 512
PATTERN_MAX_MEM = 8 << 20  # RE2 compile budget in bytes; a pattern needing more is rejected
RE2_MISSING = (
    "google-re2 is not installed or failed to import; document mappings need it. "
    "Install the locked dependencies (uv sync)."
)
# Capture groups each pattern key must define, exactly (anything else must be non-capturing).
_HEADINGS_GROUPS = ("id", "title")
_LINES_REQUIRED = ("id",)
_LINES_OPTIONAL = ("title", "text")
# jsonschema messages that quote the offending instance; they can carry pattern text, so the schema's own
# "description" of the failed rule is reported instead.
_ECHOING_VALIDATORS = frozenset(
    {"anyOf", "oneOf", "not", "contains", "minContains", "maxContains", "minProperties", "maxProperties"}
    | {"type", "minLength", "maxLength", "pattern", "minItems", "maxItems", "uniqueItems", "required"}
)

_SCHEMA: dict[str, Any] = json.loads(
    files("crosscodex_ingestion").joinpath("schemas/mapping-v1.schema.json").read_text(encoding="utf-8")
)
Draft202012Validator.check_schema(_SCHEMA)
_VALIDATOR = Draft202012Validator(_SCHEMA)


class MappingError(Exception):
    """A mapping file is unreadable, malformed or invalid. Raised at startup; the server refuses to start."""


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate keys, which PyYAML otherwise resolves silently to the last one."""


def _construct_mapping(loader: _StrictLoader, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
    loader.flatten_mapping(node)
    seen: set[Any] = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=deep)  # type: ignore[no-untyped-call]
        try:
            duplicate = key in seen
        except TypeError:
            continue  # unhashable key: construct_mapping below reports it
        if duplicate:
            raise yaml.constructor.ConstructorError(None, None, f"duplicate key {key!r}", key_node.start_mark)
        seen.add(key)
    mapping: dict[Any, Any] = loader.construct_mapping(node, deep)
    return mapping


_StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)


@dataclass(frozen=True)
class Mapping:
    """A validated mapping. *document* is the parsed YAML; *sha256* is the hash of the file's bytes."""

    id: str
    title: str
    format: str
    mapping_version: int
    sha256: str
    document: dict[str, Any]
    # Compiled RE2 patterns of a document mapping, keyed by field path (document.headings.match, ...).
    patterns: dict[str, Any] = field(default_factory=dict, compare=False)

    @property
    def is_document(self) -> bool:
        return self.format in DOCUMENT_FORMATS

    @classmethod
    def from_document(cls, document: Any, sha256: str, origin: str) -> "Mapping":
        """Validate *document* against the mapping schema; *origin* names it in errors (a path, or "job")."""
        _require_re2()
        errors = sorted(_VALIDATOR.iter_errors(document), key=lambda e: list(e.absolute_path))
        if errors:
            problems = "; ".join(f"{_field_path(e.absolute_path) or '(top level)'}: {_problem(e)}" for e in errors[:10])
            raise MappingError(f"Mapping {origin} does not match the mapping schema: {problems}")
        patterns: dict[str, Any] = {}
        if document["source"]["format"] in DOCUMENT_FORMATS:
            try:
                _check_property_names(document["document"])
                patterns = compile_patterns(document["document"])
            except MappingError as exc:
                raise MappingError(f"Mapping {origin}: {exc}") from exc
        return cls(
            id=document["id"],
            title=document["title"],
            format=document["source"]["format"],
            mapping_version=document["mapping_version"],
            sha256=sha256,
            document=document,
            patterns=patterns,
        )


def _field_path(path: Any) -> str:
    """Render a schema error path as document.tables[0].columns[1].pattern."""
    out = ""
    for part in path:
        out += f"[{part}]" if isinstance(part, int) else (f".{part}" if out else str(part))
    return out


def _problem(error: Any) -> str:
    """The error's message, unless it would quote mapping content (pattern text): then the rule's description."""
    if error.validator not in _ECHOING_VALIDATORS:
        return str(error.message)
    bound = error.validator_value
    value_free = {
        "type": f"must be of type {bound}",
        "minItems": f"must have at least {bound} items",
        "maxItems": f"must have at most {bound} items",
        "uniqueItems": "must not repeat an item",
        "required": "missing required " + ", ".join(f"'{n}'" for n in bound if n not in error.instance)
        if error.validator == "required"
        else "",
    }
    if error.validator in value_free:
        return value_free[error.validator]
    description = error.schema.get("description") if isinstance(error.schema, dict) else None
    if description:
        return str(description)
    if error.path and error.path[0] == "document":
        return f"breaks the '{error.validator}' rule of the mapping schema"
    return str(error.message)


def _require_re2() -> Any:
    """Import the re2 module, or fail with the install instruction (every mapping load needs it)."""
    try:
        import re2
    except (ImportError, OSError) as exc:
        raise MappingError(RE2_MISSING) from exc
    return re2


def _check_property_names(document: dict[str, Any]) -> None:
    """Reject a table shape that gives two columns the same output property name."""
    for t, shape in enumerate(document.get("tables", [])):
        seen: set[str] = set()
        for c, column in enumerate(shape["columns"]):
            name = column.get("property")
            if name is None:
                continue
            if name in seen:
                raise MappingError(
                    f"document.tables[{t}].columns[{c}].property: duplicate property name in this table shape."
                )
            seen.add(name)


def compile_patterns(document: dict[str, Any]) -> dict[str, Any]:
    """Compile every pattern of a schema-valid *document* block with RE2, keyed by field path.

    Each pattern must be at most MAX_PATTERN_LENGTH characters, compile within PATTERN_MAX_MEM, and capture
    exactly the named groups its key requires. Errors name the field path and the broken rule, never the
    pattern text. The patterns are meant for full matches (re2 fullmatch).
    """
    re2 = _require_re2()
    options = re2.Options()
    options.encoding = re2.Options.Encoding.UTF8
    options.max_mem = PATTERN_MAX_MEM
    options.log_errors = False  # RE2 would otherwise write the failing pattern to stderr

    sources: list[tuple[str, str, tuple[str, ...], tuple[str, ...]]] = []
    if "headings" in document:
        sources.append(("document.headings.match", document["headings"]["match"], _HEADINGS_GROUPS, ()))
    if "lines" in document:
        sources.append(("document.lines.match", document["lines"]["match"], _LINES_REQUIRED, _LINES_OPTIONAL))
    for key in ("sections", "print_artifacts"):
        for i, text in enumerate(document.get("drop", {}).get(key, [])):
            sources.append((f"document.drop.{key}[{i}]", text, (), ()))
    for t, shape in enumerate(document.get("tables", [])):
        for c, column in enumerate(shape["columns"]):
            if "pattern" in column:
                sources.append((f"document.tables[{t}].columns[{c}].pattern", column["pattern"], (), ()))

    compiled: dict[str, Any] = {}
    for path, text, required, optional in sources:
        if len(text) > MAX_PATTERN_LENGTH:
            raise MappingError(f"{path}: the pattern has {len(text)} characters; the limit is {MAX_PATTERN_LENGTH}.")
        try:
            pattern = re2.compile(text, options)
        except re2.error:
            pattern = None
        if pattern is None:
            # Raised outside the except block so neither __cause__ nor __context__ carries RE2's message,
            # which quotes parts of the pattern.
            raise MappingError(
                f"{path}: the pattern does not compile with RE2 within its {PATTERN_MAX_MEM >> 20} MiB limit "
                "(invalid, unsupported such as backreferences or lookaround, or too large)."
            )
        names = set(pattern.groupindex)
        if not set(required) <= names <= set(required) | set(optional) or pattern.groups != len(names):
            named = " and ".join(f"'{g}'" for g in required) or "none"
            wanted = (
                f"the named group {named} and optionally " + " and ".join(f"'{g}'" for g in optional)
                if optional
                else f"exactly the named groups {named}"
            )
            raise MappingError(
                f"{path}: the pattern must capture {wanted}; write any other group as non-capturing (?:...)."
            )
        compiled[path] = pattern
    return compiled


def _load(source: Traversable | Path) -> Mapping:
    """Read, parse and validate one mapping file."""
    try:
        raw = source.read_bytes()
    except OSError as exc:
        raise MappingError(f"Mapping {source}: cannot read the file: {exc}") from exc
    try:
        document = yaml.load(raw, Loader=_StrictLoader)  # noqa: S506 (a SafeLoader subclass)
    except yaml.MarkedYAMLError as exc:
        mark = exc.problem_mark or exc.context_mark
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise MappingError(f"Mapping {source}: invalid YAML{where}: {exc.problem or exc.context}") from exc
    except yaml.YAMLError as exc:
        raise MappingError(f"Mapping {source}: invalid YAML: {exc}") from exc
    if not isinstance(document, dict):
        raise MappingError(f"Mapping {source}: the file must be a YAML mapping (key: value pairs) at the top level.")
    mapping = Mapping.from_document(document, hashlib.sha256(raw).hexdigest(), str(source))
    if source.name != f"{mapping.id}.yaml":
        raise MappingError(f"Mapping {source}: a mapping with id {mapping.id!r} must be named {mapping.id}.yaml.")
    return mapping


def load_mapping_file(path: Path) -> Mapping:
    """Load and validate the mapping file at *path*; raise MappingError naming the file on any problem."""
    return _load(path)


class MappingRegistry:
    """The mappings a server accepts, by ID."""

    def __init__(self, mappings: dict[str, Mapping]) -> None:
        self._mappings = dict(mappings)

    def get(self, mapping_id: str) -> Mapping | None:
        return self._mappings.get(mapping_id)

    def ids(self, fmt: str | None = None) -> list[str]:
        """The registered IDs, sorted; only those of mappings for *fmt* when it is given."""
        return sorted(i for i, m in self._mappings.items() if fmt is None or m.format == fmt)


def load_registry(mappings_path: str) -> MappingRegistry:
    """Load the packaged mappings plus every *.yaml in *mappings_path* (if set); fail closed on any problem."""
    sources: list[Traversable | Path] = [
        entry for entry in files("crosscodex_ingestion").joinpath("mappings").iterdir() if entry.name.endswith(".yaml")
    ]
    if mappings_path:
        directory = Path(mappings_path)
        if not directory.is_dir():
            raise MappingError(f"MAPPINGS_PATH {mappings_path!r} is not a directory.")
        sources.extend(directory.glob("*.yaml"))

    mappings: dict[str, Mapping] = {}
    origins: dict[str, str] = {}
    for source in sorted(sources, key=str):
        mapping = _load(source)
        if mapping.id in mappings:
            raise MappingError(f"Mapping id {mapping.id!r} is registered twice: {origins[mapping.id]} and {source}.")
        mappings[mapping.id] = mapping
        origins[mapping.id] = str(source)
    return MappingRegistry(mappings)
