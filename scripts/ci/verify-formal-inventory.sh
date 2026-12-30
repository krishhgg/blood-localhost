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

# A mutant test that keeps its name but no longer runs its mutant would still pass below.
python3 scripts/ci/check-formal-mutants.py src/kernel/formal_tests.blood

output_file=""
stderr_file=""
pkg_info_file=""
pkg_info_err_file=""
cleanup() {
  for f in "$output_file" "$stderr_file" "$pkg_info_file" "$pkg_info_err_file"; do
    if [[ -n "$f" && -f "$f" ]]; then
      rm -f -- "$f"
    fi
  done
}
trap cleanup EXIT

output_file="$(mktemp)"
stderr_file="$(mktemp)"
pkg_info_file="$(mktemp)"
pkg_info_err_file="$(mktemp)"

set +e
blood pkg info verify --json >"$pkg_info_file" 2>"$pkg_info_err_file"
pkg_rc=$?
BLOOD_NO_VERDICT_CACHE=1 blood test --json --tag formal >"$output_file" 2>"$stderr_file"
rc=$?
set -e

python3 - "$pkg_rc" "$pkg_info_file" "$pkg_info_err_file" "$rc" "$output_file" "$stderr_file" "package.blood" <<'PY'
import json
import re
import sys
from typing import Optional

pkg_rc = int(sys.argv[1])
pkg_stdout_path = sys.argv[2]
pkg_stderr_path = sys.argv[3]
rc = int(sys.argv[4])
stdout_path = sys.argv[5]
stderr_path = sys.argv[6]
manifest_path = sys.argv[7]

with open(pkg_stdout_path, "r", encoding="utf-8", errors="replace") as f:
    pkg_raw_out = f.read().strip()
with open(pkg_stderr_path, "r", encoding="utf-8", errors="replace") as f:
    pkg_raw_err = f.read().strip()
with open(stdout_path, "r", encoding="utf-8", errors="replace") as f:
    raw_out = f.read().strip()
with open(stderr_path, "r", encoding="utf-8", errors="replace") as f:
    raw_err = f.read().strip()

def fail(msg: str) -> None:
    print(f"error: {msg}", file=sys.stderr)
    if pkg_raw_out:
        print(f"pkg_info stdout:\n{pkg_raw_out}", file=sys.stderr)
    if pkg_raw_err:
        print(f"pkg_info stderr:\n{pkg_raw_err}", file=sys.stderr)
    if raw_out:
        print(f"stdout:\n{raw_out}", file=sys.stderr)
    if raw_err:
        print(f"stderr:\n{raw_err}", file=sys.stderr)
    sys.exit(1)

def is_int(val: object) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)

def extract_bracket_field(text: str, field_name: str) -> Optional[str]:
    """Extract the full balanced `[...]` body for `field_name:`, handling nested brackets and strings."""
    match = re.search(rf'(?<![A-Za-z0-9_]){re.escape(field_name)}\s*:\s*\[', text)
    if not match:
        return None
    start = match.end() - 1
    depth = 0
    in_str = False
    esc = False
    i = start
    n = len(text)
    while i < n:
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == '\\':
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '/' and i + 1 < n and text[i + 1] == '/':
                nl = text.find('\n', i)
                i = n if nl == -1 else nl
                continue
            elif ch == '"':
                in_str = True
            elif ch == '[':
                depth += 1
            elif ch == ']':
                depth -= 1
                if depth == 0:
                    return text[start + 1:i]
        i += 1
    fail(f"unterminated bracket array for '{field_name}' in {manifest_path}")
    return None

# 1. Verify via Blood's package metadata (`blood pkg info verify --json`) that `verify`
#    is strictly test_only with empty caps and FFI disabled.
if pkg_rc != 0:
    fail(f"blood pkg info verify --json exited {pkg_rc}")
try:
    pkg_info = json.loads(pkg_raw_out)
except Exception as exc:
    fail(f"blood pkg info verify --json produced non-JSON output: {exc}")
if not isinstance(pkg_info, dict) or pkg_info.get("ok") is not True:
    fail("blood pkg info verify --json did not return ok=true")
if pkg_info.get("name") != "verify":
    fail(f"expected package name 'verify', got {pkg_info.get('name')!r}")
