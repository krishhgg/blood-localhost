#!/usr/bin/env bash
set -euo pipefail

BLOOD_VERSION="${BLOOD_VERSION:-0.0.23}"
BLOOD_RELEASE_REPO="${BLOOD_RELEASE_REPO:-anomalyco/blood}"
BLOOD_HOME="${BLOOD_HOME:-${HOME}/.blood}"
BLOOD_EXPECTED_SHA256="${BLOOD_EXPECTED_SHA256:-}"

die() {
  echo "error: $*" >&2
  exit 1
}

if [[ ! "$BLOOD_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  die "invalid BLOOD_VERSION '${BLOOD_VERSION}': expected X.Y.Z"
fi

if [[ -n "$BLOOD_EXPECTED_SHA256" && ! "$BLOOD_EXPECTED_SHA256" =~ ^[0-9a-f]{64}$ ]]; then
  die "invalid BLOOD_EXPECTED_SHA256 '${BLOOD_EXPECTED_SHA256}': expected 64 lowercase hex characters"
fi

if [[ -f package.blood ]]; then
  pkg_toolchain="$(
    { grep -Eo 'toolchain[[:space:]]*:[[:space:]]*"[^"]+"' package.blood || true; } \
      | head -n 1 \
      | sed -E 's/.*"([^"]+)"$/\1/'
  )"
  if [[ -n "$pkg_toolchain" && "$pkg_toolchain" != "$BLOOD_VERSION" ]]; then
    die "package.blood toolchain '${pkg_toolchain}' does not match BLOOD_VERSION '${BLOOD_VERSION}'"
  fi
fi

detect_host_target() {
  local os arch
  os="$(uname -s)"
  arch="$(uname -m)"
  case "${os}:${arch}" in
    Linux:x86_64|Linux:amd64)
      echo "linux-x86_64"
      ;;
    Linux:aarch64|Linux:arm64)
      echo "linux-arm64"
      ;;
    Darwin:arm64)
      echo "macos-arm64"
      ;;
    *)
      die "unsupported host platform: ${os} ${arch}"
      ;;
  esac
}

verify_installed_toolchain() {
  local dir="$1"
  local actual_repo actual_sha version_line

  [[ -d "$dir" && ! -L "$dir" ]] || return 1
  [[ -f "$dir/blood" && ! -L "$dir/blood" && -x "$dir/blood" ]] || return 1
  [[ -f "$dir/std-store/sysroot.k2" && ! -L "$dir/std-store/sysroot.k2" ]] || return 1
  [[ -f "$dir/.source-repo" && ! -L "$dir/.source-repo" ]] || return 1
  [[ -f "$dir/.archive-sha256" && ! -L "$dir/.archive-sha256" ]] || return 1

  actual_repo="$(cat "$dir/.source-repo")"
  [[ "$actual_repo" == "$BLOOD_RELEASE_REPO" ]] || return 1

  actual_sha="$(cat "$dir/.archive-sha256")"
  [[ "$actual_sha" =~ ^[0-9a-f]{64}$ ]] || return 1
  if [[ -n "$BLOOD_EXPECTED_SHA256" && "$actual_sha" != "$BLOOD_EXPECTED_SHA256" ]]; then
    return 1
  fi

  version_line="$(BLOOD_TOOLCHAIN=local BLOOD_TOOLCHAIN_AUTO=0 "$dir/blood" --version | head -n 1)" || return 1
  [[ "$version_line" == "blood ${BLOOD_VERSION}" || "$version_line" == "blood ${BLOOD_VERSION} "* ]] || return 1
}

ensure_symlinks() {
  local dir="$1"
  mkdir -p "${BLOOD_HOME}/bin"
  ln -sfn "toolchains/v${BLOOD_VERSION}" "${BLOOD_HOME}/default"
  ln -sfn "../default/blood" "${BLOOD_HOME}/bin/blood"
  if [[ -f "$dir/blood-dev" && ! -L "$dir/blood-dev" && -x "$dir/blood-dev" ]]; then
    ln -sfn "../default/blood-dev" "${BLOOD_HOME}/bin/blood-dev"
  else
    rm -f "${BLOOD_HOME}/bin/blood-dev"
  fi
}

verify_archive_checksum() {
  local work_dir="$1"
  local archive_name="$2"
  local expected_sha="$3"

  if command -v sha256sum >/dev/null 2>&1; then
    (cd "$work_dir" && printf '%s  %s\n' "$expected_sha" "$archive_name" | sha256sum -c --strict -)
  elif command -v shasum >/dev/null 2>&1; then
    (cd "$work_dir" && printf '%s  %s\n' "$expected_sha" "$archive_name" | shasum -a 256 -c -)
  else
    die "neither sha256sum nor shasum is available to verify archive checksum"
  fi
}

