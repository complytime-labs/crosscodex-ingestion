# Architecture

For contributors who need to find their way around the code. Back to the [README](../../README.md).

```mermaid
%%{init: {'theme': 'base', 'themeVariables': {
  'primaryColor': '#2f6dab',
  'primaryTextColor': '#1e1e1e',
  'primaryBorderColor': '#7c8ba1',
  'lineColor': '#7c8ba1',
  'edgeLabelBackground': '#eef2f8',
  'tertiaryColor': 'transparent',
  'tertiaryTextColor': '#7c8ba1',
  'tertiaryBorderColor': '#7c8ba1',
  'clusterBkg': 'transparent',
  'clusterBorder': '#7c8ba1',
  'titleColor': '#7c8ba1',
  'noteBkgColor': '#eef2f8',
  'noteTextColor': '#1e1e1e',
  'fontFamily': 'system-ui, sans-serif'
}, 'themeCSS': '.node .nodeLabel{color:#ffffff!important;fill:#ffffff!important;}'}}%%
flowchart LR
  req["gRPC request"] --> svc["service.py"]
  svc --> disp["dispatch.py"]
  disp -->|embedded| worker["worker.py"]
  disp -->|distributed| nats["NATS JetStream, consumer outside this repo"]
  worker -->|document| conv["converter.py, Docling subprocess"]
  conv --> ext["extractor.py"]
  worker -->|mapping| struct["structured.py, structured subprocess"]
  ext --> check["output_schema.py check"]
  struct --> check
  check --> store["storage.py"]
  store --> state["state.py"]
  worker -.-> audit["audit.py, NATS JetStream audit events"]
  worker -.-> att["attestation.py, in-toto"]
  classDef sysA fill:#2f6dab,color:#ffffff,stroke:#7c8ba1
  classDef sysB fill:#1d7848,color:#ffffff,stroke:#7c8ba1
  classDef sysC fill:#7457b8,color:#ffffff,stroke:#7c8ba1
  classDef sysF fill:#5c6a82,color:#ffffff,stroke:#7c8ba1
  class req,svc,disp sysA
  class worker,conv,ext,struct,check sysB
  class store,state sysC
  class nats,audit,att sysF
```

The service has three primary components:

1. **gRPC Service** (`service.py`, `server.py`): Handles `ConvertDocument`, `GetDocument`, and `ListDocuments` RPCs.
2. **Dispatch Layer** (`dispatch.py`): Routes jobs to either embedded workers or NATS JetStream.
3. **Worker** (`worker.py`): Fetches, validates, converts, extracts, stores, and attests documents.

`ListDocuments` query semantics live in `listing.py`. Both state backends fetch the tenant's records and
delegate to `apply_list_query`, which sorts in memory and paginates by keyset: the page token holds the
last record's sort values plus `document_id` and a hash of the filters and sort, so it is rejected when
reused with a different query. This is O(n log n) per request, which is fine for the current record counts.

```
gRPC Request → Dispatch → Worker → [Converter → Extractor | Structured] → Output schema check → Storage → State → Response
```