if pkg_info.get("test_only") is not True:
    fail(f"verify must be test_only=true, got {pkg_info.get('test_only')!r}")
if pkg_info.get("caps") != []:
    fail(f"verify must require empty caps [], got {pkg_info.get('caps')!r}")
if pkg_info.get("allow_ffi") is not False:
    fail(f"verify must have allow_ffi=false, got {pkg_info.get('allow_ffi')!r}")

# 2. Verify package.blood places `verify` strictly in test_deps and never in runtime deps
#    using balanced-bracket scanning (safe against nested arrays like `caps: [...]`).
with open(manifest_path, "r", encoding="utf-8") as f:
    manifest = f.read()

deps_body = extract_bracket_field(manifest, "deps")
test_deps_body = extract_bracket_field(manifest, "test_deps")
if deps_body is not None and re.search(r'name\s*:\s*"verify"', deps_body):
    fail("package.blood lists verify under runtime deps; it must live only in test_deps")
if test_deps_body is None or not re.search(r'name\s*:\s*"verify"', test_deps_body):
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
    "bdev.kernel.formal_liveness_negative_control: stranded waiter yields Witness.Lasso counterexample",
    "bdev.kernel.formal_write_safety: exact explore and production refine_out",
    "bdev.kernel.formal_process_identity: exact explore and production refine_out",
    "bdev.kernel.formal_eviction: exact explore, production refine_out, and Temporal liveness",
    "bdev.kernel.formal_worker_incarnation_metrics: exact explore and production refine_out",
    "bdev.kernel.formal_composed_lifecycle: exact explore and production refine_out",
    "bdev.kernel.formal_shared_decisions: exact explore and production refine_out",
    "bdev.kernel.formal_shared_decisions_not_restartable: asleep service needs an explicit start",
    "bdev.kernel.formal_shared_decisions_first_job_report: a job report marks a worker for good",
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
    "bdev.kernel.formal_mutant_13: mutant_duplicate_forward_on_readiness",
    "bdev.kernel.formal_mutant_14: mutant_swapped_crash_outcomes",
    "bdev.kernel.formal_mutant_15: mutant_omitted_release_effect",
    "bdev.kernel.formal_mutant_16: mutant_wrong_blocked_service_identity",
    "bdev.kernel.formal_mutant_17: mutant_signal_orphaned_on_remove",
    "bdev.kernel.formal_mutant_18: mutant_stale_worker_zero_survives_replacement",
    "bdev.kernel.formal_mutant_19: mutant_wrong_kind_completion_accepted",
    "bdev.kernel.formal_mutant_20: mutant_reprobe_invalidates_startup_deadline",
    "bdev.kernel.formal_mutant_21: mutant_prespawn_worker_metric_accepted",
    "bdev.kernel.formal_mutant_22: mutant_reprobe_emits_stale_effect_token",
    "bdev.kernel.formal_mutant_23: mutant_wrong_signal_expected_process",
    "bdev.kernel.formal_mutant_24: mutant_extra_intervening_effect_on_orphan",
    "bdev.kernel.formal_mutant_25: mutant_wrong_eviction_signal_target",
    "bdev.kernel.formal_mutant_26: mutant_extra_replacement_effect",
    "bdev.kernel.formal_mutant_27: mutant_wrong_retry_port",
    "bdev.kernel.formal_mutant_28: mutant_omit_late_port_reserved_release",
    "bdev.kernel.formal_mutant_29: mutant_release_already_held_port_on_stale_reserved",
    "bdev.kernel.formal_mutant_30: mutant_drop_quarantined_port_retention",
    "bdev.kernel.formal_mutant_31: mutant_descendant_bad_root_identity",
    "bdev.kernel.formal_mutant_32: mutant_descendant_wrong_inc_or_port",
    "bdev.kernel.formal_mutant_33: mutant_descendant_pre_root_start_time",
    "bdev.kernel.formal_mutant_34: mutant_signal_foreign_listener_on_collision",
    "bdev.kernel.formal_mutant_35: mutant_collision_retry_drops_waiters",
    "bdev.kernel.formal_mutant_36: mutant_collision_retry_ignores_retry_bound",
    "bdev.kernel.formal_mutant_37: mutant_stale_collided_exit_finalizes_retry",
    "bdev.kernel.formal_mutant_38: mutant_stale_collided_metrics_accepted",
    "bdev.kernel.formal_mutant_39: mutant_stale_collided_listener_kills_retry",
    "bdev.kernel.formal_mutant_40: mutant_suppress_unknown_rss_budget_uncertainty",
    "bdev.kernel.formal_mutant_41: mutant_hmr_socket_cancels_drain",
    "bdev.kernel.formal_mutant_42: mutant_request_during_startup_rejected",
    "bdev.kernel.formal_mutant_43: mutant_request_restarts_stopped_service",
    "bdev.kernel.formal_mutant_44: mutant_hmr_probe_wakes_sleeping_service",
    "bdev.kernel.formal_mutant_45: mutant_stale_job_sample_allows_eviction",
    "bdev.kernel.formal_mutant_46: mutant_lost_job_trust_restored_on_restart",
    "bdev.kernel.formal_mutant_47: mutant_finished_work_not_activity",
    "bdev.kernel.formal_mutant_48: mutant_orphan_keeps_rss",
    "bdev.kernel.formal_not_ready: exact explore and production refine_out",
    "bdev.kernel.formal_memory_budget: exact explore and production refine_out",
    "bdev.kernel.formal_root_exited: exact explore, production refine_out, and Temporal liveness",
    "bdev.kernel.formal_mutant_49: mutant_unreadable_check_orphans",
    "bdev.kernel.formal_mutant_50: mutant_unreadable_start_times_out",
    "bdev.kernel.formal_mutant_51: mutant_streams_aborted_by_count_alone",
    "bdev.kernel.formal_mutant_52: mutant_unreadable_count_not_reset",
    "bdev.kernel.formal_mutant_53: mutant_lost_listener_stops_app",
    "bdev.kernel.formal_mutant_54: mutant_recovery_skips_listener_proof",
    "bdev.kernel.formal_mutant_55: mutant_removal_signals_unreadable_process",
    "bdev.kernel.formal_mutant_56: mutant_unsent_removal_signal_not_retried",
    "bdev.kernel.formal_mutant_57: mutant_unsent_signal_orphans",
    "bdev.kernel.formal_mutant_58: mutant_job_report_does_not_mark_worker",
    "bdev.kernel.formal_mutant_59: mutant_worker_mark_lost_on_exit",
    "bdev.kernel.formal_mutant_60: mutant_leftover_launch_not_reported",
    "bdev.kernel.formal_mutant_61: mutant_budget_report_with_nothing_to_say",
    "bdev.kernel.formal_mutant_62: mutant_budget_evicts_unmeasured_service",
    "bdev.kernel.formal_mutant_63: mutant_orphan_reported_after_exit",
    "bdev.kernel.formal_mutant_64: mutant_given_up_launch_takes_no_place",
    "bdev.kernel.formal_mutant_65: mutant_root_exit_releases_port",
    "bdev.kernel.formal_mutant_66: mutant_root_exit_starts_next_run",
    "bdev.kernel.formal_mutant_67: mutant_root_exit_keeps_route",
    "bdev.kernel.formal_mutant_68: mutant_root_exit_orphans_child",
    "bdev.kernel.formal_mutant_69: mutant_old_root_exit_signals_new_launch",
    "bdev.kernel.formal_mutant_70: mutant_root_exit_signals_twice",
    "bdev.kernel.formal_mutant_71: mutant_removal_waits_for_ended_root",
    "bdev.kernel.formal_mutant_72: mutant_unsent_child_signal_not_retried",
    "bdev.kernel.formal_mutant_73: mutant_reused_root_pid_orphans_child",
    "bdev.kernel.formal_mutant_74: mutant_timed_out_launch_dropped_at_root_exit",
    "bdev.kernel.formal_mutant_75: mutant_root_exited_kept_for_next_run",
    "bdev.kernel.formal_mutant_76: mutant_surviving_child_memory_not_counted",
    "bdev.kernel.formal_mutant_77: mutant_root_exit_signals_app",
    "bdev.kernel.formal_mutant_78: mutant_app_without_root_becomes_ready",
    "bdev.kernel.formal_mutant_79: mutant_stop_without_root_refused",
    "bdev.kernel.formal_mutants_all_79: verify.assert_all_break catches all 79 pinned mutants",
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
