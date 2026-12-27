# Contributing to CrossCodex Ingestion

This is the document-ingestion service for [CrossCodex](https://github.com/complytime-labs/crosscodex). Read the
[README](README.md) first for what it does.

## Prerequisites

- **Python** >= 3.12
- **uv** ([docs.astral.sh/uv](https://docs.astral.sh/uv/)) - Python package manager
- **Task** ([taskfile.dev](https://taskfile.dev)) - build automation
- **Git LFS** ([git-lfs.com](https://git-lfs.com/)) - the PDF, DOCX and XLSX test fixtures are stored in LFS; run
  `git lfs pull` if you cloned without it
- **Podman** - only for `task test:container` (`task compose:up` also accepts docker compose)
- **grpcurl** - only for the example requests in the README

## Getting Started

1. Fork the repository and clone your fork:
   ```bash
   git clone git@github.com:<your-user>/crosscodex-ingestion.git
   cd crosscodex-ingestion
   ```

2. Install dependencies and generate the protobuf stubs (they are gitignored, and nothing imports without them):
   ```bash
   task setup
   task proto
   ```

`task --list` shows every task. To run the service from a checkout, see [Run from source](docs/usage/getting-started.md).

## Development Workflow

1. Open an issue first for large features or changes to the gRPC API or the output schema.
2. Create a branch from `main`, named `<type>/<short-description>` (for example `fix/repeated-header-rows`).
3. Write tests first: test, see it fail, implement, see it pass.
4. Run lint and the unit tests before submitting:
   ```bash
   task lint
   task test
   ```

## Commit Messages

Use [Conventional Commits](https://www.conventionalcommits.org/): imperative mood, a scope where it helps, subject
line up to about 72 characters, and a body that says why.

```
feat(convert): hand a document with no structure back unstructured on request
fix(mapping): set the output title from a document mapping
docs(readme): explain what the service is and move reference material out
build(deps): bump filelock to 4.4.2
```

## Pull Requests

- Reference the related issue (e.g., "Closes #123").
- Describe **what** changed and **why**.
- Keep PRs focused: one logical change per PR.
- All CI checks must pass before review.

## Testing

Run tests through `task`, not raw `pytest`: the tasks set the environment and write results to `.test-output/`
(gitignored).

| Task | Runs | Needs |
|------|------|-------|
| `task test` | `tests/unit/` (alias of `task test:default`; `MODE=llm` for terse output) | `task proto` done |
| `task test:integration` | `tests/integration/`: real conversions through the service | Docling models; downloads them on first run (several GB) unless `DOCLING_ARTIFACTS_PATH` is set |
| `task test:container` | builds the standard and FIPS images and checks each one's `HEALTHCHECK` and an offline PDF conversion (`VARIANTS="standard"` for one) | podman, Git LFS |
| `task test:acceptance` | `tests/acceptance/`: full-document runs of the shipped document mappings; downloads the ASVS release, about 15 minutes | Docling models, network |
| `task test:all` | unit, then integration | as above |
| `task proto:compat` | the shared proto is wire-compatible with crosscodex's copy on `main`, both ways; CI runs it | network |
| `task test:models` | downloads the pinned models to `.test-output/docling-models` | network |

Layout and markers:

- `tests/unit/` has no external services and no models. Most spec files are named after the module they test.
- `tests/integration/` is marked `integration`. The conversion tests that need Docling's models skip, rather
  than fail, when `DOCLING_ARTIFACTS_PATH` is not a directory; `task test:integration` sets it for you.
- `tests/acceptance/` is marked `acceptance`. `pyproject.toml` excludes that marker by default (`-m 'not
  acceptance'`), so only `task test:acceptance` runs it.
- `tests/container/` holds the script run inside the images by `task test:container`.
- `tests/fixtures/` holds the inputs. Each directory's `PROVENANCE.md` says where an excerpt came from and how it was
  trimmed; the `NOTICE` files carry the third-party licences. Never commit fixtures that contain credentials.
- `tests/fixtures/fallback/*/golden.json` come from crosscodex's Go structurer. Regenerate them only with
  `task fixtures:fallback-goldens CROSSCODEX_DIR=<crosscodex checkout>`.

Write negative cases too: for input handling and security checks, test that bad input is rejected with an actionable
message and that nothing is stored.

## The proto shared with crosscodex

`proto/crosscodex/v1/common.proto` and `ingestion.proto` have a twin in crosscodex. The two copies must stay
wire-compatible, not identical, and the repositories release independently. After changing either file, run
`task proto:compat`. Adding fields, messages and RPCs and renaming fields pass; renaming an enum value fails, so add
a new value instead. Details: [Proto contract](docs/dev/proto-contract.md).

## Releases

Maintainers tag `vX.Y.Z` after bumping the version in `pyproject.toml`; a workflow publishes the images. Steps,
including the first-time step of making the ghcr.io package public: [Releasing](docs/dev/releasing.md).

## Dependencies

Dependencies are pinned in `uv.lock`, and the images install exactly what it pins. After changing `pyproject.toml`,
run `uv lock` and commit both files. Say in the PR why a new dependency is needed and what its licence is.

## Code Style

- Follow existing patterns in the codebase. Read surrounding code before editing; [Architecture](docs/dev/architecture.md)
  maps the modules.
- Run `task lint` (ruff check, ruff format check, mypy) and fix any issues before submitting.
- Do not introduce new linters or formatters without discussion.
- Update the docs when behaviour changes: user docs in `docs/usage/`, maintainer docs in `docs/dev/`. A change that
  consumers of the output or the gRPC API must act on gets an entry in [Upgrading](docs/usage/upgrading.md).

## License

By contributing, you agree that your contributions will be licensed under the [Apache License 2.0](LICENSE).
