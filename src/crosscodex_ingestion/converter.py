"""
Document converter — subprocess isolation for Docling and for structured sources.

Runs each conversion in an isolated subprocess with configurable resource limits
(RLIMIT_AS, RLIMIT_CPU, RLIMIT_FSIZE) and a wall-clock timeout. The subprocess writes results to
a temp directory, which the parent reads and cleans up. Documents go to a Docling worker;
structured sources (JSON, CSV, XLSX with a mapping) to a lighter worker that runs
structured.run_job, imports no Docling or torch, and has its own lower limits.

A document converted with a document mapping is structured in the Docling worker by
run_document_mapping instead of the fallback. Its problems leave the sandbox only as codes, mapping
selectors and integers (spec R6); the parent validates them against its own copy of the mapping and
renders the messages itself (_document_mapping_error), so no document text reaches a client message,
log line or audit record through an error.
"""

import asyncio
import contextlib
import json
import os
import re
import shutil
import signal
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, cast

from crosscodex_ingestion.config import IngestionSettings
from crosscodex_ingestion.document_mapping import DocumentLimitError as MappingLimitError
from crosscodex_ingestion.document_mapping import DocumentMappingError, Location, Problem, apply_mapping
from crosscodex_ingestion.error_reason import ErrorReason, ReasonedValueError
from crosscodex_ingestion.html_profile import HtmlProfileRegistry
from crosscodex_ingestion.mapping import Mapping, MappingRegistry, compile_patterns
from crosscodex_ingestion.output_schema import SCHEMA_VERSION, OutputSchemaError, Violation
from crosscodex_ingestion.structured import (
    ERROR_FILE_NAME,
    INPUT_ERROR_EXIT_CODE,
    MAX_DEPTH,
    MAX_LISTED_PROBLEMS,
    StructuredLimits,
    StructuredSourceError,
    emit_elements,
)

# The structured worker's error file holds at most 20 problems with short source excerpts.
_MAX_ERROR_FILE_BYTES = 65_536
# Longest message or problem accepted from it; generated ones quote at most a few 64-character excerpts.
_MAX_ERROR_TEXT = 2048
# The structure warning run_document_mapping adds when a row, a line, a table or a group was not read.
MAPPING_ROWS_DROPPED_WARNING = "mapping_rows_dropped"
# The structure warning of a document handed back unstructured (allow_unstructured): the fallback structurer found
# no headings, tables or numbered lines, so metadata.structure_method is "none".
NO_STRUCTURE_FOUND_WARNING = "no_structure_found"
# The keys of an element in the output schema. The extractor's tables carry more (cells, header_rows, row_pages),
# which only the structurers read, so an unstructured output keeps just these.
_LAYOUT_ELEMENT_KEYS = ("element_id", "type", "content", "page", "level", "parent_id", "style")


class ConversionError(Exception):
    """Raised when document conversion fails."""


class ConversionTimeout(Exception):
    """Raised when document conversion exceeds timeout."""


# Worker exit code meaning "Docling rejected the document for exceeding max_pages".
PAGE_LIMIT_EXIT_CODE = 3

# Worker exit code meaning "Docling's backend could not parse input of the format the service validated";
# the worker leaves the reason in ERROR_FILE_NAME.
INPUT_PARSE_EXIT_CODE = 4

# Worker exit code meaning "the fallback structurer found no controls in the layout"; the worker writes no
# error file, so nothing the subprocess says reaches the client.
NO_STRUCTURE_EXIT_CODE = 5

# Worker exit code meaning "the fallback structurer's controls repeat an ID"; the error file holds only the
# winning tier's name, which the parent accepts only if it is one of _GUESSED_METHODS.
REPEATED_IDS_EXIT_CODE = 6

# Worker exit code meaning "the document converted to no elements"; like NO_STRUCTURE_EXIT_CODE it comes with no
# error file.
NO_CONTENT_EXIT_CODE = 8

# Worker exit code meaning "the document does not fit its document mapping, or exceeds a structured limit
# under it"; the error file holds only codes, mapping selectors and integers (spec R6), which
# _document_mapping_error validates and renders.
DOCUMENT_MAPPING_EXIT_CODE = 7

# The fallback structurer's tiers, as metadata.structure_method names them.
_GUESSED_METHODS = ("heading", "table", "pattern")

# Longest parse-failure reason relayed to the client; Docling's own messages can be long tracebacks' worth.
_MAX_PARSE_REASON = 200

# The worker's hard CPU limit sits this far above the soft one. The kernel sends SIGXCPU at the
# soft limit, so a CPU death is told apart from a SIGKILL (OOM killer) by its signal.
CPU_KILL_GRACE_SECONDS = 5


class DocumentLimitError(ValueError):
    """Raised when a document exceeds max_pages or its output exceeds max_extraction_length.

    Subclasses ValueError because the message is safe and actionable for the client.
    *redacted_message* is the message without the caller's data, for the audit stream and logs; it
    is the message itself when that quotes none.
    """

    def __init__(self, message: str, redacted_message: str | None = None) -> None:
        super().__init__(message)
        self.redacted_message = redacted_message or message


def _mapping_remedy(detected_format: str, mapping_ids: Sequence[str]) -> str:
    registered = ", ".join(mapping_ids) if mapping_ids else "none"
    return f"Convert it with a document mapping for {detected_format}; registered: {registered}."


class NoDocumentStructureError(ReasonedValueError):
    """Raised when the fallback structurer finds no controls in a document (the caller's to fix).

    The message is built from the validated format and registry mapping IDs only, never from document text.
    """

    def __init__(self, detected_format: str, mapping_ids: Sequence[str]) -> None:
        super().__init__(
            ErrorReason.NO_STRUCTURE,
            f"No controls found in this {detected_format} document: it has no headings, tables or numbered lines "
            f"the fallback structurer recognises. {_mapping_remedy(detected_format, mapping_ids)}",
        )


