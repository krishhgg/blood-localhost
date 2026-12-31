#!/usr/bin/env bash
set -euo pipefail

shopt -s nocasematch

repo_root="$(git rev-parse --show-toplevel)"

files_list=""
cleanup() {
  if [[ -n "$files_list" && -f "$files_list" ]]; then
    rm -f -- "$files_list"
  fi
}
trap cleanup EXIT

files_list="$(mktemp)"
git -C "$repo_root" ls-files -z > "$files_list"

checked=0
violations=0

check_path() {
  local path="$1"
  local reason=""

  if [[ "$path" =~ (^|/)\.env(\.[^/]+)?/ ]]; then
    reason="environment directory (.env/)"
  elif [[ "$path" =~ (^|/)\.env($|\.) && ! "$path" =~ (^|/)\.env\.(example|sample|template)$ ]]; then
    reason="environment file (.env)"
  elif [[ "$path" =~ (^|/)\.envrc$ ]]; then
    reason="direnv file (.envrc)"
  elif [[ "$path" =~ \.secret$ ]]; then
    reason="secret file (*.secret)"
  elif [[ "$path" =~ \.(pem|key|crt|p12|pfx|p8|jks|keystore)$ ]]; then
    reason="certificate or private key material"
  elif [[ "$path" =~ (^|/)id_(rsa|dsa|ecdsa|ed25519)$ ]]; then
    reason="SSH private key"
  elif [[ "$path" =~ ^certs/ ]]; then
    reason="local certificate directory (certs/)"
  elif [[ "$path" =~ \.(sqlite|sqlite3|db)(-(shm|wal|journal))?$ ]]; then
    reason="database artifact"
  elif [[ "$path" =~ (^|/)\.bdev/ || "$path" =~ (^|/)\.bdev-state/ || "$path" =~ (^|/)\.bdev-runtime/ ]]; then
    reason="runtime state directory"
  elif [[ "$path" =~ (^|/)(state\.json|journal\.jsonl|registry\.lock|daemon\.lock|discovery\.json|proxy-ports\.json|control\.token|tls-state\.json|runtime\.json)$ ]]; then
    reason="runtime state or discovery artifact"
  elif [[ "$path" =~ (^|/)\.blood/ ]]; then
    reason="Blood compiler cache directory (.blood/)"
  elif [[ "$path" =~ ^evidence/ ]]; then
    reason="verification evidence artifact directory"
  elif [[ "$path" == "bdev" ]]; then
    reason="compiled root binary (bdev)"
  elif [[ "$path" =~ \.(pid|sock|log)$ ]]; then
    reason="runtime artifact (*.pid, *.sock, or *.log)"
  elif [[ "$path" =~ (^|/)__pycache__/ || "$path" =~ \.pyc$ ]]; then
    reason="Python bytecode (__pycache__/ or *.pyc)"
  elif [[ "$path" =~ (^|/)\.DS_Store$ ]]; then
    reason="macOS metadata file (.DS_Store)"
  fi

  if [[ -n "$reason" ]]; then
    echo "error: forbidden tracked file (${reason}): ${path}" >&2
    violations=$((violations + 1))
  fi
}

while IFS= read -r -d '' tracked_path; do
  checked=$((checked + 1))
  check_path "$tracked_path"
done < "$files_list"

# Interactive zsh, the shell of macOS, does not know comments. "rm -r folder  # its logs" also deletes ./logs there.
check_commands() {
  awk '
    /^[ \t>]*(```|~~~)/ {
      if (fenced) { fenced = 0; next }
      fenced = 1
      language = $0
      sub(/^[ \t>]*(```+|~~~+)[ \t]*/, "", language)
      shell = language ~ /^(sh|bash|zsh|shell|console)?([^a-z]|$)/
      next
    }
    fenced && shell && /(^|[ \t])#/ {
      printf "error: %s:%d: put the comment into the text, not into the command block: %s\n", file, FNR, $0
      found = 1
    }
    END { exit found }
  ' file="$1" "${repo_root}/$1" >&2
}

while IFS= read -r -d '' tracked_path; do
  if [[ "$tracked_path" == *.md && -f "${repo_root}/${tracked_path}" ]] && ! check_commands "$tracked_path"; then
    violations=$((violations + 1))
  fi
done < "$files_list"

if (( violations > 0 )); then
  echo "error: repository hygiene check failed for ${violations} tracked file(s)" >&2
  exit 1
fi

echo "ok: repository hygiene check passed (${checked} tracked files checked)"
