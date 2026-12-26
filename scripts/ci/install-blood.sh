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

if [[ ! "$BLOOD_RELEASE_REPO" =~ ^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$ ]] \
  || [[ "$BLOOD_RELEASE_REPO" == "."/* || "$BLOOD_RELEASE_REPO" == ".."/* || "$BLOOD_RELEASE_REPO" == */"." || "$BLOOD_RELEASE_REPO" == */".." ]]; then
  die "invalid BLOOD_RELEASE_REPO '${BLOOD_RELEASE_REPO}': expected owner/repo"
fi

if [[ -n "$BLOOD_EXPECTED_SHA256" && ! "$BLOOD_EXPECTED_SHA256" =~ ^[0-9a-f]{64}$ ]]; then
  die "invalid BLOOD_EXPECTED_SHA256 '${BLOOD_EXPECTED_SHA256}': expected 64 lowercase hex characters"
fi

while [[ "$BLOOD_HOME" == */ && "$BLOOD_HOME" != "/" ]]; do
  BLOOD_HOME="${BLOOD_HOME%/}"
done
[[ -n "$BLOOD_HOME" && "$BLOOD_HOME" != "/" ]] || die "invalid BLOOD_HOME '${BLOOD_HOME}'"

for manifest_file in workspace.blood package.blood; do
  if [[ -f "$manifest_file" ]]; then
    pkg_toolchain="$(
      { grep -Eo '^[[:space:]]*toolchain[[:space:]]*:[[:space:]]*"[^"]+"' "$manifest_file" || true; } \
        | sed -En '1s/.*"([^"]+)"$/\1/p'
    )"
    if [[ -n "$pkg_toolchain" ]]; then
      if [[ "$pkg_toolchain" != "$BLOOD_VERSION" ]]; then
        die "${manifest_file} toolchain '${pkg_toolchain}' does not match BLOOD_VERSION '${BLOOD_VERSION}'"
      fi
      break
    fi
  fi
done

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

ensure_real_dir() {
  local dir="$1"
  if [[ -L "$dir" || ( -e "$dir" && ! -d "$dir" ) ]]; then
    rm -rf -- "$dir"
  fi
  mkdir -p -- "$dir"
}