class NoDocumentContentError(ReasonedValueError):
    """Raised when a document converts to no text or elements at all (the caller's to fix).

    The message is built from the validated format only, never from document text.
    """

    def __init__(self, detected_format: str) -> None:
        super().__init__(
            ErrorReason.NO_CONTENT,
            f"This {detected_format} document converted to no text, so there is nothing to structure. Check that "
            "it is not empty or made only of images the converter could not read.",
        )


class RepeatedControlIdsError(ReasonedValueError):
    """Raised when the controls the fallback structurer found repeat an ID, so they are no catalog.

    The message is built from the validated format, the validated tier name and registry mapping IDs only.
    """

    def __init__(self, detected_format: str, method: str, mapping_ids: Sequence[str]) -> None:
        super().__init__(
            ErrorReason.REPEATED_IDS,
            f"The fallback structurer found controls in this {detected_format} document (method {method}), but "
            f"their identifiers repeat, so they do not form a catalog. {_mapping_remedy(detected_format, mapping_ids)}",
        )


# Worker script executed in the subprocess
_WORKER_SCRIPT = (
    """
import json
import resource
import sys


def main():
    if len(sys.argv) < 9:
        print(
            "Usage: worker.py <input_path> <output_path> <format_hint> "
            "<rlimit_as> <rlimit_cpu> <rlimit_fsize> <artifacts_path> <max_pages>",
            file=sys.stderr,
        )
        sys.exit(1)

    input_path = sys.argv[1]
    output_path = sys.argv[2]
    format_hint = sys.argv[3]
    rlimit_as = int(sys.argv[4])
    rlimit_cpu = int(sys.argv[5])
    rlimit_fsize = int(sys.argv[6])
    artifacts_path = sys.argv[7]
    max_pages = int(sys.argv[8])

    # Set resource limits before importing Docling
    if rlimit_as > 0:
        resource.setrlimit(resource.RLIMIT_AS, (rlimit_as, rlimit_as))
    if rlimit_cpu > 0:
        resource.setrlimit(resource.RLIMIT_CPU, (rlimit_cpu, rlimit_cpu + @CPU_KILL_GRACE_SECONDS@))
    if rlimit_fsize > 0:
        resource.setrlimit(resource.RLIMIT_FSIZE, (rlimit_fsize, rlimit_fsize))

    # Import after setting rlimits
    import re
    from pathlib import Path

    from crosscodex_ingestion.converter import build_document_converter, run_document_mapping
    from crosscodex_ingestion.extractor import extract_elements
    from crosscodex_ingestion.fallback import NoStructure, outside_structure_entries, structure_layout, to_tree
    from crosscodex_ingestion.quality import measure_structure
    from docling.datamodel.base_models import ConversionStatus
    from docling_core.types.doc import DocItemLabel, DoclingDocument
    from crosscodex_ingestion.html_backend import html_backend_for
    from crosscodex_ingestion.html_profile import HtmlProfile
    from crosscodex_ingestion.structured import ERROR_FILE_NAME, emit_elements

    # The job is JSON on stdin: the HTML profiles and, for a document mapping, the mapping and the
    # structured limits. The backend class records which profile a conversion applied.
    job = json.load(sys.stdin)
    backend = html_backend_for([HtmlProfile.from_json(profile) for profile in job["html_profiles"]])
    mapping = job.get("mapping")

    if format_hint == "txt":
        # No Docling format reads text verbatim: its Markdown backend would turn "# x" into a heading
        # and its sniffer would call CSV-looking text a table. Plain text is paragraphs.
        doc = DoclingDocument(name=Path(input_path).stem)
        with open(input_path, encoding="utf-8", errors="replace") as f:
            for paragraph in re.split(r"\\n\\s*\\n", f.read()):
                if paragraph.strip():
                    doc.add_text(label=DocItemLabel.TEXT, text=paragraph.strip())
    else:
        pdf_backend = "docling_parse"
        if mapping is not None:
            pdf_backend = mapping["document"]["document"].get("pdf_backend", pdf_backend)
        converter = build_document_converter(format_hint, artifacts_path, backend, pdf_backend)
        # Docling fails (rather than truncates) a document longer than max_num_pages. Any status
        # other than SUCCESS is a failure: a PARTIAL_SUCCESS would silently drop pages.
        result = converter.convert(input_path, max_num_pages=max_pages, raises_on_error=False)
        if result.status != ConversionStatus.SUCCESS:
            for error in result.errors:
                print(error.error_message, file=sys.stderr)
            # Docling's POLICY category also covers "file format not allowed", so check the
            # page count itself rather than reporting every policy failure as the page limit.
            if result.input.page_count > max_pages:
                sys.exit(@PAGE_LIMIT_EXIT_CODE@)
            # The service validated the format, so what failed is parsing this input. Relay the
            # first error's first line, minus the temp directory it may name, for the caller to fix.
            reason = result.errors[0].error_message if result.errors else ""
            reason = reason.replace(str(Path(input_path).parent), "").strip()
            reason = reason.splitlines()[0] if reason else "unknown error"
            Path(output_path).with_name(ERROR_FILE_NAME).write_text(json.dumps({"reason": reason}))
            sys.exit(@INPUT_PARSE_EXIT_CODE@)
        doc = result.document

    # Extract elements; the extractor exports Markdown itself, only if it needs the fallback.
    extraction_result = extract_elements(doc, None, format_hint)
    # The quality signals describe the layout, so they are measured before the structure replaces it.
    layout_structure = measure_structure(extraction_result.elements)
    metadata = extraction_result.metadata
    if mapping is not None:
        # In place of the fallback; it exits on its own with a coded error file or a class name on stderr.
        elements = run_document_mapping(
            extraction_result.elements, metadata, layout_structure, job, Path(output_path).with_name(ERROR_FILE_NAME)
        )
    else:
        if not extraction_result.elements:
            sys.exit(@NO_CONTENT_EXIT_CODE@)
        # A LayoutError (our extractor's bug) is left to crash the worker: the parent reports it as internal.
        try:
            items, method, outside = structure_layout(extraction_result.elements)
        except NoStructure:
            if not job.get("allow_unstructured"):
                sys.exit(@NO_STRUCTURE_EXIT_CODE@)
            # The caller opted in: hand the layout back as it is. Structuring dropped nothing, so metadata.dropped
            # keeps only what the extractor dropped.
            elements = [{key: e[key] for key in @LAYOUT_ELEMENT_KEYS@} for e in extraction_result.elements]
            metadata["element_count"] = len(elements)
            metadata["structure_method"] = "none"
            layout_structure["warnings"].append("@NO_STRUCTURE_FOUND_WARNING@")
            metadata["structure"] = layout_structure
        else:
            if len({item.id for item in items}) != len(items):
                Path(output_path).with_name(ERROR_FILE_NAME).write_text(method)
                sys.exit(@REPEATED_IDS_EXIT_CODE@)
            elements = emit_elements(to_tree(items))
            # Text no control holds is reported after what the extractor dropped, never silently lost.
            metadata["dropped"] = [
                *metadata["dropped"],
                *outside_structure_entries(extraction_result.elements, outside, method),
            ]
            metadata["element_count"] = len(elements)
            metadata["structure_method"] = method
            metadata["structure"] = layout_structure

    # Write output
    output_data = {"elements": elements, "metadata": metadata}
    if backend.applied:
        output_data["metadata"]["html_profile"] = {"id": backend.applied.id, "sha256": backend.applied.sha256}
    if backend.ambiguous:
        output_data["conversion_warnings"] = ["html_profile_ambiguous"]

    with open(output_path, "w") as f:
        json.dump(output_data, f, separators=(",", ":"))


if __name__ == "__main__":
    main()
""".replace("@PAGE_LIMIT_EXIT_CODE@", str(PAGE_LIMIT_EXIT_CODE))
    .replace("@INPUT_PARSE_EXIT_CODE@", str(INPUT_PARSE_EXIT_CODE))
    .replace("@NO_STRUCTURE_EXIT_CODE@", str(NO_STRUCTURE_EXIT_CODE))
    .replace("@NO_CONTENT_EXIT_CODE@", str(NO_CONTENT_EXIT_CODE))
    .replace("@LAYOUT_ELEMENT_KEYS@", repr(_LAYOUT_ELEMENT_KEYS))
    .replace("@NO_STRUCTURE_FOUND_WARNING@", NO_STRUCTURE_FOUND_WARNING)
    .replace("@REPEATED_IDS_EXIT_CODE@", str(REPEATED_IDS_EXIT_CODE))
    .replace("@CPU_KILL_GRACE_SECONDS@", str(CPU_KILL_GRACE_SECONDS))
)

