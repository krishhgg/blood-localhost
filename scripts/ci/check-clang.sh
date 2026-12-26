#!/usr/bin/env bash
set -euo pipefail

MIN_CLANG_MAJOR="${MIN_CLANG_MAJOR:-16}"

if ! command -v clang >/dev/null 2>&1; then
  echo "error: clang ${MIN_CLANG_MAJOR}+ is required but was not found on PATH" >&2
  exit 1
fi

version_output="$(clang --version)"
printf '%s\n' "$version_output"

first_line="$(printf '%s\n' "$version_output" | head -n 1)"
if [[ "$first_line" =~ version[[:space:]]+([0-9]+)\. ]]; then
  major="${BASH_REMATCH[1]}"
else
  echo "error: could not parse clang major version from: ${first_line}" >&2
  exit 1
fi

if (( major < MIN_CLANG_MAJOR )); then
  echo "error: clang ${MIN_CLANG_MAJOR}+ is required, found clang ${major} (${first_line})" >&2
  exit 1
fi

echo "ok: verified clang major version ${major} (>= ${MIN_CLANG_MAJOR})"
