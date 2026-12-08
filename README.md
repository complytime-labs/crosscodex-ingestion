# CrossCodex Ingestion Service

----

> 🤖 LLM WARNING 🤖
>
> This project was written with LLM (AI) assistance.
>
> 🤖 LLM WARNING 🤖

----

Python gRPC service for secure multi-format document ingestion and conversion using Docling.

## What It Does

The Ingestion service receives documents via gRPC, validates them for security, converts them to structured JSON using Docling, stores the results, and optionally generates cryptographic attestations. It supports both embedded (same-process) and distributed (NATS JetStream) execution modes.

**Key Features:**
- Multi-format document support (PDF, DOCX, HTML, TXT)
- Structured sources (JSON, CSV, XLSX) read through reviewed, declarative mappings (see [Structured sources](docs/usage/structured-sources.md))
- Security hardening (SSRF prevention, format validation, resource-limited conversion subprocess)
- Structured element extraction (headings, paragraphs, tables, lists)
- State management (memory, Redis)
- Storage backends (filesystem, S3)
- In-toto cryptographic attestations
- Publishing of audit events over NATS
- Prometheus metrics and OpenTelemetry tracing

## Quick Start

### Prerequisites

- Python 3.12+
- [uv](https://docs.astral.sh/uv/) (Python package manager)
- [Task](https://taskfile.dev) (runs the commands below)
- [grpcurl](https://github.com/fullstorydev/grpcurl) (for the example requests)
- A container engine and compose tool (for `task compose:up`): `task compose:up` uses the first of
  `podman-compose`, `docker compose` or `podman compose` that it finds. docker users need the compose plugin;
  podman alone is enough to build and run the image.
- [Git LFS](https://git-lfs.com/) (for the integration tests: the real-publication PDF fixtures,
  `tests/fixtures/documents/nist-*.pdf`, are stored in LFS; run `git lfs pull` if you cloned without it)

### Run in a container

```bash
task compose:up
```

This generates a throwaway dev PKI in `.test-output/certs` (see [Dev and test certificates](docs/usage/configuration.md#dev-and-test-certificates)), builds the image
(slow the first time: it downloads torch and the Docling models), and starts the service on `localhost:8080`
with mutual TLS and attestation on, in the foreground. Stop it with Ctrl-C. Then
[convert a document](#convert-a-document).

### Run from source

To run the service from a checkout instead, follow [Run from source](docs/usage/getting-started.md).

### Convert a document

Any gRPC client works. These examples use [grpcurl](https://github.com/fullstorydev/grpcurl) with the dev client
certificate (CN `crosscodex-gateway`, the identity `GRPC_ALLOWED_CLIENTS` admits above and in compose). Run them
from the repository root, so the dev certificates and `proto/` resolve:

```bash
C=.test-output/certs
G="grpcurl -cacert $C/ca.pem -cert $C/client.pem -key $C/client.key -import-path proto -proto crosscodex/v1/ingestion.proto"

# Submit a document of your own (here policy.html; bytes fields are base64 in grpcurl's JSON); prints a documentId
printf '{"tenant_context": {"tenant_id": "default"}, "content": "%s", "metadata": {"mime_type": "text/html"}}' \
  "$(base64 -w0 policy.html)" |
  $G -d @ localhost:8080 crosscodex.v1.IngestionService/ConvertDocument

# Poll until conversionStatus is JOB_STATUS_COMPLETED (or JOB_STATUS_FAILED, with an error)
$G -d '{"tenant_context": {"tenant_id": "default"}, "document_id": "<documentId>"}' \
  localhost:8080 crosscodex.v1.IngestionService/GetDocument
```

The request goes to grpcurl on stdin (`-d @`) because the kernel limits a single execve
argument to 128 KiB (`MAX_ARG_STRLEN`), so any document over about 96 KiB fails with "Argument list too long" when
inlined with `-d "…"`. The `printf … |` form works because `printf` is a shell builtin: no execve, so the limit does not apply.

Conversion is asynchronous. A completed document's `structuredJsonUri` (grpcurl prints proto field names such as
`structured_json_uri` in lowerCamelCase) points to the extracted elements under
`STORAGE_PATH` (in compose, inside the container's `/data/documents`). Use `"source_uri": "https://…"`
instead of `content` to have the service fetch a URL. `tenant_id` must be a valid identifier (see
[Identifiers](docs/usage/configuration.md#identifiers)). For JSON, CSV or XLSX, also set `"mapping"` (see
[Structured sources](docs/usage/structured-sources.md)). For PDF, DOCX, HTML or TXT it is optional (see
[Document mappings](#document-mappings)). A PDF, DOCX, HTML or TXT document in which the fallback finds no
structure fails with the reason `no_structure`; set `"allow_unstructured": true` to get its converted content back
unstructured instead, for the caller to find the controls (see [Output format](docs/usage/output-format.md#unstructured-documents)).

## Document mappings

Without a mapping, a PDF, DOCX, HTML or TXT document is structured by the fallback, which guesses
(`structure_method` `heading`, `table` or `pattern`). A document mapping is a reviewed YAML file that says
where one publisher's controls are, so the output follows the publisher's catalog instead.

**Using one.** Set `"mapping"` to a registered ID, as for structured sources. The input must be the mapping's
format; otherwise the job fails with `ERROR_CODE_INVALID_ARGUMENT`, naming the mappings for the input's format.
The output then says `structure_method: mapping` and `metadata.source` records the mapping's ID and SHA-256.
Packaged document mappings:

| ID                    | Reads                                                        |
|-----------------------|--------------------------------------------------------------|
| `owasp-asvs-5.0.0-pdf` | The OWASP ASVS 5.0.0 release PDF (chapters, sections, requirements with `level`) |
| `nist-sp800-53b-pdf`  | The NIST SP 800-53B publication PDF (families, controls and enhancements with the baselines `privacy_baseline`, `low`, `moderate`, `high`). PM controls have no `low`, `moderate` or `high`: the publication prints one "N/A - Deployed organization-wide" block across those columns for the PM family. For PM-1 to PM-27 the mapping does not read those columns; for PM-28 to PM-32 it does, but the converter returns the block cell empty. Three IDs are not read at the pinned Docling and are listed as `unreadable` rows in `metadata.dropped`: IA-2(6), SC-45(1) and SC-45(2). |

Your own mappings go in `MAPPINGS_PATH`, with structured ones (see
[Registering a mapping](docs/usage/structured-sources.md#registering-a-mapping)). The service refuses to start
if one is invalid.

**Writing one.** A file has `mapping_version: 1`, `id`, `title`, `version`, `group_levels` and
`source: {format, release}` as for structured sources, plus a `document` block (and no `nodes` or `rows`).
The schema is
[`mapping-v1.schema.json`](src/crosscodex_ingestion/schemas/mapping-v1.schema.json); the packaged
`owasp-asvs-5.0.0-pdf.yaml` and `nist-sp800-53b-pdf.yaml` in
[`src/crosscodex_ingestion/mappings/`](src/crosscodex_ingestion/mappings/) are worked examples.

```yaml
document:
  pdf_backend: pypdfium2                       # pdf only: docling_parse (default) | pypdfium2
  text_folds: [whitespace, quotes, dashes]     # any subset, each once; default none
  headings:
    match: '(?P<id>V\d+(?:\.\d+)*) (?P<title>.+)'
  tables:
    - columns:
        - {header: "#", role: id, pattern: '\d+\.\d+\.\d+', prepend: "V"}
        - {header: "Description", role: text}
        - {header: "Level", property: level}
  lines:
    match: '(?P<id>\d+(?:\.\d+)*)\s+(?P<text>.+)'
  drop:
    sections: ['Appendix .*']
    print_artifacts: ['Page \d+ of \d+']
  parent:
    id_prefix: {separator: ".", otherwise: top_level}
```

Every key:

| Key | Meaning |
|-----|---------|
| `pdf_backend` | PDF text extraction library. `docling_parse` (default) is what every other PDF uses. `pypdfium2` keeps inter-word spaces that `docling_parse` loses in some PDFs, but reads tables differently (see Upgrading). Part of the hashed mapping, so it is attested. |
| `text_folds` | Normalisations applied to every string read, before matching, in the order `quotes` (U+2018, U+2019, U+201A, U+201B and U+2032 to `'`; U+201C, U+201D, U+201E, U+201F and U+2033 to `"`), `dashes` (U+2010 to U+2015 and U+2212 to `-`), `whitespace` (runs of whitespace to one space, trimmed). |
| `headings.match` | Headings that become nodes. Groups: `id` and `title`, both required. |
| `tables` | 1 to 16 table shapes, tried in order; the first that selects a table reads it. |
| `tables[].columns` | 1 to 64 columns, by position. A column has at most one of `role` (`id`, `title`, `text`) and `property` (a property name; the cell text becomes that property), and at most one guard, `header` (exact) or `header_contains` (substring) on the column's folded header text. A column with neither `role` nor `property` is not read. |
| `tables[].columns[].pattern` | Required on the `id` column: RE2 full match over the cell, no capture groups. |
| `tables[].columns[].prepend` | `id` column only: 1 to 32 characters put before the cell to form the ID. |
| `lines.match` | Numbered lines in running text (paragraphs and list items, not table cells). Groups: `id` required, `title` and `text` optional. The `text` is followed by the non-matching lines after it, up to the next matching line, heading or table. |
| `drop.sections` | 1 to 16 patterns over a heading's text. A matching heading is removed with what follows, up to the next heading that matches `headings.match` or a `sections` pattern (the next heading of any kind when `headings` is absent). |
| `drop.print_artifacts` | 1 to 16 patterns over one text line (running page text); a matching line is removed, and so is a line of a heading. |
| `parent` | Exactly one of `id_prefix` or `nearest_heading: {}`. `id_prefix.separator` (1 to 8 characters) cuts the ID before its last separator to find the parent (`V1.1.1` to `V1.1`); `otherwise` is `top_level` (default) or `nearest_heading` for an ID without the separator. `nearest_heading` puts each table or line node under the nearest preceding heading node. |

Rules:

- At least one of `headings`, `tables` and `lines` is required. A table shape needs exactly one `id` column,
  at most one `title` and one `text` column with at least one of them, unique property names, and at least one
  guard.
- Every selector you declare (`headings`, each table shape, `lines`) must match something, or the conversion
  fails with `ERROR_CODE_INVALID_ARGUMENT`. It never falls back to the guesser. `drop` rules may match nothing.
  A shape added for one table that the converter reads at an unexpected width is a selector too: it must still
  match. If a converter upgrade reads that table correctly, the conversion fails until you remove the shape, so you
  check what the remaining shapes read from it.
- A table row whose ID cell is empty or does not match the pattern, or that has no title or text, is not read.
  It is listed in `metadata.dropped` and adds the `mapping_rows_dropped` warning. A body row whose ID cell repeats
  the ID column's own header text is a header row the converter did not flag: it is listed with the cause
  `rejoin_header` and adds no warning. A table whose headers match a
  shape but whose width differs is not read either and is listed, with the number of rows it held
  (`body_row_count`), and adds the same warning, unless another table shape reads that table; a table seen only by
  shapes whose width differs makes that shape `table_rule_unmatched`. A group left with no readable row is removed
  and listed, because the catalog cannot hold an empty group. A group left without children only by a table
  dropped whole is not removed: the conversion fails (if its range also has an unreadable row or line, the group is
  removed and listed).
- The conversion also fails, listing the problems, for: a duplicate ID; an ID whose `id_prefix` parent does not
  exist; no ID containing the `id_prefix` separator; a group with no children and no unreadable row in its range;
  a node with children but no title; nesting deeper than the depth limit; a table shape that selects a table but
  reads no row.
- Layout repair (rejoined tables, removed running headers) always runs first and cannot be turned off.
- IDs and text are exactly the cell text after the folds, plus `prepend`. There are no templates, value maps or
  replacement rules.
- The limits `MAX_STRUCTURED_NODES` (nodes plus unread rows), `MAX_ID_LENGTH` and `MAX_CELL_LENGTH` apply (see
  [Limits](docs/usage/structured-sources.md#limits)).

**Patterns** are [RE2](https://github.com/google/re2/wiki/Syntax) (`google-re2`), matched against the **whole**
folded string, at most 512 characters, with capture groups exactly as listed above (any other group must be
`(?:...)`). RE2 syntax is close to Go's, but not identical: test a pattern before relying on it. The service
refuses to start, naming the file and field path, if a pattern does not compile or breaks these rules.

**Translating a crosscodex `catalog.structuring.section_pattern`.** Write it as a full match over one line, name
group 1 `id` and group 2 `text`, and use it as `lines.match`. A `section_pattern` with one group (crosscodex then
makes up `sec-N` IDs) has no equivalent: a mapping always takes IDs from the document.

**Node text is untrusted data.** IDs, titles, text and property values come from the document, not from the
mapping. Escape them for their destination (HTML, SQL, shell, prompts) and do not treat them as instructions.
Errors from a mapping never quote document text: they give mapping paths and numbers (`page 12, table 3, row 7`).

## Where to go next

- **All usage docs:** [docs/usage/](docs/usage/README.md)
- **Run from source:** [docs/usage/getting-started.md](docs/usage/getting-started.md)
- **Output format and its guarantees:** [docs/usage/output-format.md](docs/usage/output-format.md)
- **Converting JSON, CSV and XLSX with mappings:** [docs/usage/structured-sources.md](docs/usage/structured-sources.md)
- **Verifying a conversion attestation:** [docs/usage/attestation.md](docs/usage/attestation.md)
- **Configuration, limits, authentication and keys:** [docs/usage/configuration.md](docs/usage/configuration.md)
- **How it works (architecture and design notes):** [docs/dev/](docs/dev/README.md)
- **Reporting a vulnerability:** [SECURITY.md](SECURITY.md)

## Upgrading

### Schema 1.8: text the structurer left out is reported, and `allow_unstructured`

- **Strict validators need the 1.8 schema copy.** `metadata.dropped[].cause` gains `outside_structure`, and
  `metadata.structure_method` gains `none`. Older schema copies reject a 1.8 output that has either. 1.0 to 1.7
  outputs still validate against the 1.8 copy.
- **New request field `allow_unstructured` (`ConvertDocumentRequest`, field 6, default `false`).** Unchanged by
  default: a document in which the fallback structurer finds no headings, tables or numbered lines still fails with
  `ERROR_CODE_INVALID_ARGUMENT` and the reason `no_structure`. With `true` the conversion succeeds with
  `metadata.structure_method` `none`: the elements are the converted layout in document order with no `role` or `id`,
  and `metadata.structure.warnings` has `no_structure_found`. The caller must find the controls itself. It is ignored
  with a `mapping` (a mapping that does not fit still fails), and a document with no text (`no_content`) or whose
  guessed controls repeat an ID (`repeated_ids`) still fails. The service gains no model access.
- **Readers must handle `none`.** A consumer that reads `role` and `id` from every element of a document output
  would find neither. Branch on `structure_method`, and treat only `none` as layout to be structured by the caller.
- **Pattern-guessed documents now carry body text.** A document whose controls are numbered lines
  (`1. Account Management`) used to keep only the numbered line, so the paragraphs under it vanished and
  `metadata.dropped` was empty. A numbered line and the lines after it, up to the next numbered line, are now one
  control: `id` the number, `title` the rest of the line, `text` the body. A control with no body keeps the line as
  its `text` and has no `title`, as before.
- **Text no control holds is now listed.** Text before the first numbered line, before the first heading, under a
  heading skipped for repeating, or outside the table tier's rows has one `metadata.dropped` entry per element,
  with the cause `outside_structure`. It is a loss, not a routine drop: treat any cause that is not one of the five
  routine values as one, as for 1.7.
- **Content hashes change.** Every guessed document's output differs from 1.7's in `schema_version` at least. A
  pattern-guessed one also differs in `title` and `text`, and a pattern-, heading- or table-guessed one gains
  `dropped` entries when text lay outside its controls, so consumers that key on a hash of the output must expect
  new values. The `elements` of a heading- or table-guessed document are unchanged.

See [Output format](docs/usage/output-format.md#document-structure).

### Failures say why: `error.details["reason"]` (no schema change)

- **What changed.** Every conversion that fails with `ERROR_CODE_INVALID_ARGUMENT` for a cause the caller can
  fix now has `error.details["reason"]`, one of twelve fixed values: `unsupported_format`, `unreadable_document`,
  `source_url_refused`, `hash_mismatch`, `mapping_unknown`, `mapping_format_mismatch`, `mapping_no_fit`,
  `structured_source_invalid`, `structured_needs_mapping`, `repeated_ids`, `no_structure` and `no_content`.
  The messages are unchanged apart from `no_content`, below.
- **The set is a stable contract.** A value is never renamed; a new one is announced here. Treat an unknown
  value as an invalid request of unknown cause. See [Error reasons](docs/usage/output-format.md#error-reasons).
- **`mapping_unknown`, and a URL refused before a job exists, have no `Error`.** `ConvertDocument` aborts with
  `INVALID_ARGUMENT`, and the reason is the trailing-metadata entry `x-error-reason`.
- **An empty document now fails with `no_content`, not `no_structure`.** A document that converts to no text at
  all (an empty text file, a blank PDF) used to fail with the no-controls message. It now fails with its own.
- **`details` of a mapping or source failure gains a `reason` key** (`mapping_no_fit` for a document mapping,
  `structured_source_invalid` for a JSON, CSV or XLSX source) beside `mapping`, `count`, `problem.<n>` and
  `location.<n>`. Consumers that compare `details` for equality must allow it.
- **No schema change:** `schema_version` stays 1.7.

### A document mapping now sets `metadata.title` (no schema change)

- **What changed.** A PDF converted through a document mapping (for example `owasp-asvs-5.0.0-pdf`) returned
  `metadata.title` as `null`, or as whatever title Docling guessed. It is now the mapping's `title`, as it
  already was for structured sources. A consumer that names a catalog from `metadata.title` gets a name.
- **Unmapped documents are unchanged.** The fallback structurer keeps Docling's title or `null`.
- **No mapping file, `schema_version` or `mapping_version` changes.** The field was already a nullable string.
  Consumers that pin `metadata.title` for a mapped document must update it.

### A header row repeated in a table's body is a routine drop (no schema change)

- **Which rows.** A document mapping reads a table's body rows by an ID pattern. A body row whose ID cell
  repeats the ID column's own header text is a header row the converter did not flag as one. It was reported
  with the cause `unreadable`, which told consumers that content was lost. It is now reported with the cause
  `rejoin_header` and the reason `row <r> of table <k> repeats the ID column header of document.tables[<t>];
  removed as a header row`.
- **`mapping_rows_dropped` is no longer set by such rows.** A document whose only unread rows were header rows
  now converts with no warning. SP 800-53B keeps the warning for its three unread IDs (IA-2(6), SC-45(1),
  SC-45(2)); its four header rows change cause.
- **`rejoin_header` now covers both cases** of a repeated header row: removed on rejoining a split table, or
  found in a table's body by a mapping. The reason says which. No mapping file, `schema_version` or
  `mapping_version` changes, and the nodes of every output are the same.
- **Consumers that pin dropped entries or causes** for a mapped document must update them.

### Mapping `nist-sp800-53b-pdf` reads the PM table (no schema change)

- **The mapping's SHA-256 changes.** It gains a second table shape for the PM family table, which Docling reads
  5 columns wide. Consumers that pin or compare the attested hash must update it. `schema_version` and
  `mapping_version` do not change.
- **The output gains 31 nodes: PM-1 to PM-27 with their enhancements.** They have no `low`, `moderate` or `high`
  property (PM-28 to PM-32 already had none).
- **The page-51 `table` dropped entry is gone.** `mapping_rows_dropped` stays set, because of the leaked header
  rows. Three IDs remain unread and are reported as `unreadable` rows: IA-2(6), SC-45(1) and SC-45(2). Consumers
  that pin expectations for this publication (node counts, dropped entries) must update them.
- **A document with no 5-column PM table now fails.** The second shape is a selector like any other: an excerpt
  without page 51, or a converter that reads that table at 6 columns, fails with `table_rule_unmatched` for
  `document.tables[1]`; the client sees `document.tables[1] selected none of the N tables in this pdf document.`

### Schema 1.7: a cause on every dropped entry

- **Strict validators need the 1.7 schema copy.** Every `metadata.dropped` entry now has a required `cause`, a
  table a mapping dropped whole has `body_row_count`, and `reason`, warning codes and the dropped `page` have
  bounds. Older schema copies reject a 1.7 output. 1.0 to 1.6 outputs still validate against the 1.7 copy; the
  new rules apply from `schema_version` 1.7.
- **`cause` is on every dropped entry.** It is one of eight values, five routine and three that mean content was
  lost (`unreadable`, `export_failed`, `emptied`). Treat any cause that is not one of the five routine values as
  a loss, so a cause added later is not missed.
- **`mapping_rows_dropped` now also covers a table dropped whole.** A mapping that drops a table because its
  column count differs now adds the warning, and the entry carries `body_row_count` (rows, not controls). The
  conversion's success or failure does not change.
- **The exception class name can be absent from an export-failure reason.** `table could not be exported to
  Markdown (ValueError)` is `table could not be exported to Markdown` when the name is not a plain identifier.
  Read `cause`, not `reason`.

See [Output format](docs/usage/output-format.md#what-was-dropped).

### Schema 1.6: document mappings

- **Strict validators need the 1.6 schema copy.** `metadata.source` may now be `{kind: "document", format,
  mapping, catalog_version, node_count}`, `metadata.dropped[].type` gains `section`, and `warnings` may contain
  `mapping_rows_dropped`. Older schema copies reject a 1.6 output that uses them. 1.0 to 1.5 outputs still
  validate against the 1.6 copy.
- **Document mappings exist.** `mapping` is now accepted for PDF, DOCX, HTML and TXT, and the packaged IDs are
  in [Document mappings](#document-mappings). Without one, documents behave as in 1.5, apart from
  `schema_version`.
- **New dependency: `google-re2`** (BSD-3-Clause), pinned in `uv.lock`. Mappings need it, and the service
  refuses to start without it. Run `uv sync` (the container images install the locked dependencies). Source builds of the wheel are
  not supported: use a platform with a cp312 wheel (Linux x86_64 or aarch64, glibc).
- **A `pypdfium2` mapping changes text compared with the fallback.** `owasp-asvs-5.0.0-pdf` reads the PDF with
  `pypdfium2`, so the same PDF converted without a mapping (docling-parse) differs in spacing and in some table
  rows. The fallback and every mapping that does not set `pdf_backend` are unchanged.
- **`section_pattern` translation.** Moving a crosscodex `section_pattern` to `lines.match` needs RE2-valid
  syntax and a full match, and one-group patterns have no equivalent (see Document mappings).
- **Node text is untrusted data** (see Document mappings).
- **The no-structure message now lists real mappings.** It named "none" before.

See [Output format](docs/usage/output-format.md#document-mappings).

### Schema 1.5: PDF layout repair

- **Strict validators need the 1.5 schema copy.** `metadata.structure.table_rejoin_count` is a new required
  field, and `metadata.dropped[].type` gains `row`, `furniture` and `paragraph`. Older schema copies reject
  a 1.5 output. 1.0 to 1.4 outputs still validate against the 1.5 copy.
- **Guessed-structure text changes for some PDFs.** A table continued on the next page is now one table,
  with the repeated header rows removed, and a short text repeated in the page margin on 3 or more pages
  is removed. Control text and IDs derived from such a PDF can differ from 1.4. Each removal is listed in
  `metadata.dropped`, and a join adds the `table_rejoined` warning. Other formats are unchanged.
- **crosscodex needs no change.**

See [Output format](docs/usage/output-format.md#pdf-layout-repair).

### Schema 1.4: documents are returned as structure

- **Layout is gone.** A converted PDF, DOCX, HTML or text document no longer returns raw headings and
  paragraphs. It returns the controls the fallback structurer found, with `id`, `role`, `title`, `text` and
  `page` (`title`, `text` and `page` may be `null`), and `metadata.structure_method` (`heading`, `table` or `pattern`). A consumer that read layout
  must read elements with an `id`, and one that validates against the schema needs the 1.4 copy.
- **Prose-only documents now fail.** A document with no headings, tables or numbered lines the structurer
  recognises fails with `ERROR_CODE_INVALID_ARGUMENT` (`No controls found in this <format> document ...`)
  and stores nothing. The message suggests a document mapping; since 1.6 these exist (see
  [Document mappings](#document-mappings)), and without one for the publisher such a document cannot be converted.
- **New `section` role.** A clause that splits into sub-clauses has role `section`: it is not itself a
  requirement and has clause children.
- **Larger documents.** Document output now repeats text (each node's `content` and `text`; a section's `text`
  includes its clauses), so a document near `max_extraction_length` may now exceed it.
- **The container offline check** (`task test:container`) now converts the NIST excerpt, because the old
  `sample.pdf` is prose-only and fails.

See [Output format](docs/usage/output-format.md#document-structure).

## Docling models

The conversion worker is a resource-limited subprocess (see [Limits](docs/usage/configuration.md)) that runs
with `HF_HUB_OFFLINE=1`, which stops Docling fetching models from Hugging Face, so Docling's layout, table, and
OCR models must already be on disk. `HF_HUB_OFFLINE=1` is not a network block, and the worker is not a
security sandbox: it runs as the same uid as the service, so it can read the attestation signing key. Restrict
the container's network at the container or cluster level (for example `--network=none` or a network policy);
that is the operator's job.

```bash
uv run python scripts/download_models.py <dir>
export DOCLING_ARTIFACTS_PATH=<dir>
```

The server **refuses to start** if `DOCLING_ARTIFACTS_PATH` is unset or not a directory. The container
images download the models at build time (`/opt/docling-models` in the standard image,
`/opt/app-root/docling-models` in the FIPS image) and set `DOCLING_ARTIFACTS_PATH` for you.

`scripts/download_models.py`, which the images use too, is preferred over `docling-tools models download`: the CLI has no revision
option and Docling requests the moving `main` ref for most of its models, so pinning the docling package does
not fix their contents. The script pins each Hugging Face repository to a commit SHA (edit the table in the
script to bump one). RapidOCR checkpoints come from URLs fixed by the installed Docling and RapidOCR versions.
Both images install exactly the versions in `uv.lock`, hash-checked, so the models and Docling stay matched.

## Container Build

```bash
# Standard build (downloads CPU-only torch and the Docling models; slow, image about 3.4 GB)
podman build --format docker -t crosscodex-ingestion:latest .

# FIPS build (UBI9; image about 4.8 GB)
podman build --format docker -t crosscodex-ingestion:fips -f Dockerfile.fips .
```

`--format docker` is required with podman: its default OCI image format silently drops the Dockerfile
`HEALTHCHECK`, so `podman healthcheck run` would report no healthcheck. (`task compose:up` is unaffected:
compose declares its own `healthcheck:`.)

Run the standard image with the keys from `task certs` (run it from the repository root):

```bash
podman run --detach --name crosscodex-ingestion --memory 24g -p 8080:8080 \
  --userns keep-id:uid=1000,gid=1000 \
  --volume "$PWD/.test-output/certs:/certs:ro" \
  --volume crosscodex-data:/data/documents \
  --env GRPC_TLS_MODE=mutual \
  --env GRPC_TLS_CERT=/certs/server.pem \
  --env GRPC_TLS_KEY=/certs/server.key \
  --env GRPC_TLS_CA=/certs/ca.pem \
  --env GRPC_ALLOWED_CLIENTS=crosscodex-gateway \
  --env ATTESTATION_ENABLED=true \
  --env ATTESTATION_PRIVATE_KEY_PATH=/certs/attestation.key \
  --env ATTESTATION_PUBLIC_KEY_PATH=/certs/attestation.pub \
  crosscodex-ingestion:latest
```

- The key files are mode 0600, so they must be readable by the image's uid: 1000 in the standard image, 1001 in
  the FIPS image (use `uid=1001,gid=1001` and `crosscodex-ingestion:fips`). `--userns keep-id:uid=…,gid=…`
  maps your host user onto that uid so the mounted files stay readable. Without it the key is
  unreadable to the service user.
- `--memory 24g` is 6 GB for each of the default `MAX_CONCURRENT_CONVERSIONS=4`. For less memory, lower the
  concurrency to match, for example `--memory 12g --env MAX_CONCURRENT_CONVERSIONS=2`.

Without a volume, converted output is stored inside the container (`/data/documents`) and lost when it is
removed. Mount a volume at `/data/documents` to keep it. The container needs the TLS and attestation key
files mounted (see [gRPC authentication](docs/usage/configuration.md#grpc-authentication) and
[Attestation keys](docs/usage/configuration.md#attestation-keys)); for a throwaway local run add
`-e GRPC_TLS_MODE=off -e ATTESTATION_ENABLED=false` (and drop the `/certs` volume).

`task test:container` builds both images, runs each image's `HEALTHCHECK` against a service started with mutual
TLS and attestation, and converts `tests/fixtures/documents/nist-sp800-171r3-excerpt.pdf` in a container started with
`--network=none`. It needs `podman`, is slow (it downloads torch and the models), and runs in CI on every PR.
If `podman build` fails with "mounting an overlay over build context directory" (podman nested inside another
container), point `TMPDIR` at a directory on a non-overlay filesystem.

## Uninstall / cleanup

First use leaves these behind. Remove what you no longer want:

| Left behind by | What | Remove with |
|---|---|---|
| `task setup`, `task proto` | `.venv`, generated stubs in `src/crosscodex_ingestion/proto` | `task clean` (also removes the items below under `.test-output/`) |
| `task certs` | Dev CA, client, server and attestation keys in `.test-output/certs` | `rm -rf .test-output/certs` |
| `task test:integration` | Pinned Docling models in `.test-output/docling-models` | `rm -rf .test-output/docling-models` |
| Source run | Converted documents under your `STORAGE_PATH`, models under `DOCLING_ARTIFACTS_PATH` | `rm -rf` those directories |
| `podman build` | Images `crosscodex-ingestion:latest`, `:fips`, `:test-standard`, `:test-fips` | `podman rmi <image>` |
| `podman run` example | Container `crosscodex-ingestion` and volume `crosscodex-data` | `podman rm --force crosscodex-ingestion; podman volume rm crosscodex-data` |
| `task compose:up` | Containers `crosscodex-ingestion`, `crosscodex-nats`, `crosscodex-jaeger`, volumes `ingestion-data` and `ingestion-certs`, and the nats and jaeger images | `podman-compose -f docker-compose.yml down --volumes` (or `docker compose -f docker-compose.yml down --volumes`), then `podman rmi` the images |

**`task clean` deletes all of `.test-output/`, including the dev CA and the downloaded models** (a multi-GB
download). Regenerate the CA with `task certs`; any service still running with the old CA will need a restart.

## Testing

```bash
# Unit tests (fast, no external dependencies)
task test

# Integration tests (slow; downloads the pinned models on first run, see `task test:models`)
task test:integration

# Container tests (needs podman; builds both images, health check, offline conversion)
task test:container

# Lint (ruff + ruff format --check + mypy)
task lint
```

## gRPC API

See `proto/crosscodex/v1/ingestion.proto` for the full API definition.

**Key RPCs:**
- `ConvertDocument`: Submit a document for asynchronous conversion.
- `GetDocument`: Retrieve conversion status and results.
- `ListDocuments`: List a tenant's documents, with filters, sort and stable pagination ([details](docs/usage/listing.md)).

## Development Workflow

1. Make changes to `src/crosscodex_ingestion/`
2. Add tests to `tests/unit/` or `tests/integration/`
3. Run `task lint` and `task test`
4. Commit changes (see commit message style in git log)
5. Build container with `podman build --format docker -t crosscodex-ingestion:latest .`

## Support

- Issues: [GitHub Issues](https://github.com/complytime-labs/crosscodex-ingestion/issues)
- Docling: [Document extraction library](https://github.com/DS4SD/docling)
