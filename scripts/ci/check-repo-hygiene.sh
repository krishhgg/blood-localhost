#!/usr/bin/env bash
set -euo pipefail

shopt -s nocasematch

checked=0
violations=0

check_path() {
  local path="$1"

  # Allow explicitly documented environment templates (matches .gitignore's !.env.example).
  if [[ "$path" =~ (^|/)\.env\.(example|sample|template)$ ]]; then
    return 0
  fi

  local reason=""
  if [[ "$path" =~ (^|/)\.env($|\.) ]]; then
    reason="environment file (.env)"
  elif [[ "$path" =~ \.secret$ ]]; then
    reason="secret file (*.secret)"
  elif [[ "$path" =~ \.(pem|key|crt|p12)$ ]]; then
    reason="certificate or private key material"
  elif [[ "$path" =~ (^|/)certs(/|$) ]]; then
    reason="local certificate directory (certs/)"
  elif [[ "$path" =~ \.(sqlite|sqlite3|sqlite-shm|sqlite-wal|db|db-shm|db-wal)$ ]]; then
    reason="database artifact"
  elif [[ "$path" =~ (^|/)\.bdev-state(/|$) || "$path" =~ (^|/)\.bdev-runtime(/|$) ]]; then
    reason="runtime state directory"
  elif [[ "$path" =~ (^|/)\.blood(/|$) ]]; then
    reason="Blood compiler cache directory (.blood/)"
  elif [[ "$path" =~ (^|/)evidence(/|$) ]]; then
    reason="verification evidence artifact directory"
  elif [[ "$path" == "bdev" ]]; then
    reason="compiled root binary (bdev)"
  elif [[ "$path" =~ \.(pid|sock|log)$ ]]; then
    reason="runtime artifact (*.pid, *.sock, or *.log)"
  elif [[ "$path" =~ (^|/)\.DS_Store$ ]]; then
    reason="macOS metadata file (.DS_Store)"
  fi

  if [[ -n "$reason" ]]; then
    echo "error: forbidden tracked file (${reason}): ${path}" >&2
    violations=$((violations + 1))
  fi
}

git rev-parse --is-inside-work-tree >/dev/null

files_list="$(mktemp)"
trap 'rm -f -- "$files_list"' EXIT
git ls-files -z > "$files_list"

while IFS= read -r -d '' tracked_path; do
  checked=$((checked + 1))
  check_path "$tracked_path"
done < "$files_list"

if (( violations > 0 )); then
  echo "error: repository hygiene check failed with ${violations} forbidden tracked file(s)" >&2
  exit 1
fi

echo "ok: repository hygiene check passed (${checked} tracked files checked)"
