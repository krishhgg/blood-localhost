#!/usr/bin/env bash
# Packs a built binary: package.sh BINARY TARGET BLOOD_DIR OUT_DIR
# BLOOD_DIR is the toolchain that built it. Its licenses go into the archive, because the binary contains its library code.
set -euo pipefail

if [[ $# -ne 4 ]]; then
  echo "usage: package.sh BINARY TARGET BLOOD_DIR OUT_DIR" >&2
  exit 2
fi
binary="$1" target="$2" blood_dir="$3" out_dir="$4"
# Without a slash, the shell would look for it in PATH.
if [[ "$binary" != */* ]]; then binary="./${binary}"; fi
repo_root="$(cd "$(dirname "$0")/.." && pwd)"
command_name="$(sed -nE 's/^NAME="([a-z]+)"$/\1/p' "${repo_root}/scripts/install.sh")"

case "$target" in
  macos-arm64 | linux-x86_64 | linux-arm64) ;;
  *)
    echo "error: unknown target '${target}'" >&2
    exit 2
    ;;
esac

version="$(sed -nE 's/^[[:space:]]*version:[[:space:]]*"([0-9]+\.[0-9]+\.[0-9]+)".*/\1/p' "${repo_root}/package.blood")"
if [[ "$("$binary" --version)" != "${command_name} ${version} ("* ]]; then
  echo "error: ${binary} does not report '${command_name} ${version}'" >&2
  exit 1
fi

name="${command_name}-${version}-${target}"
stage="$(mktemp -d)"
trap 'rm -rf -- "$stage"' EXIT
mkdir -p "${stage}/${name}/blood-licenses" "$out_dir"
install -m 755 "$binary" "${stage}/${name}/${command_name}"
for file in LICENSE THIRD-PARTY.md; do
  install -m 644 "${repo_root}/${file}" "${stage}/${name}/${file}"
done
for file in LICENSE THIRD-PARTY-NOTICES.md UNICODE-LICENSE.txt; do
  if [[ ! -s "${blood_dir}/${file}" ]]; then
    echo "error: ${blood_dir}/${file} is missing or empty" >&2
    exit 1
  fi
  install -m 644 "${blood_dir}/${file}" "${stage}/${name}/blood-licenses/${file}"
done
# COPYFILE_DISABLE keeps macOS tar from adding ._ files.
COPYFILE_DISABLE=1 tar -czf "${out_dir}/${name}.tar.gz" -C "$stage" "$name"
echo "${out_dir}/${name}.tar.gz"
