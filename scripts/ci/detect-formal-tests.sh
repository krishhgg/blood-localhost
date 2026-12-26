#!/usr/bin/env bash
set -euo pipefail

output_file=""
stderr_file=""
cleanup() {
  if [[ -n "$output_file" && -f "$output_file" ]]; then
    rm -f -- "$output_file"
  fi
  if [[ -n "$stderr_file" && -f "$stderr_file" ]]; then
    rm -f -- "$stderr_file"
  fi
}
trap cleanup EXIT

output_file="$(mktemp)"
stderr_file="$(mktemp)"

set +e
blood test --json --list --tag formal >"$output_file" 2>"$stderr_file"
rc=$?
set -e

set +e
result="$(python3 - "$rc" "$output_file" "$stderr_file" <<'PY'
import json
import sys

rc = int(sys.argv[1])
stdout_path = sys.argv[2]
stderr_path = sys.argv[3]

with open(stdout_path, "r", encoding="utf-8", errors="replace") as f:
    raw_out = f.read().strip()
with open(stderr_path, "r", encoding="utf-8", errors="replace") as f:
    raw_err = f.read().strip()

def fail(msg: str) -> None:
    print(f"error: {msg}", file=sys.stderr)
    if raw_out:
        print(f"stdout:\n{raw_out}", file=sys.stderr)
    if raw_err:
        print(f"stderr:\n{raw_err}", file=sys.stderr)
    sys.exit(1)

def is_non_bool_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)

def is_exact_int(value: object, target: int) -> bool:
    return is_non_bool_int(value) and value == target

try:
    data = json.loads(raw_out)
except Exception as exc:
    fail(f"blood test --json --list --tag formal exited {rc} with non-JSON output: {exc}")

if not isinstance(data, dict):
    fail(f"expected JSON object from blood test --json --list --tag formal, got {type(data).__name__}")

if data.get("listing") is not True:
    fail(f"unexpected listing flag in blood test output (rc={rc})")

refusals = data.get("refusals")
choices = data.get("choices")
exclusions = data.get("exclusions")

if rc == 0:
    listed = data.get("listed")
    skipped = data.get("skipped")
    if (
        data.get("ok") is not True
        or not is_exact_int(data.get("exit_code"), 0)
        or not is_exact_int(data.get("failed"), 0)
        or not is_exact_int(data.get("refused"), 0)
        or not is_non_bool_int(listed)
        or not is_non_bool_int(skipped)
        or not isinstance(choices, list)
        or not isinstance(exclusions, list)
    ):
        fail("blood test --list --tag formal returned rc=0 with unexpected payload")
    if (listed + skipped) <= 0 and not choices and not exclusions:
        fail("blood test --list --tag formal returned rc=0 but reported zero matched or excluded tests")
    print(f"true {listed} {skipped}")
    sys.exit(0)

is_empty_formal_tag = (
    rc == 2
    and data.get("ok") is False
    and is_exact_int(data.get("exit_code"), 2)
    and is_exact_int(data.get("listed"), 0)
    and is_exact_int(data.get("picked"), 0)
    and is_exact_int(data.get("executed"), 0)
    and is_exact_int(data.get("failed"), 0)
    and is_exact_int(data.get("skipped"), 0)
    and is_exact_int(data.get("refused"), 1)
    and choices == []
    and exclusions == []
    and refusals == [{"name": "--tag formal", "why": "no matching tests"}]
)

if is_empty_formal_tag:
    print("false 0 0")
    sys.exit(0)

fail(f"blood test --list --tag formal failed (rc={rc}); refusing to mask error as missing formal tests")
PY
)"
py_rc=$?
set -e

if (( py_rc != 0 )); then
  exit "$py_rc"
fi

read -r has_formal listed_count skipped_count <<< "$result"

if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
  echo "has_formal=${has_formal}" >> "$GITHUB_OUTPUT"
fi

if [[ "$has_formal" == "true" ]]; then
  echo "ok: detected formal-tagged tests (listed=${listed_count}, skipped=${skipped_count})"
else
  echo "ok: no formal-tagged tests found yet; formal verification step will be skipped"
fi