# Structured-source worker: limits first, then structured.run_job with the job read from stdin.
_STRUCTURED_WORKER_SCRIPT = """
import json
import resource
import sys


def main():
    input_path, output_path = sys.argv[1], sys.argv[2]
    rlimit_as, rlimit_cpu, rlimit_fsize = (int(v) for v in sys.argv[3:6])
    if rlimit_as > 0:
        resource.setrlimit(resource.RLIMIT_AS, (rlimit_as, rlimit_as))
    if rlimit_cpu > 0:
        resource.setrlimit(resource.RLIMIT_CPU, (rlimit_cpu, rlimit_cpu + @CPU_KILL_GRACE_SECONDS@))
    if rlimit_fsize > 0:
        resource.setrlimit(resource.RLIMIT_FSIZE, (rlimit_fsize, rlimit_fsize))

    from crosscodex_ingestion.structured import run_job

    sys.exit(run_job(input_path, output_path, json.load(sys.stdin)))


if __name__ == "__main__":
    main()
""".replace("@CPU_KILL_GRACE_SECONDS@", str(CPU_KILL_GRACE_SECONDS))


def build_document_converter(format_hint: str, artifacts_path: str, html_backend: Any, pdf_backend: str) -> Any:
    """Worker side: the Docling converter for the validated *format_hint* (pdf, docx or html).

    *pdf_backend* is the mapping's `document.pdf_backend`: pypdfium2 selects PyPdfiumDocumentBackend;
    docling_parse, the default and the fallback's, leaves Docling's own PdfFormatOption backend.
    *html_backend* is the profile-applying backend class (html_backend.html_backend_for).
    Docling is imported here, so only the worker, after its rlimits are set, loads it.
    """
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions
    from docling.document_converter import DocumentConverter, HTMLFormatOption, PdfFormatOption

    # Models come from the pre-downloaded artifacts directory; HF_HUB_OFFLINE=1 in the
    # environment guarantees nothing is fetched from the network.
    pdf_options = PdfPipelineOptions(artifacts_path=artifacts_path)
    if pdf_backend == "pypdfium2":
        from docling.backend.pypdfium2_backend import PyPdfiumDocumentBackend

        pdf_format = PdfFormatOption(pipeline_options=pdf_options, backend=PyPdfiumDocumentBackend)
    else:
        pdf_format = PdfFormatOption(pipeline_options=pdf_options)
    # Only the format the service validated is allowed, so Docling cannot sniff another one.
    input_format = {"pdf": InputFormat.PDF, "docx": InputFormat.DOCX, "html": InputFormat.HTML}[format_hint]
    return DocumentConverter(
        allowed_formats=[input_format],
        format_options={InputFormat.PDF: pdf_format, InputFormat.HTML: HTMLFormatOption(backend=html_backend)},
    )


