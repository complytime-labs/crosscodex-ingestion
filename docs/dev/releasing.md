# Releasing

For maintainers. Back to the [developer docs](README.md). Versions are `X.Y.Z` in `pyproject.toml`; the Git tag is
`vX.Y.Z`. crosscodex is versioned separately and a release here does not wait for one there (see
[Proto contract](proto-contract.md)).

## Procedure

1. On a branch, set `version` in `pyproject.toml` and run `uv lock`, which updates the project's own entry in
   `uv.lock`. Update the version in the README's "Status" line. Describe changes that callers or operators must act
   on in [Upgrading](../usage/upgrading.md).
2. Merge to `main` once CI passes, including `proto-compat`.
3. Tag the merge commit and push the tag:
   ```bash
   git tag vX.Y.Z
   git push origin vX.Y.Z
   ```

## What the workflow does

[`.github/workflows/release.yml`](../../.github/workflows/release.yml) runs on every `v*` tag, in order, and a
failure stops the later jobs:

1. **verify**: the tag must equal `v` plus `uv version --short`, otherwise it fails with the fix (delete the tag and
   tag the commit whose `pyproject.toml` says that version). Then `task proto`, `task lint` and `task test:default`.
2. **images**: builds `Dockerfile` and `Dockerfile.fips` for `linux/amd64` and pushes
   `ghcr.io/complytime-labs/crosscodex-ingestion:vX.Y.Z` and `:vX.Y.Z-fips`, with BuildKit provenance and an SBOM,
   then attests build provenance for each image digest with `actions/attest`. There is no `:latest` tag.
3. **release**: creates the GitHub release for the tag with generated notes. It exists only if both images were
   pushed and attested.

No wheel is built or published; `task build` makes one locally, and it needs the generated stubs
(`task build` generates them and refuses to run without them).

## First release only

A package that a workflow creates in ghcr.io is private until someone with admin rights on the organisation makes
it public: in GitHub, open the organisation's Packages, select `crosscodex-ingestion`, then Package settings,
Change visibility, Public. Until then `podman pull` fails for everyone outside the organisation. The images' `org.opencontainers.image.source` label
links the package to this repository.

## If a release fails

A tag whose **verify** job fails published nothing: delete the tag (`git push --delete origin vX.Y.Z`), fix the
cause and tag again. If **images** fails after one image was pushed, that tag exists in ghcr.io; do not reuse the
version, bump it. Pushed versions are never rebuilt or overwritten.
