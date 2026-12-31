#!/bin/sh
# Installs the command NAME for the current user. No sudo, one file: <bin dir>/NAME.
# Everything runs from main() on the last line, so a download that breaks off runs nothing.
set -eu

# The command and the first part of the archive names. package.sh and the checks read it from here.
NAME="bdev"
REPO_URL="https://github.com/krishhgg/blood-localhost"
MIN_MACOS=15
MIN_GLIBC=2.34

work_dir=""
staged=""

usage() {
  cat <<EOF
Usage: install.sh [--from DIR] [--version X.Y.Z] [--bin-dir DIR]

Installs ${NAME} into ~/.local/bin, without sudo.

  --from DIR       use the archives and SHA256SUMS in DIR instead of downloading a release
  --version X.Y.Z  install this version instead of the newest one
  --bin-dir DIR    install into DIR instead of ~/.local/bin
EOF
}

# echo would read a backslash in a path in some shells.
say() {
  printf '%s\n' "$*"
}

die() {
  say "error: $*" >&2
  exit 1
}

# quote TEXT: prints TEXT so that a shell reads it as one word.
quote() {
  quoted="$(say "$1" | LC_ALL=C sed "s/'/'\\\\''/g")"
  say "'${quoted}'"
}

unsupported() {
  say "error: ${NAME} does not run on this system: $*" >&2
  echo "Supported: macOS ${MIN_MACOS} or newer on Apple silicon, and Linux on x86-64 or arm64 with glibc ${MIN_GLIBC} or newer." >&2
  echo "Nothing was installed." >&2
  exit 1
}

cleanup() {
  if [ -n "$staged" ]; then rm -f -- "$staged"; fi
  if [ -n "$work_dir" ]; then rm -rf -- "$work_dir"; fi
}

# at_least HAVE WANT: compares major.minor.
at_least() {
  awk -v have="$1" -v want="$2" 'BEGIN {
    split(have, h, "."); split(want, w, ".")
    exit !(h[1] + 0 > w[1] + 0 || (h[1] + 0 == w[1] + 0 && h[2] + 0 >= w[2] + 0))
  }'
}

need_cpu_flags() {
  # shellcheck disable=SC2013 # one word per flag is wanted
  for flag in "$@"; do
    grep -Eiq "^(flags|features)[[:space:]]*:.*[[:space:]]${flag}([[:space:]]|\$)" /proc/cpuinfo \
      || unsupported "this CPU has no '${flag}', it is too old"
  done
}

detect_target() {
  os="$(uname -s)"
  arch="$(uname -m)"
  case "$os" in
    Darwin)
      # A shell under Rosetta calls an Apple silicon Mac x86_64.
      if [ "$arch" != arm64 ] && [ "$(sysctl -n hw.optional.arm64 2>/dev/null || true)" != 1 ]; then
        unsupported "this is an Intel Mac"
      fi
      release="$(sw_vers -productVersion)"
      at_least "$release" "$MIN_MACOS.0" || unsupported "this is macOS ${release}"
      target=macos-arm64
      ;;
    Linux)
      case "$arch" in
        x86_64 | amd64) target=linux-x86_64 ;;
        aarch64 | arm64) target=linux-arm64 ;;
        *) unsupported "this is Linux on ${arch}" ;;
      esac
      libc="$(getconf GNU_LIBC_VERSION 2>/dev/null || true)"
      case "$libc" in
        "glibc "*) ;;
        *) unsupported "it has no glibc (Alpine and other musl systems)" ;;
      esac
      at_least "${libc#glibc }" "$MIN_GLIBC" || unsupported "it has ${libc}"
      # uname names the kernel. The programs on it can still be 32-bit, as on some Raspberry Pi systems.
      if [ "$(getconf LONG_BIT 2>/dev/null || true)" = 32 ]; then
        unsupported "it is a 32-bit system on a 64-bit kernel"
      fi
      if [ "$target" = linux-x86_64 ]; then
        need_cpu_flags avx2 bmi2 fma
      else
        need_cpu_flags atomics asimddp
      fi
      ;;
    *) unsupported "this is ${os} on ${arch}" ;;
  esac
}

# fetch NAME: puts NAME into work_dir, from --from or from the release.
fetch() {
  if [ -n "$from_dir" ]; then
    [ -f "${from_dir}/$1" ] || die "$1 is not in ${from_dir}"
    cp -- "${from_dir}/$1" "${work_dir}/$1"
    return
  fi
  command -v curl >/dev/null 2>&1 || die "curl is needed to download ${NAME}"
  if [ -n "$version" ]; then
    url="${REPO_URL}/releases/download/v${version}/$1"
  else
    url="${REPO_URL}/releases/latest/download/$1"
  fi
  curl --proto '=https' --tlsv1.2 -fsSL --connect-timeout 30 --max-time 600 --retry 3 \
    -o "${work_dir}/$1" "$url" \
    || die "could not download ${url}. If there is no such release, use --from with a folder that holds the archives and SHA256SUMS."
}

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum <"$1" | awk '{ print $1 }'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 <"$1" | awk '{ print $1 }'
  else
    die "neither sha256sum nor shasum is here to check the archive"
  fi
}

# Sets archive and expected_sum from the one line of SHA256SUMS for this system.
choose_archive() {
  chosen="$(awk -v command="$NAME" -v target="$target" -v version="$version" '
    NF == 2 && length($1) == 64 && $1 ~ /^[0-9a-f]+$/ {
      name = $2; sub(/^\*/, "", name)
      if (index(name, command "-") != 1) next
      rest = substr(name, length(command) + 2)
      if (rest !~ /^[0-9]+\.[0-9]+\.[0-9]+-[a-z0-9_-]+\.tar\.gz$/) next
      found = rest; sub(/-.*$/, "", found)
      if (rest == found "-" target ".tar.gz" && (version == "" || found == version)) print $1, name
    }' "${work_dir}/SHA256SUMS")"
  case "$chosen" in
    "") die "SHA256SUMS lists no archive for ${target}${version:+ in version ${version}}" ;;
    *"