def _problem_record(problem: Problem) -> dict[str, Any]:
    """*problem* as the error file's JSON: the fields that are set; a location keeps its page even when null."""
    record: dict[str, Any] = {}
    for name, value in asdict(problem).items():
        if isinstance(value, dict):
            record[name] = {key: v for key, v in value.items() if key == "page" or v is not None}
        elif value is not None:
            record[name] = value
    return record


def run_document_mapping(
    elements: list[dict[str, Any]],
    metadata: dict[str, Any],
    layout_structure: dict[str, Any],
    job: dict[str, Any],
    error_path: Path,
) -> list[dict[str, Any]]:
    """Worker side: structure the layout *elements* through the job's document mapping; return the output elements.

    Runs in the Docling worker in place of the fallback structurer, on the *job* the parent sent
    (convert_document: the mapping document, its sha256 and the structured limits; the parent
    verified the hash). On success it completes the extractor's *metadata*: element_count,
    structure_method "mapping", the document source record, the mapping's dropped entries after the
    extractor's, and *layout_structure* (measured on the layout) with mapping_rows_dropped appended
    when a row, a line, a table or a group was not read.

    On a mapping problem or limit it writes *error_path* (codes, selectors and integers only) and
    exits DOCUMENT_MAPPING_EXIT_CODE. Any other exception, a pattern that no longer compiles
    included, is an internal error: only its class name goes to stderr and the worker exits 1, so
    no traceback or repr, which could quote document text, reaches ConversionError or the logs.
    """
    document = job["mapping"]["document"]
    error: dict[str, Any] | None = None
    crash: str | None = None
    try:
        patterns = compile_patterns(document["document"])
        result = apply_mapping(elements, document, patterns, StructuredLimits(**job["limits"]))
        output = emit_elements(result.roots)
    except DocumentMappingError as exc:
        problems = [_problem_record(problem) for problem in exc.problems]
        error = {"kind": "problems", "mapping": document["id"], "count": exc.count, "problems": problems}
    except MappingLimitError as exc:
        error = {"kind": "limit", "mapping": document["id"], "setting": exc.setting, "limit": exc.limit}
    except Exception as exc:  # spec "Unexpected exceptions": the class name is all that leaves the sandbox
        crash = type(exc).__name__
    # Exit outside the except blocks, so the SystemExit carries no exception context.
    if crash is not None:
        sys.stderr.write(f"{crash}\n")
        sys.exit(1)
    if error is not None:
        error_path.write_text(json.dumps(error))
        sys.exit(DOCUMENT_MAPPING_EXIT_CODE)

    metadata["dropped"] = [*metadata["dropped"], *result.dropped]
    metadata["element_count"] = len(output)
    metadata["structure_method"] = "mapping"
    metadata["title"] = document["title"]
    metadata["source"] = {
        "kind": "document",
        "format": document["source"]["format"],
        "mapping": {
            "id": document["id"],
            "sha256": job["mapping"]["sha256"],
            "mapping_version": document["mapping_version"],
        },
        "catalog_version": document.get("version"),
        # Every node is emitted as exactly one element with an ID; a heading's own text paragraph has none.
        "node_count": sum(1 for element in output if element["id"] is not None),
    }
    if result.rows_dropped:
        layout_structure["warnings"].append(MAPPING_ROWS_DROPPED_WARNING)
    metadata["structure"] = layout_structure
    return output


def validate_artifacts_path(artifacts_path: str) -> None:
    """Raise ValueError unless *artifacts_path* is an existing directory.

    Called at server startup so a missing models directory fails closed with instructions
    instead of failing every conversion at request time.
    """
    if not artifacts_path:
        raise ValueError(
            "DOCLING_ARTIFACTS_PATH is not set. Download the Docling models with "
            "`uv run python scripts/download_models.py <dir>` and set DOCLING_ARTIFACTS_PATH=<dir>."
        )
    if not Path(artifacts_path).is_dir():
        raise ValueError(
            f"DOCLING_ARTIFACTS_PATH {artifacts_path!r} is not a directory. Download the Docling models with "
            "`uv run python scripts/download_models.py <dir>` and point DOCLING_ARTIFACTS_PATH at <dir>."
        )


def _kill_process_group(pid: int) -> None:
    """SIGKILL the process group led by *pid* (the worker started its own session)."""
    with contextlib.suppress(ProcessLookupError):  # group already gone
        os.killpg(pid, signal.SIGKILL)


@dataclass(frozen=True)
class _WorkerLimits:
    """Resource limits of one kind of worker, and the settings that name them in error messages."""

    name: str
    timeout: int
    timeout_setting: str
    rlimit_as_mb: int
    rlimit_as_setting: str
    rlimit_cpu: int
    rlimit_cpu_setting: str


@dataclass(frozen=True)
class _WorkerResult:
    returncode: int
    stderr: str
    processing_time_ms: float
    output: dict[str, Any] | None  # the parsed output file, when the worker exited 0
    error_file: bytes | None  # the worker's error file (at most _MAX_ERROR_FILE_BYTES + 1 bytes), if any


