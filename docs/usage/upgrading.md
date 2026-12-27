# Upgrading

For operators and consumers of the service's output: what changed in each release that you may have to act on,
newest first. Back to the [README](../../README.md). Field-level detail is in [Output format](output-format.md).

## Trace export is TLS-only: `OTEL_EXPORTER_OTLP_INSECURE` (breaking for plaintext collectors)

- **What changed.** Earlier builds sent OTLP traces, which carry tenant and document identifiers, in plaintext to
  whatever `OTEL_EXPORTER_OTLP_ENDPOINT` named, with no way to turn on TLS. The exporter now uses TLS. The service
  refuses to start with an `http://` endpoint unless `OTEL_EXPORTER_OTLP_INSECURE=true` is set.
- **Act on it.** Point `OTEL_EXPORTER_OTLP_ENDPOINT` at an `https://` collector. If its certificate is signed by a
  private CA, set `OTEL_EXPORTER_OTLP_CERTIFICATE` to that CA's PEM file. Only a local development collector should
  get `OTEL_EXPORTER_OTLP_INSECURE=true` (with an `http://` endpoint); the service then logs a plaintext warning.
- **Unchanged.** With no endpoint, tracing stays off and none of these settings matter.

See [Configuration](configuration.md).

## Schema 1.8: text the structurer left out is reported, and `allow_unstructured`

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

See [Output format](output-format.md#document-structure).

## Failures say why: `error.details["reason"]` (no schema change)

- **What changed.** Every conversion that fails with `ERROR_CODE_INVALID_ARGUMENT` for a cause the caller can
  fix now has `error.details["reason"]`, one of twelve fixed values: `unsupported_format`, `unreadable_document`,
  `source_url_refused`, `hash_mismatch`, `mapping_unknown`, `mapping_format_mismatch`, `mapping_no_fit`,
  `structured_source_invalid`, `structured_needs_mapping`, `repeated_ids`, `no_structure` and `no_content`.
  The messages are unchanged apart from `no_content`, below.
- **The set is a stable contract.** A value is never renamed; a new one is announced here. Treat an unknown
  value as an invalid request of unknown cause. See [Error reasons](output-format.md#error-reasons).
- **`mapping_unknown`, and a URL refused before a job exists, have no `Error`.** `ConvertDocument` aborts with
  `INVALID_ARGUMENT`, and the reason is the trailing-metadata entry `x-error-reason`.
- **An empty document now fails with `no_content`, not `no_structure`.** A document that converts to no text at
  all (an empty text file, a blank PDF) used to fail with the no-controls message. It now fails with its own.
- **`details` of a mapping or source failure gains a `reason` key** (`mapping_no_fit` for a document mapping,
  `structured_source_invalid` for a JSON, CSV or XLSX source) beside `mapping`, `count`, `problem.<n>` and
  `location.<n>`. Consumers that compare `details` for equality must allow it.
- **No schema change:** `schema_version` stays 1.7.

## A document mapping now sets `metadata.title` (no schema change)

- **What changed.** A PDF converted through a document mapping (for example `owasp-asvs-5.0.0-pdf`) returned
  `metadata.title` as `null`, or as whatever title Docling guessed. It is now the mapping's `title`, as it
  already was for structured sources. A consumer that names a catalog from `metadata.title` gets a name.
- **Unmapped documents are unchanged.** The fallback structurer keeps Docling's title or `null`.
- **No mapping file, `schema_version` or `mapping_version` changes.** The field was already a nullable string.
  Consumers that pin `metadata.title` for a mapped document must update it.

## A header row repeated in a table's body is a routine drop (no schema change)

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

## Mapping `nist-sp800-53b-pdf` reads the PM table (no schema change)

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

## Schema 1.7: a cause on every dropped entry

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

See [Output format](output-format.md#what-was-dropped).

## Schema 1.6: document mappings

- **Strict validators need the 1.6 schema copy.** `metadata.source` may now be `{kind: "document", format,
  mapping, catalog_version, node_count}`, `metadata.dropped[].type` gains `section`, and `warnings` may contain
  `mapping_rows_dropped`. Older schema copies reject a 1.6 output that uses them. 1.0 to 1.5 outputs still
  validate against the 1.6 copy.
- **Document mappings exist.** `mapping` is now accepted for PDF, DOCX, HTML and TXT, and the packaged IDs are
  in [Document mappings](document-mappings.md). Without one, documents behave as in 1.5, apart from
  `schema_version`.
- **New dependency: `google-re2`** (BSD-3-Clause), pinned in `uv.lock`. Mappings need it, and the service
  refuses to start without it. Run `uv sync` (the container images install the locked dependencies). Source builds of the wheel are
  not supported: use a platform with a cp312 wheel (Linux x86_64 or aarch64, glibc).
- **A `pypdfium2` mapping changes text compared with the fallback.** `owasp-asvs-5.0.0-pdf` reads the PDF with
  `pypdfium2`, so the same PDF converted without a mapping (docling-parse) differs in spacing and in some table
  rows. The fallback and every mapping that does not set `pdf_backend` are unchanged.
- **`section_pattern` translation.** Moving a crosscodex `section_pattern` to `lines.match` needs RE2-valid
  syntax and a full match, and one-group patterns have no equivalent (see [Document mappings](document-mappings.md)).
- **Node text is untrusted data** (see [Document mappings](document-mappings.md)).
- **The no-structure message now lists real mappings.** It named "none" before.

See [Output format](output-format.md#document-mappings).

## Schema 1.5: PDF layout repair

- **Strict validators need the 1.5 schema copy.** `metadata.structure.table_rejoin_count` is a new required
  field, and `metadata.dropped[].type` gains `row`, `furniture` and `paragraph`. Older schema copies reject
  a 1.5 output. 1.0 to 1.4 outputs still validate against the 1.5 copy.
- **Guessed-structure text changes for some PDFs.** A table continued on the next page is now one table,
  with the repeated header rows removed, and a short text repeated in the page margin on 3 or more pages
  is removed. Control text and IDs derived from such a PDF can differ from 1.4. Each removal is listed in
  `metadata.dropped`, and a join adds the `table_rejoined` warning. Other formats are unchanged.
- **crosscodex needs no change.**

See [Output format](output-format.md#pdf-layout-repair).

## Schema 1.4: documents are returned as structure

- **Layout is gone.** A converted PDF, DOCX, HTML or text document no longer returns raw headings and
  paragraphs. It returns the controls the fallback structurer found, with `id`, `role`, `title`, `text` and
  `page` (`title`, `text` and `page` may be `null`), and `metadata.structure_method` (`heading`, `table` or `pattern`). A consumer that read layout
  must read elements with an `id`, and one that validates against the schema needs the 1.4 copy.
- **Prose-only documents now fail.** A document with no headings, tables or numbered lines the structurer
  recognises fails with `ERROR_CODE_INVALID_ARGUMENT` (`No controls found in this <format> document ...`)
  and stores nothing. The message suggests a document mapping; since 1.6 these exist (see
  [Document mappings](document-mappings.md)), and without one for the publisher such a document cannot be converted.
- **New `section` role.** A clause that splits into sub-clauses has role `section`: it is not itself a
  requirement and has clause children.
- **Larger documents.** Document output now repeats text (each node's `content` and `text`; a section's `text`
  includes its clauses), so a document near `max_extraction_length` may now exceed it.
- **The container offline check** (`task test:container`) now converts the NIST excerpt, because the old
  `sample.pdf` is prose-only and fails.

See [Output format](output-format.md#document-structure).