**Security Modules:**
- `security.py`: SSRF prevention, URL validation, content type detection, resource limit enforcement. URL fetches connect directly and ignore `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY`: the address actually connected to is checked against the blocked ranges, and through a proxy that check would only see the proxy.
- `converter.py`: Async subprocess-based Docling execution with rlimits and timeout. The subprocess is resource-limited, and its process group is killed on timeout or cancellation. It is not a security sandbox: it runs as the service's uid (so it can read the attestation signing key and the mTLS key files), and `HF_HUB_OFFLINE=1` only stops Docling fetching models, it does not block the network. Network policy is the container operator's job. The worker allows only the one Docling format the service validated (`allowed_formats`), so Docling never re-sniffs the input; `txt` bypasses Docling and becomes one paragraph per blank-line-separated block. A Docling parse failure exits 4 with a reason file and reaches the client as `INVALID_ARGUMENT` ("The input could not be parsed as <format>: <reason>"); any other worker failure stays `INTERNAL`
- `extractor.py`: Structured element extraction from Docling output
- `layout_repair.py`: The table cell model, removal of unlabelled running headers and footers, and rejoining of PDF tables continued across a page break (design: "Layout repair" below)
- `heading_levels.py`: Heading levels for PDF headings Docling leaves flat, inferred from section numbering
- `html_backend.py`: Docling HTML backend that drops navigation and, on pages with a main landmark, page-level `<header>`/`<footer>` before conversion, and applies the HTML profile a page matches (design: [docs/dev/html-profiles.md](html-profiles.md))
- `output_schema.py`: Validates every output against the versioned output schema before it is stored (design: [docs/dev/output-schema.md](output-schema.md))
- `quality.py`: Measures structure signals (`metadata.structure`) from the extracted elements
- `html_profile.py`, `html_profiles/`: Load, validate and register HTML profiles at startup; the packaged profiles are the `*.yaml` files in `html_profiles/` (maintainer notes: [docs/dev/html-profiles.md](html-profiles.md))
- `fallback.py`: The fallback structurer for documents: a Python port of crosscodex's Go cascade (heading, table and pattern tiers, then clause decomposition) over the extractor's layout, producing `structured.TreeNode`s that `structured.emit_elements` writes out. Design: [docs/dev/output-schema.md](output-schema.md#14-document-structure)
- `mapping.py`: Loads, validates and registers mappings (structured and document) at startup, compiling every document pattern with RE2
- `document_mapping.py`: Reads the repaired layout through a document mapping into `structured.TreeNode`s, in the Docling worker (design: "Document mappings" below)
- `structured.py`: Reads JSON, CSV and XLSX through a mapping into elements, in the structured worker subprocess (design: [docs/dev/structured-sources.md](structured-sources.md))

**Supporting Modules:**
- `state.py`: Management of the state of document records (async interface; memory, or Redis via `redis.asyncio`)
- `storage.py`: Blob storage (filesystem or S3)
- `attestation.py`: Generation of metadata for in-toto links
- `audit.py`: Publisher of audit events to `tenant.<tenant_id>.audit.ingestion`. This is a core NATS publish, with no JetStream acknowledgement: events are captured durably only if the operator defines a JetStream stream on `tenant.*.audit.ingestion`. Without `NATS_URL`, events go to the log instead. With `NATS_URL` set but NATS disconnected, `publish` raises `AuditUnavailableError` and does not drop the event silently.
- `nats_connection.py`: The single NATS connection that audit and distributed dispatch share. `build_nats_tls_context` turns the `NATS_TLS_*` variables into a TLS context, or rejects a cert without its key (or the reverse) at startup. `NatsConnection.start()` returns at once. A background loop then connects with exponential backoff (1 s, doubling to 60 s), and each failure is logged as one WARNING line without a traceback. nats-py retries the first connect once on its own, so each loop attempt makes two tries. After the first connect, the client's reconnect limit is lifted (`options["max_reconnect_attempts"] = -1`), and nats-py reconnects without end. `available` is True only while the client is connected. `ConvertDocument` checks it and returns `UNAVAILABLE` while it is False, so the service never accepts a job whose audit event it cannot publish. The client message leaves out the NATS URL (CWE-209), which is logged instead. `NatsUnavailableError` (and its subclass `AuditUnavailableError`) is raised when a publish finds NATS down. If the job publish in `NatsDispatch` raises it after the check passed, `ConvertDocument` marks the new record `FAILED` (UNAVAILABLE) and aborts `UNAVAILABLE`. `worker.record_failure` logs a lost audit event at WARNING after it writes the `FAILED` state. `EmbeddedDispatch`'s done callback retrieves and logs any exception that escapes `run_conversion`.
- `config.py`: Pydantic settings with environment variable overrides

## Document structure

Every document conversion ends in `fallback.structure_layout`, inside the conversion subprocess in
`converter.py`, after `extract_elements` and after `quality.measure_structure` has measured the layout.
Its result goes through the same `emit_elements` as structured sources, so one output schema serves both.

- **It runs in the sandbox.** The patterns and the decomposition run over untrusted document text. In the
  rlimit-sandboxed subprocess a runaway regex meets the CPU and wall-clock kill instead of stalling the
  service. Every regex is ASCII-only and listed in `fallback.REGEXES`; `test_fallback_adapter.py` checks the
  flags and `test_fallback_redos.py` checks that match time stays linear.
- **No outcome leaves the sandbox as text.** The worker signals "no content", "no structure" and "repeated IDs" by exit
  code (the parent reads the winning tier's name from a file and accepts only the three known names), and the parent builds the
  client message from the format and registry mapping IDs, never from the document.
- **Nothing is dropped silently, and it departs from Go in two places.** The pattern tier keeps the lines after
  a numbered line as that control's text, and `structure_layout` returns the layout elements no control holds, which
  the worker records as `outside_structure` dropped entries. Both are pinned by tests
  (`tests/unit/fallback_golden.py`, `test_fallback_outside.py`); the design is in
  [docs/dev/output-schema.md](output-schema.md#18-text-the-structurer-left-out-and-documents-handed-back-unstructured).
- **A document with no structure can be handed back (`allow_unstructured`, schema 1.8).** The service has no model
  access, so the choice to refuse or to return the layout belongs to the caller. Only the no-structure outcome is
  affected: the worker emits the extractor's elements as they are (structure_method `none`, no role) instead of exiting
  `NO_STRUCTURE_EXIT_CODE`. The flag travels in the job metadata from `service.ConvertDocument` to the worker's stdin
  and is dropped when a mapping is given.
- **It has no tuning.** The cascade is frozen at crosscodex's default structuring settings (heading repeats
  over 3 dropped, decomposition at 40 words, no keyword filter or print-artefact patterns). The service
  version plus `structure_method` reproduces a result, which an environment variable would break because
  settings are not recorded per output. crosscodex's non-default knobs are for mapping rules.
- **Parity is pinned by goldens.** `tests/fixtures/fallback/*/golden.json` is crosscodex's own output for
  each `input.json`, and the unit tests require the port to match it. After a deliberate change, regenerate
  them with `task fixtures:fallback-goldens CROSSCODEX_DIR=<crosscodex checkout>`: it runs the capture
  program in `tests/fixtures/fallback/capture/` at the pinned crosscodex commit in a temporary worktree.
  `tests/fixtures/fallback/PROVENANCE.md` records the inputs.
- **Departures from the Go cascade.** (1) Clauses nest under their nearest enclosing section. Go's
  `DecomposeText` overwrites the inner call's parent, which leaves a middle section childless, and schema
  1.4 rejects a childless section. The goldens are corrected the same way. (2) Items carry a `page`, which
  Go has no field for. (3) An empty layout is "no structure" here, as for any layout no tier can use.

## Document mappings

A document (PDF, DOCX, HTML, TXT) named with a mapping is structured by `document_mapping.apply_mapping` instead
of the fallback. It runs in the same place: the Docling worker, after `extract_elements` (so after layout
repair) and `quality.measure_structure`, and its tree goes through `structured.emit_elements`. It builds
`TreeNode`s itself and does not reuse `structured.build_tree`, which reads the `rows`/`nodes` spec and quotes
IDs in its messages. Semantics are in the mapping schema's descriptions and the README.

- **Routing.** `json | csv | xlsx` mappings go to `convert_structured`. A document mapping takes the ordinary
  fetch, sniff and validate path; the validated format must equal the mapping's, else `INVALID_ARGUMENT`
  (`worker.py`). The parent passes `{html_profiles, mapping: {document, sha256}, limits}` to the worker on
  stdin. The parent already verified the hash, so the worker does not re-hash.
- **Backend per mapping.** `document.pdf_backend` picks the PDF converter: `docling_parse` (Docling's
  default) or `pypdfium2`. The default stays global because a switch regresses other PDFs. Measured on every
  committed PDF fixture plus the full CPG and SP 800-53B: SP 800-53B rows with unreadable baselines go from 31
  to 194 (columns merge; measured before the mapping read the PM table, #38), the 53B excerpt's rejoins from 2 to 0, the 800-53r5 excerpt loses a real heading under
  the fallback, and CPG gains spurious controls. The other side: `docling_parse` loses inter-word spaces in
  the ASVS PDF (213 of 345 texts equal the JSON release after whitespace collapse; `pypdfium2` gives 299
  after quote and dash folds) and lets 5 rows' text drift into the next row. So ASVS declares `pypdfium2`
  and 53B keeps the default. The backend is inside the hashed mapping, so it is attested without a new output
  field.
- **RE2.** Every pattern compiles with `google-re2` (`re2` module), UTF-8, `max_mem` 8 MiB (`PATTERN_MAX_MEM`),
  at most 512 characters (`MAX_PATTERN_LENGTH`), full match, so matching is linear on untrusted text.
  `log_errors` is off so pattern text never reaches stderr. The registry compiles at load and refuses to start
  on any pattern error, naming the file and field path only; the worker compiles again and treats a failure
  as an internal error. If `re2` cannot be imported, every mapping load fails.
- **Folds are a closed set** (`whitespace`, `quotes`, `dashes`), applied before matching. There are no
  replacement rules: they would let a mapping rewrite requirement text.
- **Layout repair cannot be disabled** by a mapping: its repair is fixed per release (a knob would break
  reproducibility).
- **Coded error channel.** A mapping problem or limit exits with `DOCUMENT_MAPPING_EXIT_CODE = 7` and the
  worker writes `error.json`: `{"kind": "problems", "mapping", "count", "problems": [{code, selector, ...integers}]}`
  or `{"kind": "limit", "mapping", "setting", "limit"}`. `converter._document_mapping_error` validates it
  strictly: known `kind`, `mapping` equal to the job's, `code` from the closed set (`_PROBLEM_SHAPES`),
  `selector` matching `^document\.(headings|lines|parent|tables\[\d{1,2}\])$` and declared by the parent's
  own copy of the mapping, every other value a non-negative integer, and exactly `min(count, 20)` problems
  listed. The parent renders the messages from its own templates (`_PROBLEM_MESSAGES`) and raises
  `StructuredSourceError` (`INVALID_ARGUMENT`) or `StructuredLimitError` (`RESOURCE_EXHAUSTED`); anything
  else is an internal error. Locations are integers (`page`, `heading` or `table`, `row` or `line`).
- **Scope of the no-document-text rule (R6).** It covers this channel: nothing a compromised worker writes
  there can put document text in a client message, log line or audit record. Two older channels shared by
  every conversion are unchanged: a crashed worker's raw stderr in internal-error logs, and exit 4's parse
  reason of up to 200 characters. An unexpected exception in the mapping step writes only its class name.
- **Unreadable rows are dropped and reported**, not guessed. `dropped` entries from a mapping name selectors
  (`document.tables[0]`, `document.drop.sections[1]`), never document text. A group left childless only by
  unreadable rows is removed with a `heading` entry (crosscodex rejects empty groups); a childless group
  without such drops is the `group_without_children` problem. A table dropped whole (width mismatch) sets
  `rows_dropped` but does not mark its heading unreadable, so it never prunes its group: a group whose only table
  was dropped whole still fails, because losing a table of controls inside a successful conversion is the worse
  outcome.
- **Acceptance.** `task test:acceptance` runs the full-document comparison against the publishers' structured
  releases (downloads the ASVS PDF, which is not committed); the pinned expectations are in
  `tests/fixtures/layout/`.

## Error reasons

`error_reason.py` (standard library only) holds `ErrorReason`, the closed set behind `Error.details["reason"]`,
and `ReasonedValueError`, a `ValueError` that carries one. Each caller-fixable failure raises a
`ReasonedValueError` at its own site (`security.py`, `converter.py`, `worker.py`; `StructuredSourceError` derives
it from its subject), and `run_conversion` records `details = {"reason": ...}` for it. There is deliberately no default: a plain
`ValueError` stays `INVALID_ARGUMENT` with no reason, so a missing one is visible instead of mislabelled. A
new `ValueError` site on the request path needs a reason (add a value if none fits, and say so in
[Upgrading](../usage/upgrading.md)); `tests/unit/test_error_reason.py` pins the set, each site, and the consumer docs.

The two refusals made before a job exists (`mapping_unknown`, and a URL that needs no DNS to refuse) have no
`Error` to carry details, so `service.ConvertDocument` sends the reason as the trailing-metadata entry
`x-error-reason` of the abort. `DocumentLimitError` (`RESOURCE_EXHAUSTED`) and everything internal have no reason.

## Dropped entries

Every drop site builds its entry with `dropped.dropped_entry(type, page, cause, reason)`; `dropped.py` imports only
the standard library because the sandboxed worker imports it. `Cause` holds the eight values of the schema's
`cause` enum, each site passes exactly one, and the schema requires it from 1.7. The loss partition is one
rule: a cause that is not one of the five routine values. The schema description and
`docs/usage/output-format.md` state it, so a later cause is a loss to every consumer until they learn it.

- **Reasons are templates.** A reason names mapping paths, integers and, for an export failure, the exception
  class name. `extractor.py` keeps the name only when it fully matches `[A-Za-z_][A-Za-z0-9_]{0,63}`, so a valid
  conversion cannot fail the schema's 256-character ASCII bound for `reason`. Exception messages are never used,
  because Docling's may quote cell text.
- **`body_row_count`** is set only where a mapping drops a table whole: `len(cells)` minus the header rows of the
  merged grid. Where an export failed there is no reliable grid, and where it exported nothing the grid has no
  rows by construction.
- **Bounds are gated to 1.7**, so stored 1.0 to 1.6 outputs still validate. `dropped` has no `maxItems`: a fixed
  number would fail a valid large conversion, and the document limits already bound it.

### What the parent does not trust the worker for

The worker is a sandboxed subprocess. The schema bounds the shape of what it writes, and the parent adds three
checks the schema cannot express. Each raises `OutputSchemaError` naming the rule and the location, never the
value. The `schema_version` check (1) runs in `converter._stamp`, before schema validation, because the version
selects which rules the schema applies. The two warning-code checks (2 and 3) are `worker._check_structure_warnings`;
they run after schema validation, so the lists they walk are already at most 32 short strings, and before the
dropped-entry log lines and the metrics.

1. **The worker cannot set `schema_version`.** `converter._stamp` builds `{"schema_version": SCHEMA_VERSION,
   **output}`, so a key in the worker's JSON would win, and output claiming `1.6` skips every 1.7 rule. `_stamp`
   rejects the key, on the document path and the structured path.
2. **A document conversion's `metadata.structure.warnings` holds only codes a document conversion emits.**
   `DOCUMENT_STRUCTURE_WARNING_CODES` is `no_headings`, `table_rejoined` and `mapping_rows_dropped`, built from
   the constants where each is emitted. It applies to every non-structured conversion, HTML included. Each code
   becomes a Prometheus label value, and the schema's length bound alone would let a worker mint a new label on
   every conversion. `CONVERSION_WARNING_CODES` (`html_profile_ambiguous`) stays separate so that
   `conversion_warnings` cannot inject `no_headings` or `mapping_rows_dropped`.
3. **No repeated warning code**, in `structure.warnings`, in `conversion_warnings`, or between the two after
   they are folded together. The schema has no `uniqueItems`: the validator's check is quadratic on unsortable
   items and runs even after `maxItems` fails. A repeat would also double a metric increment.

The schema leaves warning codes open-ended for consumers. These checks narrow only what this service's worker may
assert; the parent and worker ship together, so a code added later is added to the set in the same change.

## Layout repair

`layout_repair.py` repairs PDF layout inside `extractor.py`, before the structurer sees it. The worker runs
in this order, and the order matters:

1. **Furniture** (`find_furniture`): finds body TEXT/PARAGRAPH items repeated in the page margin. This
   comes first because removed furniture is transparent to a table join: a footer between two parts of a table
   must not keep them apart.
2. **Walk with rejoin** (`plan_rejoins`, then the extractor's walk): each chain of table parts is emitted as
   one element at its first part (`render_chain`), later parts emit nothing, removed items are listed in
   `dropped`.
3. **Measure** (`quality.measure_structure`): runs on the repaired layout, so `table_rejoin_count` and the
   `table_rejoined` warning come from the `row_pages` the walk wrote.
4. **Fallback** (`fallback.structure_layout`): reads the layout. Of the cell model only `row_pages` is read
   today (here and by step 3). The table tier gives each control its row's page from `row_pages` when the
   list aligns with the rows (header plus every body row), else the table's page. `cells` and `header_rows`
   are read only by document mappings (`document_mapping.py`, "Document mappings" below). None of the three reaches the
   output: `structured.emit_elements` builds output elements from the structure tree, not from layout
   elements.

Why these choices:

- **Cell model.** `table_cells` reads Docling's grid as strings, so later steps never re-parse Markdown.
  `header_rows` counts leading rows with a `column_header` cell where every non-empty cell is one; the join
  compares them. A rich cell reads its referenced item's text, as the Markdown export does.
- **Fail closed.** The join compares headers exactly (Go-whitespace collapse, case-sensitive, no digit
  folding). Docling sometimes reads a repeated header differently on a later page, and those splits
  stay split; see `tests/fixtures/layout/PROVENANCE.md` for the measured cases. An unjoined table's
  `content` stays byte-identical to Docling's Markdown, so only joined tables change.
- **No document text in diagnostics.** A `dropped` reason holds only integers, except an export failure's reason, which
  may end in the exception class name, kept only when it is a bounded identifier (see "Dropped entries"). `render_chain`
  raises a `RuntimeError` naming pages and the exception type, with the cause suppressed, since Docling's messages may
  quote cell text.
- **Frozen constants.** `FURNITURE_MIN_PAGES = 3`, `FURNITURE_MARGIN = 0.10` and `FURNITURE_MAX_CHARS = 100`
  are not configuration, like the structurer's other choices, so a service version reproduces a result.
- **Unknown is kept.** An occurrence with no bbox or page size is outside the margin, so an unknown position
  never removes text.
- **PDF only.** Both repairs run only when `format_hint == "pdf"`; other formats have no pages.
- **Fixtures.** Real-document fixtures, their capture command and the feasibility gate are in
  `tests/fixtures/layout/PROVENANCE.md`.