check_archive_safe() {
  local work_dir="$1"
  local archive_path="$2"
  local list_file="${work_dir}/tar-list.txt"
  local verb_file="${work_dir}/tar-verbose.txt"
  local member line

  tar -tzf "$archive_path" > "$list_file"
  while IFS= read -r member; do
    case "$member" in
      "") continue ;;
      /*) die "archive contains unsafe absolute path: ${member}" ;;
      [A-Za-z]:*) die "archive contains unsafe drive-qualified path: ${member}" ;;
    esac
    case "/${member}/" in
      */../*) die "archive contains unsafe parent traversal path: ${member}" ;;
    esac
  done < "$list_file"

  tar -tvzf "$archive_path" > "$verb_file"
  while IFS= read -r line; do
    case "$line" in
      ""|-*|d*) ;;
      *) die "archive contains unsafe non-regular entry: ${line}" ;;
    esac
  done < "$verb_file"
}

host_target="$(detect_host_target)"
archive_name="blood-${BLOOD_VERSION}-${host_target}.tar.gz"
target_dir="${BLOOD_HOME}/toolchains/v${BLOOD_VERSION}"

work_dir=""
stage_dir=""
cleanup() {
  if [[ -n "$work_dir" && -d "$work_dir" ]]; then
    rm -rf -- "$work_dir"
  fi
  if [[ -n "$stage_dir" && -d "$stage_dir" ]]; then
    rm -rf -- "$stage_dir"
  fi
}
trap cleanup EXIT

if verify_installed_toolchain "$target_dir"; then
  ensure_symlinks "$target_dir"
  echo "ok: using cached Blood ${BLOOD_VERSION} toolchain at ${target_dir}"
else
  rm -rf -- "$target_dir"
  work_dir="$(mktemp -d)"
  release_base="https://github.com/${BLOOD_RELEASE_REPO}/releases/download/v${BLOOD_VERSION}"

  echo "Downloading SHA256SUMS.txt and ${archive_name} from ${BLOOD_RELEASE_REPO} v${BLOOD_VERSION}..."
  curl --proto '=https' --tlsv1.2 -fsSL \
    --connect-timeout 30 --max-time 60 --retry 3 --retry-delay 2 \
    -o "${work_dir}/SHA256SUMS.txt" \
    "${release_base}/SHA256SUMS.txt"

  expected_sha="$(
    awk -v target="$archive_name" '
      {
        sub(/\r$/, "")
        if ($0 == "") next
        if (NF != 2) next
        fname = $2
        sub(/^\*/, "", fname)
        if (fname == target) {
          count++
          sum = $1
        }
      }
      END {
        if (count != 1) {
          print "BAD_COUNT:" count > "/dev/stderr"
          exit 1
        }
        if (sum !~ /^[0-9a-f]{64}$/) {
          print "BAD_SUM:" sum > "/dev/stderr"
          exit 1
        }
        print sum
      }
    ' "${work_dir}/SHA256SUMS.txt"
  )" || die "could not find a unique valid SHA-256 entry for ${archive_name} in SHA256SUMS.txt"

  if [[ -n "$BLOOD_EXPECTED_SHA256" && "$expected_sha" != "$BLOOD_EXPECTED_SHA256" ]]; then
    die "SHA256SUMS.txt digest (${expected_sha}) does not match pinned digest (${BLOOD_EXPECTED_SHA256}) for ${archive_name}"
  fi

  curl --proto '=https' --tlsv1.2 -fsSL \
    --connect-timeout 30 --max-time 600 --retry 3 --retry-delay 2 \
    -o "${work_dir}/${archive_name}" \
    "${release_base}/${archive_name}"

  verify_archive_checksum "$work_dir" "$archive_name" "$expected_sha"
  check_archive_safe "$work_dir" "${work_dir}/${archive_name}"

  mkdir -p "${BLOOD_HOME}/toolchains"
  stage_dir="$(mktemp -d "${BLOOD_HOME}/toolchains/.stage-${BLOOD_VERSION}.XXXXXX")"
  tar -xzf "${work_dir}/${archive_name}" -C "$stage_dir"

  [[ -f "${stage_dir}/blood" && ! -L "${stage_dir}/blood" ]] || die "${archive_name} did not contain a regular blood binary"
  chmod +x "${stage_dir}/blood"
  if [[ -f "${stage_dir}/blood-dev" && ! -L "${stage_dir}/blood-dev" ]]; then
    chmod +x "${stage_dir}/blood-dev"
  fi

  printf '%s\n' "$BLOOD_RELEASE_REPO" > "${stage_dir}/.source-repo"
  printf '%s\n' "$expected_sha" > "${stage_dir}/.archive-sha256"

  verify_installed_toolchain "$stage_dir" || die "staged Blood ${BLOOD_VERSION} toolchain failed verification"

  mv -- "$stage_dir" "$target_dir"
  stage_dir=""
  ensure_symlinks "$target_dir"
  echo "ok: installed and verified Blood ${BLOOD_VERSION} toolchain at ${target_dir}"
fi

BLOOD_TOOLCHAIN_AUTO=0 "${BLOOD_HOME}/bin/blood" --version

if [[ -n "${GITHUB_PATH:-}" ]]; then
  printf '%s\n' "${BLOOD_HOME}/bin" >> "$GITHUB_PATH"
fi
