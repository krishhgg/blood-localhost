#!/usr/bin/env bash
# build-archive-binary.sh OUT: builds the binary for an archive and lists every file that is linked into it.
# Fails if one of them comes neither from Blood nor from the list in THIRD-PARTY.md.
set -euo pipefail

out="$1"
repo_root="$(cd "$(dirname "$0")/../.." && pwd)"
work="$(mktemp -d)"
trap 'rm -rf -- "$work"' EXIT

map_flag=-Map
if [[ "$(uname -s)" == Darwin ]]; then map_flag=-map; fi
# Stands in for Clang and asks the linker for a map. Blood passes the object files in a .rsp file when it links.
cat >"${work}/clang" <<EOF
#!/usr/bin/env bash
for argument in "\$@"; do
  if [[ "\$argument" == @*.rsp ]]; then exec "$(command -v clang)" "\$@" "-Wl,${map_flag},${work}/map"; fi
done
exec "$(command -v clang)" "\$@"
EOF
chmod +x "${work}/clang"

# BLOOD_DIRECT_LD=0: on macOS, Blood would otherwise call the linker without Clang.
# BLOOD_NO_RELR=1: otherwise the Linux binary starts only with glibc 2.36 or newer.
BLOOD_CC="${work}/clang" BLOOD_DIRECT_LD=0 BLOOD_NO_RELR=1 blood build -o "$out"
if [[ ! -s "${work}/map" ]]; then
  echo "error: the linker wrote no map" >&2
  exit 1
fi

if [[ "$map_flag" == -map ]]; then
  files="$(sed -n '/^# Object files:/,/^# Sections:/s/^\[ *[0-9]*\] //p' "${work}/map" | grep -vE '^linker synthesized$|\.tbd$')"
else
  files="$(grep -oE '/[^ :]+\.(o|oS|a\([^)]*\))' "${work}/map" | sort -u)"
fi
# Blood's own files: the compiled modules, its prebuilt standard library, and an object that it writes for x86-64.
own='/k2-objects/|/std-archive/libblood_std-[0-9a-f]+\.a[[(]|/\.blood-link-[^/]*\.rosetta\.o$'
from_blood="$(grep -cE "$own" <<<"$files" || true)"
if [[ "$from_blood" -eq 0 ]]; then
  echo "error: the linker map names no file from Blood" >&2
  exit 1
fi
echo "linked in: ${from_blood} files from Blood"
unknown=0
while IFS= read -r file; do
  if [[ -z "$file" ]]; then continue; fi
  echo "linked in: ${file}"
  if ! grep -Fq "\`${file##*/}\`" "${repo_root}/THIRD-PARTY.md"; then
    echo "error: THIRD-PARTY.md does not name ${file##*/}" >&2
    unknown=1
  fi
done < <(grep -vE "$own" <<<"$files" || true)
exit "$unknown"
