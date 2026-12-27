# Proto contract with crosscodex

For maintainers. Back to the [developer docs](README.md).

crosscodex-ingestion and crosscodex release independently. Each keeps its own copy of
`crosscodex/v1/common.proto` and `ingestion.proto` (here under `proto/`, in crosscodex under `api/proto/`). The
copies must stay wire-compatible, not identical; neither is generated from the other. Fields added on one side are
ignored by the other, and no version of one requires a matching version of the other.

## `task proto:compat`

```bash
task proto:compat
```

Needs network access, `curl` and `git`. It downloads a pinned, checksum-verified `buf`, fetches the two files from
crosscodex's `main` branch, and runs `buf breaking` in both directions (this copy against theirs, theirs against
this copy). CI runs it as the `proto-compat` job. The script is
[`.taskfiles/scripts/proto_compat.sh`](../../.taskfiles/scripts/proto_compat.sh), which has the rule list.

Passes: a new field, message or RPC on either side; a renamed field (field names are not on the wire); changed
comments.

Fails: a field number whose type or cardinality differs between the copies, an RPC that differs, and a renamed
enum value. The enum rule is stricter than the wire needs, on purpose: an enum value number given a new meaning is
otherwise invisible, because on the wire it is only the number. To rename an enum value, add a new value under an
unused number and keep the old one (reserve a number you retire).

When it fails because crosscodex's `main` changed, the fix goes in whichever repository broke the contract; a
change that is only additive on either side never needs the other to follow.
