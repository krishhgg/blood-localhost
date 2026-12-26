#!/usr/bin/env bash
set -euo pipefail

repo_root="$(git rev-parse --show-toplevel)"
cd "$repo_root"

if [[ ! -f src/kernel/formal_tests.blood || -L src/kernel/formal_tests.blood ]]; then
  echo "error: mandatory formal suite src/kernel/formal_tests.blood is missing" >&2
  exit 1
fi

if [[ ! -f .cursor/skills/verify-blood-localhost-formal/SKILL.md || -L .cursor/skills/verify-blood-localhost-formal/SKILL.md ]]; then
  echo "error: mandatory formal skill .cursor/skills/verify-blood-localhost-formal/SKILL.md is missing" >&2
  exit 1
fi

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
BLOOD_NO_VERDICT_CACHE=1 blood test --json --tag formal >"$output_file" 2>"$stderr_file"
rc=$?
set -e

python3 - "$rc" "$output_file" "$stderr_file" "package.blood" <<'PY'
import json
import re
import sys

rc = int(sys.argv[1])
stdout_path = sys.argv[2]
stderr_path = sys.argv[3]
manifest_path = sys.argv[4]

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

def is_int(val: object) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)

# Verify package.blood places `verify` strictly in test_deps and not in runtime deps.
with open(manifest_path, "r", encoding="utf-8") as f:
    manifest = f.read()

deps_match = re.search(r'\bdeps\s*:\s*\[(.*?)\]', manifest, flags=re.S)
test_deps_match = re.search(r'\btest_deps\s*:\s*\[(.*?)\]', manifest, flags=re.S)
if deps_match and re.search(r'name\s*:\s*"verify"', deps_match.group(1)):
    fail("package.blood lists verify under runtime deps; it must live only in test_deps")
if not test_deps_match or not re.search(r'name\s*:\s*"verify"', test_deps_match.group(1)):
    fail("package.blood must declare verify inside test_deps")

if rc != 0:
    fail(f"BLOOD_NO_VERDICT_CACHE=1 blood test --json --tag formal exited {rc}")

try:
    data = json.loads(raw_out)
except Exception as exc:
    fail(f"blood test --json --tag formal produced non-JSON output: {exc}")

if not isinstance(data, dict):
    fail(f"expected JSON object, got {type(data).__name__}")

if data.get("ok") is not True or data.get("exit_code") != 0 or data.get("listing") is not False:
    fail("blood test --json --tag formal did not report an uncached passing execution")

required_tests = [
    "bdev.kernel.formal_routing: exact explore and production refine_out",
    "bdev.kernel.formal_wake: exact explore, production refine_out, and Temporal liveness",
    "bdev.kernel.formal_write_safety: exact explore and production refine_out",
    "bdev.kernel.formal_process_identity: exact explore and production refine_out",
    "bdev.kernel.formal_eviction: exact explore, production refine_out, and Temporal liveness",
    "bdev.kernel.formal_composed_lifecycle: exact explore and production refine_out",
    "bdev.kernel.formal_linearizability: concurrent wake, cancel, indeterminate, and coupled cross-service budget LRU",
    "bdev.kernel.formal_reachability: predeclared positive and negative guard sites all reached",
    "bdev.kernel.formal_mutant_01: mutant_drop_incarnation_check",
    "bdev.kernel.formal_mutant_02: mutant_wrong_lru_victim",
    "bdev.kernel.formal_mutant_03: mutant_retry_post_after_commit",
    "bdev.kernel.formal_mutant_04: mutant_publish_before_listener_ownership",
    "bdev.kernel.formal_mutant_05: mutant_cancelled_leader_kills_flight",
    "bdev.kernel.formal_mutant_06: mutant_signal_pid_only",
    "bdev.kernel.formal_mutant_07: mutant_deleted_worktree_fallback_to_main",
    "bdev.kernel.formal_mutant_08: mutant_unknown_ws_classified_as_hmr",
    "bdev.kernel.formal_mutant_09: mutant_double_lease_release",
    "bdev.kernel.formal_mutant_10: mutant_stale_readiness_after_removal_or_replacement",
    "bdev.kernel.formal_mutant_11: mutant_mark_sleeping_before_confirmed_exit",
    "bdev.kernel.formal_mutant_12: mutant_count_pending_reclaim_as_freed",
    "bdev.kernel.formal_mutants_all_12: verify.assert_all_break catches all 12 pinned mutants",
]

for key in ("executed", "passed", "cached", "failed", "skipped", "refused", "omitted"):
    if not is_int(data.get(key)):
        fail(f"missing or non-integer field '{key}' in blood test JSON output")

executed = data["executed"]
passed = data["passed"]
cached = data["cached"]
failed = data["failed"]
skipped = data["skipped"]
refused = data["refused"]
omitted = data["omitted"]

if executed < len(required_tests):
    fail(f"expected at least {len(required_tests)} executed formal tests, got {executed}")
if passed != executed:
    fail(f"expected passed ({passed}) == executed ({executed})")
if cached != 0:
    fail(f"expected 0 cached formal tests under BLOOD_NO_VERDICT_CACHE=1, got {cached}")
if failed != 0 or skipped != 0 or refused != 0 or omitted != 0:
    fail(f"expected 0 failed/skipped/refused/omitted, got failed={failed} skipped={skipped} refused={refused} omitted={omitted}")
if data.get("exclusions") != [] or data.get("refusals") != []:
    fail(f"unexpected exclusions or refusals: exclusions={data.get('exclusions')} refusals={data.get('refusals')}")

choices = data.get("choices")
if not isinstance(choices, list):
    fail("missing choices list in blood test JSON output")

by_name = {}
for item in choices:
    if isinstance(item, dict) and isinstance(item.get("name"), str):
        by_name[item["name"]] = item

missing = [name for name in required_tests if name not in by_name]
if missing:
    fail(f"missing mandatory formal test(s): {', '.join(missing)}")

for name in required_tests:
    entry = by_name[name]
    if entry.get("cached") is not False:
        fail(f"mandatory formal test ran from verdict cache: {name}")
    if entry.get("refusal"):
        fail(f"mandatory formal test reported refusal '{entry.get('refusal')}': {name}")
    obs = entry.get("observation")
    if not isinstance(obs, dict) or obs.get("stop") != "Complete" or not is_int(obs.get("ran")) or obs["ran"] < 1:
        fail(f"mandatory formal test did not complete execution cleanly: {name} (observation={obs})")

print(
    f"ok: mandatory formal verification and inventory gate passed "
    f"(executed={executed}, passed={passed}, required={len(required_tests)}, "
    f"cached={cached}, failed={failed}, skipped={skipped}, refused={refused})"
)
PY