async def _run_worker(
    script: str,
    input_path: str,
    args: list[str],
    limits: _WorkerLimits,
    settings: IngestionSettings,
    stdin_data: bytes | None = None,
) -> _WorkerResult:
    """Run *script* on a copy of *input_path* in a resource-limited subprocess; return what it left behind.

    The command is [python, script, input, output, *args]; *args* include the worker's rlimits
    (see _rlimits). The subprocess runs in its own session so that on
    timeout or cancellation the whole process group is SIGKILLed and reaped before this coroutine
    exits; the temp directory is removed either way.

    Raises ConversionTimeout after limits.timeout seconds. When the worker exits 0 it must have
    written the output file, no larger than max_extraction_length (ConversionError,
    DocumentLimitError otherwise); any other exit is for the caller to interpret.
    """
    temp_dir = tempfile.mkdtemp(prefix="crosscodex_conv_")
    try:
        temp_input_path = Path(temp_dir) / Path(input_path).name
        await asyncio.to_thread(shutil.copy2, input_path, temp_input_path)
        output_path = Path(temp_dir) / "output.json"
        worker_script_path = Path(temp_dir) / "worker.py"
        worker_script_path.write_text(script)

        cmd = [
            sys.executable,
            str(worker_script_path),
            str(temp_input_path),
            str(output_path),
            *args,
        ]

        # Minimal environment: HF_HUB_OFFLINE stops Docling fetching models; it is not a network block.
        env = {"PATH": os.environ.get("PATH", ""), "HF_HUB_OFFLINE": "1"}
        # The worker must import the same packages as this process; the FIPS image finds them
        # only via PYTHONPATH.
        if "PYTHONPATH" in os.environ:
            env["PYTHONPATH"] = os.environ["PYTHONPATH"]

        # Run subprocess in its own session/process group so the whole tree can be killed.
        started = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE if stdin_data is not None else None,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            start_new_session=True,
        )
        try:
            async with asyncio.timeout(limits.timeout):
                _, stderr_bytes = await proc.communicate(input=stdin_data)
        except TimeoutError as e:
            raise ConversionTimeout(f"Conversion timed out after {limits.timeout} seconds") from e
        finally:
            # Runs on success, timeout, error and cancellation: never leave the worker running.
            if proc.returncode is None:
                _kill_process_group(proc.pid)
                await proc.wait()
        processing_time_ms = round((time.monotonic() - started) * 1000, 2)
        # The finally block above reaps the worker, so returncode is always set here.
        returncode = cast("int", proc.returncode)
        stderr = stderr_bytes.decode(errors="replace")

        output: dict[str, Any] | None = None
        if returncode == 0:
            if not output_path.exists():
                raise ConversionError("Conversion subprocess completed but did not create output file")
            # The worker serializes compactly, so the file size is the serialized output length.
            output_size = output_path.stat().st_size
            if output_size > settings.max_extraction_length:
                raise DocumentLimitError(
                    f"Extracted output ({output_size} bytes) exceeds the maximum of "
                    f"{settings.max_extraction_length} bytes"
                )
            with output_path.open() as f:
                output = json.load(f)

        error_path = Path(temp_dir) / ERROR_FILE_NAME
        error_file = None
        if error_path.exists():
            with error_path.open("rb") as f:
                error_file = f.read(_MAX_ERROR_FILE_BYTES + 1)
        return _WorkerResult(returncode, stderr, processing_time_ms, output, error_file)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _rlimits(limits: _WorkerLimits, settings: IngestionSettings) -> list[str]:
    """RLIMIT_AS, RLIMIT_CPU and RLIMIT_FSIZE for the worker's command line, in bytes and seconds (0: none)."""
    return [str(limits.rlimit_as_mb * 1024 * 1024), str(limits.rlimit_cpu), str(settings.rlimit_fsize_mb * 1024 * 1024)]


def _raise_for_exit(result: _WorkerResult, limits: _WorkerLimits) -> None:
    """Raise for a worker that did not exit 0; CPU deaths are limit errors, other deaths internal errors."""
    returncode = result.returncode
    if returncode == -signal.SIGXCPU:
        raise DocumentLimitError(
            f"Conversion exceeded the CPU limit of {limits.rlimit_cpu} CPU-seconds ({limits.rlimit_cpu_setting})"
        )
    if returncode < 0:
        signum = -returncode
        try:
            signal_name = signal.Signals(signum).name
        except ValueError:
            signal_name = f"signal {signum}"
        if signum == signal.SIGKILL:
            cause = "; most likely out of memory (container memory limit or kernel OOM killer)"
        elif signum == signal.SIGSEGV and limits.rlimit_as_mb > 0:
            cause = (
                f"; {limits.name} crashes this way when {limits.rlimit_as_setting} ({limits.rlimit_as_mb}) is too low"
            )
        else:
            cause = ""
        raise ConversionError(f"Conversion subprocess was killed by {signal_name}{cause}. stderr: {result.stderr}")
    if returncode != 0:
        raise ConversionError(f"Conversion subprocess failed with exit code {returncode}. stderr: {result.stderr}")


