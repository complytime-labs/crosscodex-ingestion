# Document mappings

For operators who convert PDF, DOCX, HTML or TXT documents and write or register document mappings. Back to the
[README](../../README.md); the JSON, CSV and XLSX equivalent is [Structured sources](structured-sources.md).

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
[Registering a mapping](structured-sources.md#registering-a-mapping)). The service refuses to start
if one is invalid.

**Writing one.** A file has `mapping_version: 1`, `id`, `title`, `version`, `group_levels` and
`source: {format, release}` as for structured sources, plus a `document` block (and no `nodes` or `rows`).
The schema is
[`mapping-v1.schema.json`](../../src/crosscodex_ingestion/schemas/mapping-v1.schema.json); the packaged
`owasp-asvs-5.0.0-pdf.yaml` and `nist-sp800-53b-pdf.yaml` in
[`src/crosscodex_ingestion/mappings/`](../../src/crosscodex_ingestion/mappings/) are worked examples.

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
| `pdf_backend` | PDF text extraction library. `docling_parse` (default) is what every other PDF uses. `pypdfium2` keeps inter-word spaces that `docling_parse` loses in some PDFs, but reads tables differently (see [Upgrading](upgrading.md#schema-16-document-mappings)). Part of the hashed mapping, so it is attested. |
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
  [Limits](structured-sources.md#limits)).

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