write_toolchain_manifest() {
  local dir="$1"
  python3 - "$dir" <<'PY'
import hashlib
import os
import sys

root = sys.argv[1]
manifest_path = os.path.join(root, ".files.sha256")
entries = []

for current, dirs, files in os.walk(root, followlinks=False):
    dirs.sort()
    files.sort()
    for dname in dirs:
        dpath = os.path.join(current, dname)
        if os.path.islink(dpath):
            sys.exit(f"error: unexpected symlink directory in staged toolchain: {dpath}")
    for fname in files:
        if current == root and fname == ".files.sha256":
            continue
        fpath = os.path.join(current, fname)
        if os.path.islink(fpath) or not os.path.isfile(fpath):
            sys.exit(f"error: unexpected non-regular entry in staged toolchain: {fpath}")
        rel = os.path.relpath(fpath, root).replace(os.sep, "/")
        h = hashlib.sha256()
        with open(fpath, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        entries.append((rel, h.hexdigest()))

entries.sort(key=lambda item: item[0])
with open(manifest_path, "w", encoding="utf-8") as out:
    for rel, digest in entries:
        out.write(f"{digest}  {rel}\n")
PY
}

verify_toolchain_manifest() {
  local dir="$1"
  [[ -f "$dir/.files.sha256" && ! -L "$dir/.files.sha256" ]] || return 1
  python3 - "$dir" <<'PY'
import hashlib
import os
import re
import sys

root = sys.argv[1]
manifest_path = os.path.join(root, ".files.sha256")
line_re = re.compile(r"^([0-9a-f]{64})  (.+)$")

expected = {}
with open(manifest_path, "r", encoding="utf-8") as mf:
    for line in mf:
        line = line.rstrip("\n")
        if not line:
            continue
        m = line_re.match(line)
        if not m:
            sys.exit(1)
        digest, rel = m.group(1), m.group(2)
        if rel in expected or rel.startswith("/") or ".." in rel.split("/"):
            sys.exit(1)
        expected[rel] = digest

if not expected:
    sys.exit(1)

actual = set()
for current, dirs, files in os.walk(root, followlinks=False):
    for dname in dirs:
        if os.path.islink(os.path.join(current, dname)):
            sys.exit(1)
    for fname in files:
        if current == root and fname == ".files.sha256":
            continue
        fpath = os.path.join(current, fname)
        if os.path.islink(fpath) or not os.path.isfile(fpath):
            sys.exit(1)
        rel = os.path.relpath(fpath, root).replace(os.sep, "/")
        if rel not in expected:
            sys.exit(1)
        h = hashlib.sha256()
        with open(fpath, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        if h.hexdigest() != expected[rel]:
            sys.exit(1)
        actual.add(rel)

if actual != set(expected.keys()):
    sys.exit(1)
PY
}

verify_installed_toolchain() {
  local dir="$1"
  local actual_repo actual_sha version_output version_line

  [[ -d "$dir" && ! -L "$dir" ]] || return 1
  [[ -f "$dir/blood" && ! -L "$dir/blood" && -x "$dir/blood" ]] || return 1
  [[ -d "$dir/std-store" && ! -L "$dir/std-store" ]] || return 1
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

  verify_toolchain_manifest "$dir" || return 1

  version_output="$(BLOOD_TOOLCHAIN=local BLOOD_TOOLCHAIN_AUTO=0 "$dir/blood" --version)" || return 1
  IFS= read -r version_line <<< "$version_output"
  [[ "$version_line" == "blood ${BLOOD_VERSION}" || "$version_line" == "blood ${BLOOD_VERSION} "* ]] || return 1
}

ensure_symlinks() {
  local dir="$1"
  ensure_real_dir "${BLOOD_HOME}"
  ensure_real_dir "${BLOOD_HOME}/bin"

  rm -rf -- "${BLOOD_HOME}/default" "${BLOOD_HOME}/bin/blood" "${BLOOD_HOME}/bin/blood-dev"
  ln -s -- "toolchains/v${BLOOD_VERSION}" "${BLOOD_HOME}/default"
  ln -s -- "../default/blood" "${BLOOD_HOME}/bin/blood"
  if [[ -f "$dir/blood-dev" && ! -L "$dir/blood-dev" && -x "$dir/blood-dev" ]]; then
    ln -s -- "../default/blood-dev" "${BLOOD_HOME}/bin/blood-dev"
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
  local archive_path="$1"
  python3 - "$archive_path" <<'PY'
import re
import sys
import tarfile

archive_path = sys.argv[1]
drive_re = re.compile(r"^[A-Za-z]:")

with tarfile.open(archive_path, mode="r:gz") as tf:
    members = tf.getmembers()
    if not members:
        sys.exit(f"error: archive is empty: {archive_path}")
    for m in members:
        name = m.name
        if not name:
            continue
        if "\x00" in name or "\n" in name or "\r" in name:
            sys.exit(f"error: archive contains control characters in entry name: {name!r}")
        if name.startswith("/") or drive_re.match(name):
            sys.exit(f"error: archive contains unsafe absolute or drive-qualified path: {name}")
        parts = name.replace("\\", "/").split("/")
        if ".." in parts:
            sys.exit(f"error: archive contains unsafe parent traversal path: {name}")
        if not (m.isreg() or m.isdir()):
            sys.exit(f"error: archive contains unsafe non-regular entry: {name}")
PY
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

if [[ -d "${BLOOD_HOME}" && ! -L "${BLOOD_HOME}" && -d "${BLOOD_HOME}/toolchains" && ! -L "${BLOOD_HOME}/toolchains" ]] \
  && verify_installed_toolchain "$target_dir"; then
  ensure_symlinks "$target_dir"
  echo "ok: using cached Blood ${BLOOD_VERSION} toolchain at ${target_dir}"
else
  ensure_real_dir "${BLOOD_HOME}"
  ensure_real_dir "${BLOOD_HOME}/toolchains"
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
      BEGIN { count = 0 }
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
        if (length(sum) != 64 || sum !~ /^[0-9a-f]+$/) {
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
  check_archive_safe "${work_dir}/${archive_name}"

  stage_dir="$(mktemp -d "${BLOOD_HOME}/toolchains/.stage-${BLOOD_VERSION}.XXXXXX")"
  tar -xzf "${work_dir}/${archive_name}" -C "$stage_dir"

  [[ -f "${stage_dir}/blood" && ! -L "${stage_dir}/blood" ]] || die "${archive_name} did not contain a regular blood binary"
  chmod +x "${stage_dir}/blood"
  if [[ -f "${stage_dir}/blood-dev" && ! -L "${stage_dir}/blood-dev" ]]; then
    chmod +x "${stage_dir}/blood-dev"
  fi

  printf '%s\n' "$BLOOD_RELEASE_REPO" > "${stage_dir}/.source-repo"
  printf '%s\n' "$expected_sha" > "${stage_dir}/.archive-sha256"
  write_toolchain_manifest "$stage_dir"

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