async def convert_document(
    input_path: str,
    format_hint: str,
    settings: IngestionSettings,
    html_profiles: HtmlProfileRegistry,
    mappings: MappingRegistry,
    mapping: Mapping | None = None,
    allow_unstructured: bool = False,
) -> dict[str, Any]:
    """Convert a document using Docling in an isolated subprocess.

    The subprocess:
    1. Sets resource limits (RLIMIT_AS, RLIMIT_CPU, RLIMIT_FSIZE)
    2. Runs Docling conversion, with the job read from stdin: the HTML profiles and, with *mapping*,
       the mapping document, its sha256 and the structured limits (the mapping's pdf_backend applies)
    3. Calls extract_elements(), measures the layout's structure signals (metadata.structure)
    4. Structures the layout with *mapping* (run_document_mapping) or, without one, the fallback
       structurer (metadata.structure_method), and emits its nodes. A layout the fallback finds no structure
       in is, with *allow_unstructured*, emitted as it is (structure_method "none")
    5. Writes result JSON to temp directory

    The parent reads the JSON, adds processing_time_ms and schema_version, and returns the
    dict. It does not validate it: run_conversion does, right before storing it.

    Parameters
    ----------
    input_path : str
        Path to the input document.
    format_hint : str
        Format hint (e.g., 'pdf', 'html', 'txt').
    settings : IngestionSettings
        Configuration settings.
    html_profiles : HtmlProfileRegistry
        HTML profiles the worker may apply; sent to it on stdin.
    mappings : MappingRegistry
        The registry whose mappings for *format_hint* the structure errors name as the remedy.
    mapping : Mapping, optional
        A document mapping (its hash already verified) to structure the document with, in place of
        the fallback structurer.
    allow_unstructured : bool
        Hand a document the fallback structurer finds no structure in back as its layout (structure_method
        "none", no element role) instead of failing with NoDocumentStructureError. Ignored with *mapping*: a
        mapping that does not fit still fails. A document with no text, or whose controls repeat an ID, fails as ever.

    Returns
    -------
    dict
        Dictionary with 'schema_version', 'elements' and 'metadata' keys, plus a
        'conversion_warnings' list when the worker raised any (run_conversion consumes it).

    Raises
    ------
    ConversionTimeout
        When subprocess exceeds max_processing_time.
    DocumentLimitError
        When the document exceeds max_pages or the output exceeds max_extraction_length.
    ValueError
        When Docling cannot parse input of *format_hint* (the client sees the reason).
    StructuredSourceError
        When the document does not fit *mapping* (the message is rendered here, from codes).
    DocumentLimitError
        Also when the document exceeds a structured limit under *mapping*.
    NoDocumentContentError
        When the document converts to no elements and no mapping was given.
    NoDocumentStructureError
        When the fallback structurer finds no controls in the document.
    RepeatedControlIdsError
        When the controls the fallback structurer found repeat an ID.
    ConversionError
        When subprocess fails (non-zero exit code), including on a malformed layout or a malformed
        mapping error file.
    """
    limits = _WorkerLimits(
        "Docling",
        settings.max_processing_time,
        "MAX_PROCESSING_TIME",
        settings.rlimit_as_mb,
        "RLIMIT_AS_MB",
        settings.rlimit_cpu,
        "RLIMIT_CPU",
    )
    job: dict[str, Any] = {"html_profiles": [profile.to_json() for profile in html_profiles.profiles]}
    structured_limits = StructuredLimits.from_settings(settings)
    if mapping is not None:
        job["mapping"] = {"document": mapping.document, "sha256": mapping.sha256}
        job["limits"] = asdict(structured_limits)
    elif allow_unstructured:
        job["allow_unstructured"] = True
    result = await _run_worker(
        _WORKER_SCRIPT,
        input_path,
        [format_hint, *_rlimits(limits, settings), settings.docling_artifacts_path, str(settings.max_pages)],
        limits,
        settings,
        stdin_data=json.dumps(job).encode(),
    )
    if result.returncode == PAGE_LIMIT_EXIT_CODE:
        raise DocumentLimitError(f"Document exceeds the maximum of {settings.max_pages} pages")
    # Each structure exit is accepted only from the structurer that can produce it; any other is internal.
    if mapping is not None:
        if result.returncode == DOCUMENT_MAPPING_EXIT_CODE and result.error_file is not None:
            others = [mapping_id for mapping_id in mappings.ids(mapping.format) if mapping_id != mapping.id]
            raise _document_mapping_error(result.error_file, mapping, others, structured_limits)
    # The format is the one this service validated, never anything the worker wrote.
    elif result.returncode == NO_CONTENT_EXIT_CODE:
        raise NoDocumentContentError(format_hint)
    elif result.returncode == NO_STRUCTURE_EXIT_CODE:
        raise NoDocumentStructureError(format_hint, mappings.ids(format_hint))
    elif result.returncode == REPEATED_IDS_EXIT_CODE:
        raise RepeatedControlIdsError(format_hint, _guessed_method(result.error_file), mappings.ids(format_hint))
    if result.returncode == INPUT_PARSE_EXIT_CODE:
        raise _parse_error(result.error_file, format_hint)
    _raise_for_exit(result, limits)
    return _stamp(result)


def _stamp(result: _WorkerResult) -> dict[str, Any]:
    """The worker's output with the service's fields: processing_time_ms, and schema_version first."""
    output = cast("dict[str, Any]", result.output)
    # The bounds a schema enforces are chosen by its version, so the worker, which is untrusted, must not name one.
    if "schema_version" in output:
        raise OutputSchemaError(
            [Violation("schema_version", "the worker must not set schema_version; the service does")]
        )
    # Only this process sees the whole worker run: interpreter start, imports, conversion.
    output["metadata"]["processing_time_ms"] = result.processing_time_ms
    # The version leads the document so a reader sees it before anything it must interpret.
    return {"schema_version": SCHEMA_VERSION, **output}


def _guessed_method(error_file: bytes | None) -> str:
    """The tier the worker's error file names; ConversionError unless it is exactly one of _GUESSED_METHODS."""
    for method in _GUESSED_METHODS:
        if error_file == method.encode():
            return method
    raise ConversionError("The Docling worker reported repeated control IDs without naming a fallback tier")


def _parse_error(error_file: bytes | None, format_hint: str) -> ReasonedValueError:
    """The client-facing error for a Docling parse failure; ConversionError if the worker's reason is unusable.

    The reason file is the worker's output on untrusted input, so it is size-checked and truncated here.
    """
    try:
        if error_file is None:
            raise ValueError("no reason file")
        if len(error_file) > _MAX_ERROR_FILE_BYTES:
            raise ValueError("reason file too large")
        reason = json.loads(error_file)["reason"]
        if not isinstance(reason, str) or not reason:
            raise TypeError("reason is not a non-empty string")
    except (ValueError, KeyError, TypeError) as exc:
        raise ConversionError(f"The Docling worker reported a parse failure with no reason ({exc})") from exc
    return ReasonedValueError(
        ErrorReason.UNREADABLE_DOCUMENT, f"The input could not be parsed as {format_hint}: {reason[:_MAX_PARSE_REASON]}"
    )