"*) die "SHA256SUMS lists more than one archive for ${target}. Choose one with --version." ;;
  esac
  expected_sum="${chosen%% *}"
  archive="${chosen#* }"
}

install_binary() {
  folder="${archive%.tar.gz}"
  actual_sum="$(sha256_of "${work_dir}/${archive}")"
  [ "$actual_sum" = "$expected_sum" ] \
    || die "the SHA-256 sum of ${archive} is wrong. Nothing was installed.
  expected ${expected_sum}
  got      ${actual_sum}"
  tar -xzf "${work_dir}/${archive}" -C "$work_dir" "${folder}/${NAME}" \
    || die "${archive} holds no ${folder}/${NAME}"
  unpacked="${work_dir}/${folder}/${NAME}"
  if [ -L "$unpacked" ] || [ ! -f "$unpacked" ]; then die "${folder}/${NAME} in ${archive} is not a plain file"; fi

  # "cd -" goes somewhere else, also after "--".
  case "$bin_dir" in
    /*) ;;
    *) bin_dir="./${bin_dir}" ;;
  esac
  mkdir -p -- "$bin_dir" || die "cannot create ${bin_dir}"
  bin_dir="$(CDPATH='' cd -- "$bin_dir" && pwd)"
  installed="${bin_dir}/${NAME}"
  replaced=""
  if [ -L "$installed" ] || [ -e "$installed" ]; then
    if [ -L "$installed" ] || [ ! -f "$installed" ]; then
      die "${installed} is not a plain file, so it was left as it is. Remove it or use --bin-dir."
    fi
    replaced="$("$installed" --version 2>/dev/null </dev/null || true)"
    case "$replaced" in
      "${NAME} "*"(blood-localhost/"*) ;;
      *) die "${installed} is another program, so it was left as it is. Remove it or use --bin-dir." ;;
    esac
  fi

  # Checked next to its final place, then moved over it in one step.
  staged="${bin_dir}/.${NAME}.new.$$"
  cp -- "$unpacked" "$staged" || die "cannot write to ${bin_dir}"
  chmod 755 "$staged"
  now="$("$staged" --version 2>&1 </dev/null)" || die "the downloaded ${NAME} does not start here. Nothing was installed.
${now}"
  mv -f -- "$staged" "$installed"
  staged=""
}

report() {
  full="$(quote "$installed")"
  first="$(command -v "$NAME" || true)"
  # What to type for this file. An entry in PATH can end with a slash.
  case "$first" in
    "$installed" | "${bin_dir}//${NAME}") run="$NAME" ;;
    *) run="$full" ;;
  esac
  say "Installed ${now}"
  say "  to   ${installed}"
  say "  from ${archive} (SHA-256 checked)"
  if [ -n "$replaced" ]; then
    say "It replaces ${replaced}. A daemon that already runs still uses the old one."
    say "To change over: ${run} daemon stop && ${run} daemon start"
  fi
  case ":${PATH}:" in
    *":${bin_dir}:"* | *":${bin_dir}/:"*)
      if [ "$run" != "$NAME" ]; then
        say "Note: '${NAME}' runs ${first}, which comes first in your PATH."
      fi
      ;;
    *)
      say "${bin_dir} is not in your PATH. Add this line to your shell profile:"
      say "  export PATH=$(quote "$bin_dir"):\"\$PATH\""
      ;;
  esac
  say "To remove it (if you ran '${NAME} tls trust', run '${NAME} tls untrust' first):"
  say "  ${full} daemon stop"
  say "  rm ${full}"
  say "Its saved previews and logs are in ~/.local/state/blood-localhost. Delete that folder too if you do not want them."
}

main() {
  from_dir=""
  version=""
  bin_dir=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --from | --version | --bin-dir)
        if [ $# -lt 2 ] || [ -z "$2" ]; then die "$1 needs a value"; fi
        case "$1" in
          --from) from_dir="$2" ;;
          --version)
            version="${2#v}"
            # grep looks at each line, so other characters are refused first, also a line break.
            case "$version" in
              *[!0-9.]*) valid=no ;;
              *) valid=yes ;;
            esac
            if [ "$valid" = no ] || ! say "$version" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$'; then
              die "'$2' is not a version like 0.1.0"
            fi
            ;;
          --bin-dir) bin_dir="$2" ;;
        esac
        shift 2
        ;;
      -h | --help)
        usage
        exit 0
        ;;
      *)
        usage >&2
        die "unknown option: $1"
        ;;
    esac
  done
  if [ "$(id -u)" = 0 ] && [ -n "${SUDO_USER:-}" ]; then
    die "do not use sudo. ${NAME} belongs to one user, so run this as that user."
  fi
  if [ -z "$bin_dir" ]; then
    [ -n "${HOME:-}" ] || die "HOME is not set. Use --bin-dir."
    bin_dir="${HOME}/.local/bin"
  fi

  detect_target
  trap cleanup EXIT
  trap 'exit 129' HUP
  trap 'exit 130' INT
  trap 'exit 143' TERM
  # Without a template, macOS ignores TMPDIR.
  work_dir="$(mktemp -d "${TMPDIR:-/tmp}/${NAME}-install.XXXXXX")"
  fetch SHA256SUMS
  choose_archive
  fetch "$archive"
  install_binary
  report
}

main "$@"
