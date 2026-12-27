#!/usr/bin/env bash
# Check that this repository's copy of the proto shared with crosscodex is wire-compatible with
# crosscodex's copy on its main branch, in both directions.
#
# Usage: .taskfiles/scripts/proto_compat.sh <work dir>   (run it through `task proto:compat`)
#
# Each repository keeps its own copy of crosscodex/v1/common.proto and ingestion.proto and
# releases on its own version. The copies may differ (new fields, messages or RPCs on either
# side, renamed fields, comments); they must not disagree on the wire. Only those two files are
# compared: crosscodex's other proto files are not part of the contract.
#
# Needs curl, git and network access to github.com. Downloads a pinned buf into <work dir>/bin.
set -euo pipefail

work_dir="${1:?Usage: $0 <work dir>}"
repo_root="$(cd "$(dirname "$0")/../.." && pwd)"
crosscodex_repo=https://github.com/complytime-labs/crosscodex
shared_files=(common.proto ingestion.proto)

# buf v1.71.0, the version crosscodex pins in its go.mod, so both repositories judge the
# contract with the same rules. The SHA-256 values are copied from the release's sha256.txt,
# whose minisign signature verifies against buf's published key
# RWQ/i9xseZwBVE7pEniCNjlNOeeyp4BQgdZDLQcAohxEAH5Uj5DEKjv6.
buf_version=1.71.0
buf="${work_dir}/bin/buf-${buf_version}"

# Rules: the WIRE category minus the rules that report a field, enum value or reserved range
# present on only one side. Run in both directions, those would fail every addition made in
# either repository, and a number known to only one side cannot be misread by the other.
# ENUM_VALUE_SAME_NAME is added because an enum value number given a new meaning is otherwise
# invisible (on the wire it is just the number); rename an enum value by adding a new one.
buf_config='version: v2
breaking:
  use:
    - WIRE
    - ENUM_VALUE_SAME_NAME
  except:
    - FIELD_NO_DELETE_UNLESS_NUMBER_RESERVED
    - ENUM_VALUE_NO_DELETE_UNLESS_NUMBER_RESERVED
    - RESERVED_MESSAGE_NO_DELETE
    - RESERVED_ENUM_NO_DELETE'

install_buf() {
	local os arch platform asset expected actual
	os="$(uname -s)"
	arch="$(uname -m)"
	platform="${os}-${arch}"
	case "$platform" in
	Linux-x86_64)
		asset="buf-Linux-x86_64"
		expected=d3de2838c68a5759ca276884254bc70df4e4ad185d6ed5f65f327b6ce6363eab
		;;
	Linux-aarch64 | Linux-arm64)
		asset="buf-Linux-aarch64"
		expected=041c15f3a8c4bd6cf36285d7a9ef290cd3e2536ef3bfd3de64d1f70cc5144c6e
		;;
	Darwin-x86_64)
		asset="buf-Darwin-x86_64"
		expected=076bff7d3938a813cdcdd8c0ab99234b7c88c875c77b3a58c0f2e240c3a2783d
		;;
	Darwin-arm64)
		asset="buf-Darwin-arm64"
		expected=6fd1bcc0db56089912a763327ad06f2ab86349a11a548194bd4af34a7ab80416
		;;
	*)
		echo "error: no pinned buf binary for ${platform}. Add its SHA-256 from the v${buf_version} release's sha256.txt to $0." >&2
		exit 1
		;;
	esac
	mkdir -p "$(dirname "$buf")"
	curl --silent --show-error --fail --location --output "${buf}.partial" \
		"https://github.com/bufbuild/buf/releases/download/v${buf_version}/${asset}"
	if command -v sha256sum >/dev/null 2>&1; then
		actual="$(sha256sum "${buf}.partial" | cut -d' ' -f1)"
	else
		actual="$(shasum -a 256 "${buf}.partial" | cut -d' ' -f1)"
	fi
	if [[ $actual != "$expected" ]]; then
		rm -f "${buf}.partial"
		echo "error: ${asset} v${buf_version} has SHA-256 ${actual}, expected ${expected}; not installed. Retry; if it persists, the download was altered." >&2
		exit 1
	fi
	chmod +x "${buf}.partial"
	mv "${buf}.partial" "$buf"
}

[[ -x $buf ]] || install_buf

commit="$(git ls-remote "${crosscodex_repo}.git" refs/heads/main | cut -f1)"
if [[ -z $commit ]]; then
	echo "error: could not resolve crosscodex's main branch at ${crosscodex_repo}; check network access to github.com" >&2
	exit 1
fi

# Both copies go into fresh directories with the same rules, so buf sees exactly the two
# shared files on each side and the paths in its messages name the side they come from.
ours="${work_dir}/crosscodex-ingestion"
theirs="${work_dir}/crosscodex-${commit}"
rm -rf "$ours" "${work_dir}"/crosscodex-*
mkdir -p "${ours}/crosscodex/v1" "${theirs}/crosscodex/v1"
for f in "${shared_files[@]}"; do
	cp "${repo_root}/proto/crosscodex/v1/${f}" "${ours}/crosscodex/v1/${f}"
	curl --silent --show-error --fail --location --output "${theirs}/crosscodex/v1/${f}" \
		"https://raw.githubusercontent.com/complytime-labs/crosscodex/${commit}/api/proto/crosscodex/v1/${f}"
done
printf '%s\n' "$buf_config" >"${ours}/buf.yaml"
printf '%s\n' "$buf_config" >"${theirs}/buf.yaml"

echo "==> comparing proto/crosscodex/v1/{common,ingestion}.proto with crosscodex ${commit} (api/proto)"
cd "$work_dir"
status=0
"$buf" breaking "$(basename "$ours")" --against "$(basename "$theirs")" || status=1
"$buf" breaking "$(basename "$theirs")" --against "$(basename "$ours")" || status=1
if ((status != 0)); then
	cat >&2 <<EOF
error: the shared proto is not wire-compatible with crosscodex ${commit}.
Paths above under crosscodex-ingestion/ are this repository's proto/; paths under crosscodex-*/
are crosscodex's api/proto at that commit (line numbers match the files).
Each line names a field number, enum value number or RPC that the two copies define differently,
so one side would misread the other's messages. Keep the existing meaning and add a new field,
enum value or RPC under an unused number instead; reserve a number you retire. If crosscodex made
the change, it must be fixed there.
EOF
	exit 1
fi
echo "==> wire-compatible in both directions"
