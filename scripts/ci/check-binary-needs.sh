#!/usr/bin/env bash
# check-binary-needs.sh BINARY: fails if a built binary needs more than install.sh and the README promise.
set -euo pipefail

binary="$1"
installer="$(cd "$(dirname "$0")/.." && pwd)/install.sh"
promised() {
  sed -n "s/^$1=//p" "$installer"
}

if [[ "$(uname -s)" == Darwin ]]; then
  libraries="$(otool -L "$binary" | awk 'NR > 1 { print $1 }')"
  oldest="$(otool -l "$binary" | awk '$1 == "minos" { print $2 }')"
  want_libraries=/usr/lib/libSystem.B.dylib
  limit="$(promised MIN_MACOS)"
  system="macOS"
else
  libraries="$(readelf -d "$binary" | sed -nE 's/.*\(NEEDED\).*\[(.*)\]/\1/p')"
  versions="$(readelf --version-info --wide "$binary" | grep -oE 'Name: GLIBC_[A-Za-z0-9_.]+' | sed 's/^Name: GLIBC_//' | sort -uV)"
  # Not a number: GLIBC_ABI_DT_RELR, which only glibc 2.36 has. BLOOD_NO_RELR=1 builds without it.
  if special="$(grep -vE '^[0-9.]+$' <<<"$versions")"; then
    echo "error: the binary needs a special glibc feature: ${special}" >&2
    exit 1
  fi
  oldest="$(tail -1 <<<"$versions")"
  want_libraries=libc.so.6
  limit="$(promised MIN_GLIBC)"
  system="glibc"
fi

echo "libraries: ${libraries}"
echo "oldest system: ${system} ${oldest}"
if [[ "$libraries" != "$want_libraries" ]]; then
  echo "error: expected only ${want_libraries}" >&2
  exit 1
fi
if [[ -z "$oldest" || -z "$limit" || "$(printf '%s\n%s\n' "$oldest" "${limit}" | sort -V | tail -1)" != "$limit" && "$oldest" != "${limit}.0" ]]; then
  echo "error: the binary needs ${system} ${oldest}, but install.sh promises ${limit}" >&2
  exit 1
fi