def _input_error(error_file: bytes, mapping: Mapping) -> ValueError:
    """The client-facing error for the structured worker's error file; ConversionError if it is malformed.

    The worker parses untrusted input, so its error file is untrusted too: it must be small, and
    the message the client sees is rebuilt here from the listed problems.
    """
    try:
        if len(error_file) > _MAX_ERROR_FILE_BYTES:
            raise ValueError("too large")
        error = json.loads(error_file)
        kind, message, details = error["kind"], error["message"], error["details"]
        if not isinstance(message, str) or not isinstance(details, dict):
            raise TypeError("wrong types")
        if kind == "limit":
            redacted = error["redacted_message"]
            if not isinstance(redacted, str) or max(len(message), len(redacted)) > _MAX_ERROR_TEXT:
                raise ValueError("bad limit message")
            return DocumentLimitError(message, redacted)
        if kind != "source" or details.get("mapping") != mapping.id:
            raise ValueError("unknown kind or mapping")
        count = int(details["count"])
        listed = range(1, min(count, MAX_LISTED_PROBLEMS) + 1)
        problems = [details[f"problem.{n}"] for n in listed]
        locations = [details[f"location.{n}"] for n in listed]
        if count < 1 or not all(isinstance(t, str) and len(t) <= _MAX_ERROR_TEXT for t in problems + locations):
            raise ValueError("bad problems")
        return StructuredSourceError(mapping.id, problems, locations, count)
    except (ValueError, KeyError, TypeError) as exc:
        raise ConversionError(f"The structured worker wrote a malformed error file ({exc})") from exc


# The closed set of document mapping problem codes (document_mapping.Problem): for each, the selector kind
# it names (None: no selector) and its other fields.
_PROBLEM_SHAPES: dict[str, tuple[str | None, frozenset[str]]] = {
    "heading_rule_unmatched": ("headings", frozenset({"total"})),
    "table_rule_unmatched": ("tables", frozenset({"total"})),
    "table_rule_no_rows": ("tables", frozenset({"location"})),
    "line_rule_unmatched": ("lines", frozenset({"total"})),
    "duplicate_id": (None, frozenset({"location", "other"})),
    "missing_prefix_parent": ("parent", frozenset({"location"})),
    "prefix_rule_unmatched": ("parent", frozenset()),
    "group_without_children": (None, frozenset({"location"})),
    "parent_without_title": (None, frozenset({"location"})),
    "too_deep": (None, frozenset({"location"})),
}
# The parent's own templates; only validated selectors, integers and the mapping's format fill them.
_PROBLEM_MESSAGES = {
    "heading_rule_unmatched": "{selector} matched none of the {total} headings in this {format} document.",
    "table_rule_unmatched": "{selector} selected none of the {total} tables in this {format} document.",
    "table_rule_no_rows": "{selector} selected the table at {location}, but read no row from it: no body row has an "
    "ID matching the column pattern and a title or text.",
    "line_rule_unmatched": "{selector} matched none of the {total} text lines in this {format} document.",
    "duplicate_id": "The node at {location} has the same ID as the node at {other}.",
    "missing_prefix_parent": "The node at {location} has no parent: {selector} cuts its ID to a prefix that no node "
    "has.",
    "prefix_rule_unmatched": "No node ID contains the separator of {selector}, so no node nests under another.",
    "group_without_children": "The group at {location} has no children.",
    "parent_without_title": "The node at {location} has children but no title.",
    "too_deep": f"The node at {{location}} is nested deeper than {MAX_DEPTH} levels.",
}
_PROBLEM_REMEDY = "Check the source against the mapping's release, or use another mapping for {format}: {others}."
_SELECTOR = re.compile(r"document\.(headings|lines|parent|tables\[\d{1,2}\])", re.ASCII)
# A location's fields besides page: a layout heading, a table, a table's body row, or a text line.
_LOCATION_ANCHORS = (frozenset({"heading"}), frozenset({"table"}), frozenset({"table", "row"}), frozenset({"line"}))
_LIMIT_MESSAGES = {
    "max_structured_nodes": "The document has more nodes and unread table rows than MAX_STRUCTURED_NODES ({limit}) "
    "under mapping {mapping}. Raise MAX_STRUCTURED_NODES, or check that the mapping's selectors pick only the "
    "catalog's headings, tables and lines.",
    "max_id_length": "A node ID read from the document is longer than MAX_ID_LENGTH ({limit}) characters under "
    "mapping {mapping}. Raise MAX_ID_LENGTH, or check the mapping's ID patterns against the source.",
    "max_cell_length": "A title, text or property value read from the document is longer than MAX_CELL_LENGTH "
    "({limit}) characters under mapping {mapping}. Raise MAX_CELL_LENGTH, or check that the mapping's title, text "
    "and property columns match the source.",
}


def _is_count(value: Any) -> bool:
    """A non-negative JSON integer (bool is an int subclass, and is not one)."""
    return type(value) is int and value >= 0


def _location(value: Any) -> Location:
    """A problem's location from the error file: a page (an integer or null) and one anchor."""
    if not isinstance(value, dict) or "page" not in value or frozenset(value) - {"page"} not in _LOCATION_ANCHORS:
        raise ValueError("bad location fields")
    if not (value["page"] is None or _is_count(value["page"])) or not all(
        _is_count(v) for key, v in value.items() if key != "page"
    ):
        raise ValueError("bad location value")
    return Location(**value)


def _document_mapping_error(
    error_file: bytes, mapping: Mapping, others: Sequence[str], limits: StructuredLimits
) -> ValueError:
    """The client-facing error for the Docling worker's document mapping error file.

    Returns StructuredSourceError (subject "document") or DocumentLimitError; raises
    ConversionError on any content outside the closed format (spec "Errors out of the sandbox").
    The worker parsed an untrusted document, so the file is untrusted too: only the codes, the
    selectors *mapping* declares and non-negative integers are accepted, a limit only with the
    value *limits* (the job's) gives it, and the messages are this module's templates. *others*
    are the other mappings for the format, named in the remedy.
    """
    spec = mapping.document["document"]
    declared = {"document.parent", *(f"document.{key}" for key in ("headings", "lines") if key in spec)}
    declared.update(f"document.tables[{t}]" for t in range(len(spec.get("tables", []))))
    remedy = _PROBLEM_REMEDY.format(format=mapping.format, others=", ".join(others) or "none")
    try:
        if len(error_file) > _MAX_ERROR_FILE_BYTES:
            raise ValueError("too large")
        error = json.loads(error_file.decode())
        if not isinstance(error, dict) or error.get("mapping") != mapping.id:
            raise ValueError("not an object for this mapping")
        if error.get("kind") == "limit":
            if set(error) != {"kind", "mapping", "setting", "limit"} or not _is_count(error["limit"]):
                raise ValueError("bad limit fields")
            template = _LIMIT_MESSAGES.get(error["setting"]) if isinstance(error["setting"], str) else None
            if template is None:
                raise ValueError("unknown limit setting")
            if error["limit"] != getattr(limits, error["setting"]):
                raise ValueError("limit differs from the configured one")
            # The converter's limit error, as for structured sources: the service reports it as RESOURCE_EXHAUSTED.
            return DocumentLimitError(template.format(limit=error["limit"], mapping=mapping.id))
        if error.get("kind") != "problems" or set(error) != {"kind", "mapping", "count", "problems"}:
            raise ValueError("unknown kind or fields")
        count, listed = error["count"], error["problems"]
        if not _is_count(count) or not isinstance(listed, list) or not listed:
            raise ValueError("bad count or problem list")
        if len(listed) != min(count, MAX_LISTED_PROBLEMS):
            raise ValueError("count does not match the problem list")
        problems: list[str] = []
        locations: list[str] = []
        for problem in listed:
            code = problem.get("code") if isinstance(problem, dict) else None
            shape = _PROBLEM_SHAPES.get(code) if isinstance(code, str) else None
            if shape is None:
                raise ValueError("unknown problem code")
            kind, fields = shape
            if set(problem) != {"code", *fields, *(("selector",) if kind else ())}:
                raise ValueError("bad problem fields")
            values: dict[str, Any] = {"format": mapping.format}
            if kind is not None:
                selector = problem["selector"]
                matched = _SELECTOR.fullmatch(selector) if isinstance(selector, str) else None
                if matched is None or not matched.group(1).startswith(kind) or selector not in declared:
                    raise ValueError("selector not declared by the mapping")
                values["selector"] = selector
            if "total" in fields:
                if not _is_count(problem["total"]):
                    raise ValueError("bad total")
                values["total"] = problem["total"]
            for name in ("location", "other"):
                if name in fields:
                    values[name] = str(_location(problem[name]))
            problems.append(_PROBLEM_MESSAGES[problem["code"]].format(**values))
            locations.append(values.get("location", "document"))
    except (ValueError, RecursionError) as exc:
        # A UnicodeDecodeError's message names the offending byte, so it gets a generic reason.
        reason = "not UTF-8" if isinstance(exc, UnicodeDecodeError) else str(exc)
        # From None: a JSONDecodeError carries the whole file in its doc attribute.
        raise ConversionError(f"The Docling worker wrote a malformed document mapping error file ({reason})") from None
    return StructuredSourceError(mapping.id, problems, locations, count, subject="document", remedy=remedy)


async def convert_structured(input_path: str, mapping: Mapping, settings: IngestionSettings) -> dict[str, Any]:
    """Convert a structured source through *mapping* in an isolated subprocess (structured.run_job).

    The worker imports no Docling or torch and runs under the STRUCTURED_* limits. The job (mapping
    document, sha256, input limits) goes to it on stdin.

    Raises
    ------
    StructuredSourceError
        When the source does not fit the mapping (the client sees the problems).
    DocumentLimitError
        When the source exceeds an input limit, the CPU limit, or the output exceeds max_extraction_length.
    ConversionTimeout
        When the worker exceeds structured_max_processing_time.
    ConversionError
        When the worker fails otherwise.
    """
    limits = _WorkerLimits(
        "the structured worker",
        settings.structured_max_processing_time,
        "STRUCTURED_MAX_PROCESSING_TIME",
        settings.structured_rlimit_as_mb,
        "STRUCTURED_RLIMIT_AS_MB",
        settings.structured_rlimit_cpu,
        "STRUCTURED_RLIMIT_CPU",
    )
    job = {
        "mapping": mapping.document,
        "mapping_sha256": mapping.sha256,
        "limits": asdict(StructuredLimits.from_settings(settings)),
    }
    result = await _run_worker(
        _STRUCTURED_WORKER_SCRIPT,
        input_path,
        _rlimits(limits, settings),
        limits,
        settings,
        stdin_data=json.dumps(job).encode(),
    )
    if result.returncode == INPUT_ERROR_EXIT_CODE and result.error_file is not None:
        raise _input_error(result.error_file, mapping)
    _raise_for_exit(result, limits)
    return _stamp(result)
