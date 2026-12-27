#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_ID="$(date -u +%Y%m%dT%H%M%SZ)-$$"
TMP_BASE="${TMPDIR:-/tmp}"
while [[ "${TMP_BASE}" == */ && "${TMP_BASE}" != "/" ]]; do
  TMP_BASE="${TMP_BASE%/}"
done
SCRATCH_DIR="$(mktemp -d "${TMP_BASE}/bdev-e2e-${RUN_ID}.XXXXXX")"
EVIDENCE_DIR="${BDEV_E2E_EVIDENCE_DIR:-${REPO_ROOT}/evidence/e2e-${RUN_ID}}"
SCENARIOS_LOG="${SCRATCH_DIR}/scenarios.jsonl"

# Ensure evidence directory is never inside the scratch directory that cleanup removes.
case "${EVIDENCE_DIR}/" in
  "${SCRATCH_DIR}/"*)
    echo "error: BDEV_E2E_EVIDENCE_DIR must not live inside SCRATCH_DIR" >&2
    rm -rf -- "${SCRATCH_DIR}"
    exit 1
    ;;
esac

mkdir -p "${SCRATCH_DIR}/state" "${SCRATCH_DIR}/repos" "${EVIDENCE_DIR}"
: > "${SCENARIOS_LOG}"

cleanup_scratch() {
  if [[ -d "${SCRATCH_DIR}/repos" ]]; then
    chmod -R u+rwx "${SCRATCH_DIR}/repos" 2>/dev/null || true
  fi
  if [[ -d "${SCRATCH_DIR}" ]]; then
    rm -rf -- "${SCRATCH_DIR}"
  fi
}
trap cleanup_scratch EXIT

if ! command -v blood >/dev/null 2>&1 && [[ -x "${HOME}/.blood/bin/blood" ]]; then
  export PATH="${HOME}/.blood/bin:${PATH}"
fi

command -v blood >/dev/null 2>&1 || { echo "error: blood not found on PATH" >&2; exit 1; }
command -v git >/dev/null 2>&1 || { echo "error: git not found on PATH" >&2; exit 1; }
command -v python3 >/dev/null 2>&1 || { echo "error: python3 not found on PATH" >&2; exit 1; }

export BLOOD_LOCALHOST_HOME="${SCRATCH_DIR}/state"
BDEV_BIN="${SCRATCH_DIR}/bdev"

run_validate_contract() {
  if [[ "${BDEV_E2E_REQUIRE_JSONSCHEMA:-0}" == "1" ]]; then
    python3 "${REPO_ROOT}/scripts/validate-contract.py" --require-jsonschema "$@"
  else
    python3 "${REPO_ROOT}/scripts/validate-contract.py" "$@"
  fi
}

record_scenario() {
  local name="$1"
  local command_desc="$2"
  local exit_code="$3"
  local status="$4"
  shift 4
  python3 - "${SCENARIOS_LOG}" "${name}" "${command_desc}" "${exit_code}" "${status}" "$@" <<'PY'
import json, sys
log_path, name, command_desc, exit_code, status = sys.argv[1:6]
artifacts = sys.argv[6:]
entry = {
    "name": name,
    "command": command_desc,
    "exit_code": int(exit_code),
    "status": status,
    "artifacts": artifacts,
}
with open(log_path, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(entry) + "\n")
PY
}

# Run a bdev CLI command expected to exit 0 with empty stderr, capturing separate stdout and stderr files.
run_bdev_ok() {
  local stem="$1"
  shift
  local out_file="${EVIDENCE_DIR}/${stem}.stdout.txt"
  local err_file="${EVIDENCE_DIR}/${stem}.stderr.txt"
  "${BDEV_BIN}" "$@" >"${out_file}" 2>"${err_file}"
  if [[ -s "${err_file}" ]]; then
    echo "error: unexpected stderr for '${stem}' ($*):" >&2
    cat "${err_file}" >&2
    exit 1
  fi
}

# Run a bdev CLI command expected to exit nonzero with empty stdout and non-empty stderr.
LAST_FAIL_RC=0
run_bdev_fail() {
  local stem="$1"
  shift
  local out_file="${EVIDENCE_DIR}/${stem}.stdout.txt"
  local err_file="${EVIDENCE_DIR}/${stem}.stderr.txt"
  set +e
  "${BDEV_BIN}" "$@" >"${out_file}" 2>"${err_file}"
  local rc=$?
  set -e
  if [[ "${rc}" -eq 0 ]]; then
    echo "error: expected nonzero exit for '${stem}' ($*)" >&2
    exit 1
  fi
  if [[ -s "${out_file}" ]]; then
    echo "error: expected empty stdout for failing CLI case '${stem}' ($*)" >&2
    exit 1
  fi
  if [[ ! -s "${err_file}" ]]; then
    echo "error: expected diagnostic on stderr for failing CLI case '${stem}' ($*)" >&2
    exit 1
  fi
  LAST_FAIL_RC="${rc}"
}

check_mode_0600() {
  local target="$1"
  python3 - "${target}" <<'PY'
import os, stat, sys
p = sys.argv[1]
mode = stat.S_IMODE(os.stat(p).st_mode)
if mode != 0o600:
    print(f"error: expected 0600 on {p}, got {oct(mode)}", file=sys.stderr)
    sys.exit(1)
PY
}

verify_and_save_anchor() {
  local repo_dir="$1"
  local json_file="$2"
  local evidence_file="$3"
  local git_dir
  git_dir="$(git -C "${repo_dir}" rev-parse --path-format=absolute --git-dir)"
  local anchor_file="${git_dir}/blood-localhost-worktree-id"
  if [[ ! -f "${anchor_file}" ]]; then
    echo "error: missing worktree anchor file: ${anchor_file}" >&2
    exit 1
  fi
  check_mode_0600 "${anchor_file}"
  cp "${anchor_file}" "${evidence_file}"
  python3 - "${anchor_file}" "${json_file}" <<'PY'
import json, pathlib, sys
anchor_text = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")
snap = json.load(open(sys.argv[2], encoding="utf-8"))
lines = [line.strip() for line in anchor_text.splitlines() if line.strip()]
assert len(lines) == 2 and lines[0] == "blood-localhost-worktree-id/v1", f"unexpected anchor format: {lines!r}"
assert lines[1] == snap["worktree_id"], f"anchor worktree_id {lines[1]!r} != registered {snap['worktree_id']!r}"
PY
}

if [[ -f "${REPO_ROOT}/package.lock" ]]; then
  echo "==> [launch] Fetching locked Blood dependencies"
  (cd "${REPO_ROOT}" && blood pkg fetch)
fi

echo "==> [launch] Building bdev into ${BDEV_BIN}"
(cd "${REPO_ROOT}" && blood build -o "${BDEV_BIN}")
record_scenario "launch-build" "blood build -o bdev" 0 "passed"

echo "==> [doctor] Verifying compiled binary and contract parity"
[[ -x "${BDEV_BIN}" ]] || { echo "error: compiled bdev binary is not executable" >&2; exit 1; }

run_bdev_ok "01-version" --version
version_text="$(cat "${EVIDENCE_DIR}/01-version.stdout.txt")"
if [[ "${version_text}" != "bdev 0.1.0 (blood-localhost/v1)" ]]; then
  echo "error: unexpected --version output: '${version_text}'" >&2
  exit 1
fi
record_scenario "doctor-version" "bdev --version" 0 "passed" "01-version.stdout.txt" "01-version.stderr.txt"

run_validate_contract --bdev "${BDEV_BIN}" \
  >"${EVIDENCE_DIR}/02-contract-validate.stdout.txt" 2>"${EVIDENCE_DIR}/02-contract-validate.stderr.txt"
if [[ -s "${EVIDENCE_DIR}/02-contract-validate.stderr.txt" ]]; then
  echo "error: unexpected stderr from validate-contract.py:" >&2
  cat "${EVIDENCE_DIR}/02-contract-validate.stderr.txt" >&2
  exit 1
fi
cat "${EVIDENCE_DIR}/02-contract-validate.stdout.txt"
record_scenario "doctor-contract-parity" "python3 scripts/validate-contract.py --bdev bdev" 0 "passed" \
  "02-contract-validate.stdout.txt" "02-contract-validate.stderr.txt"

init_repo() {
  local dir="$1"
  local branch="$2"
  mkdir -p "${dir}"
  git init -q -b "${branch}" "${dir}"
  git -C "${dir}" config user.email "e2e@blood-localhost.invalid"
  git -C "${dir}" config user.name "Blood E2E"
  printf 'seed\n' > "${dir}/README.txt"
  git -C "${dir}" add README.txt
  git -C "${dir}" commit -q -m "initial commit"
}

echo "==> [drive 1/7] Two independent clones at identical commit, anchor proof, and ambiguous branch resolve"
ORIGIN_REPO="${SCRATCH_DIR}/repos/origin"
CLONE_A="${SCRATCH_DIR}/repos/clone-a"
CLONE_B="${SCRATCH_DIR}/repos/clone-b"
init_repo "${ORIGIN_REPO}" "main"
git clone -q "${ORIGIN_REPO}" "${CLONE_A}"
git clone -q "${ORIGIN_REPO}" "${CLONE_B}"

run_bdev_ok "03-register-clone-a" register --path "${CLONE_A}" --json
run_bdev_ok "04-register-clone-b" register --path "${CLONE_B}" --json

run_validate_contract \
  --payload-only \
  --payload "${EVIDENCE_DIR}/03-register-clone-a.stdout.txt" \
  --payload "${EVIDENCE_DIR}/04-register-clone-b.stdout.txt"

check_mode_0600 "${BLOOD_LOCALHOST_HOME}/state.json"
check_mode_0600 "${BLOOD_LOCALHOST_HOME}/journal.jsonl"
verify_and_save_anchor "${CLONE_A}" "${EVIDENCE_DIR}/03-register-clone-a.stdout.txt" "${EVIDENCE_DIR}/03-clone-a-anchor.txt"
verify_and_save_anchor "${CLONE_B}" "${EVIDENCE_DIR}/04-register-clone-b.stdout.txt" "${EVIDENCE_DIR}/04-clone-b-anchor.txt"

python3 - "${EVIDENCE_DIR}/03-register-clone-a.stdout.txt" "${EVIDENCE_DIR}/04-register-clone-b.stdout.txt" "${BLOOD_LOCALHOST_HOME}/state.json" <<'PY'
import json, sys
a = json.load(open(sys.argv[1], encoding="utf-8"))
b = json.load(open(sys.argv[2], encoding="utf-8"))
raw_a = open(sys.argv[1], encoding="utf-8").read()
raw_state = open(sys.argv[3], encoding="utf-8").read()
assert a["project_id"] != b["project_id"], "two clones must get distinct project_id"
assert a["project_id"].startswith("prj_"), f"unexpected project_id prefix: {a['project_id']}"
assert a["worktree_id"].startswith("wt_"), f"unexpected worktree_id prefix: {a['worktree_id']}"
assert a["preview_id"].startswith("prv_"), f"unexpected preview_id prefix: {a['preview_id']}"
assert a["worktree_id"] != b["worktree_id"], "two clones must get distinct worktree_id"
assert a["preview_id"] != b["preview_id"], "two clones must get distinct preview_id"
assert a["host"] != b["host"], "two clones must get distinct hosts"
assert a["process_run_id"] is None and b["process_run_id"] is None
assert a["revision"]["head_sha"] == b["revision"]["head_sha"]
assert "launch_nonce" not in raw_a, "launch_nonce leaked into public JSON"
assert "launch_nonce" in raw_state, "internal launch_nonce missing from state.json"
PY
record_scenario "drive-1-two-clones" "bdev register --path clone-a --json && bdev register --path clone-b --json" 0 "passed" \
  "03-register-clone-a.stdout.txt" "03-register-clone-a.stderr.txt" "03-clone-a-anchor.txt" \
  "04-register-clone-b.stdout.txt" "04-register-clone-b.stderr.txt" "04-clone-b-anchor.txt"

run_bdev_fail "05-ambiguous-branch" resolve main --json
run_validate_contract --payload-only --payload "${EVIDENCE_DIR}/05-ambiguous-branch.stderr.txt"
python3 - "${EVIDENCE_DIR}/05-ambiguous-branch.stderr.txt" <<'PY'
import json, sys
doc = json.load(open(sys.argv[1], encoding="utf-8"))
assert doc["error"]["code"] == "AMBIGUOUS_TARGET", doc
assert len(doc["error"]["candidates"]) == 2, doc
PY
record_scenario "drive-1-ambiguous-branch" "bdev resolve main --json" "${LAST_FAIL_RC}" "passed" \
  "05-ambiguous-branch.stdout.txt" "05-ambiguous-branch.stderr.txt"

echo "==> [drive 2/7] Linked worktree, named service, anchor proof, and git worktree move relocation"
WT_A="${SCRATCH_DIR}/repos/wt-a"
WT_B="${SCRATCH_DIR}/repos/wt-b"
git -C "${CLONE_A}" worktree add -q -b feat/linked "${WT_A}"
run_bdev_ok "06-register-linked" register --path "${WT_A}" --service api --json
run_validate_contract --payload-only --payload "${EVIDENCE_DIR}/06-register-linked.stdout.txt"
verify_and_save_anchor "${WT_A}" "${EVIDENCE_DIR}/06-register-linked.stdout.txt" "${EVIDENCE_DIR}/06-linked-anchor.txt"

LINKED_PREVIEW_ID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["preview_id"])' "${EVIDENCE_DIR}/06-register-linked.stdout.txt")"
git -C "${CLONE_A}" worktree move "${WT_A}" "${WT_B}"
run_bdev_ok "07-resolved-moved" resolve "${LINKED_PREVIEW_ID}" --json
run_validate_contract --payload-only --payload "${EVIDENCE_DIR}/07-resolved-moved.stdout.txt"
python3 - "${EVIDENCE_DIR}/03-register-clone-a.stdout.txt" "${EVIDENCE_DIR}/06-register-linked.stdout.txt" "${EVIDENCE_DIR}/07-resolved-moved.stdout.txt" "${WT_B}" <<'PY'
import json, pathlib, sys
main_s = json.load(open(sys.argv[1], encoding="utf-8"))
before = json.load(open(sys.argv[2], encoding="utf-8"))
after = json.load(open(sys.argv[3], encoding="utf-8"))
canon_b = str(pathlib.Path(sys.argv[4]).resolve())
assert before["project_id"] == main_s["project_id"], "linked worktree must share project_id"
assert before["worktree_id"] != main_s["worktree_id"]
assert before["host"].startswith("api-")
assert after["project_id"] == before["project_id"]
assert after["worktree_id"] == before["worktree_id"]
assert after["preview_id"] == before["preview_id"]
assert after["host"] == before["host"]
assert after["worktree_path"] == canon_b, f"{after['worktree_path']} != {canon_b}"
PY
record_scenario "drive-2-linked-and-move" "bdev register --path wt-a --service api --json && git worktree move && bdev resolve <preview_id> --json" 0 "passed" \
  "06-register-linked.stdout.txt" "06-register-linked.stderr.txt" "06-linked-anchor.txt" \
  "07-resolved-moved.stdout.txt" "07-resolved-moved.stderr.txt"

echo "==> [drive 3/7] Branch switch, rename, dirty state, detached HEAD, and unborn branch"
CLONE_A_PREVIEW_ID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["preview_id"])' "${EVIDENCE_DIR}/03-register-clone-a.stdout.txt")"
git -C "${CLONE_A}" checkout -q -b feat/live-switch
git -C "${CLONE_A}" branch -m feat/live-renamed
printf 'dirty\n' > "${CLONE_A}/dirty.txt"
run_bdev_ok "08-branch-switched" resolve "${CLONE_A_PREVIEW_ID}" --json
run_validate_contract --payload-only --payload "${EVIDENCE_DIR}/08-branch-switched.stdout.txt"
python3 - "${EVIDENCE_DIR}/03-register-clone-a.stdout.txt" "${EVIDENCE_DIR}/08-branch-switched.stdout.txt" <<'PY'
import json, sys
orig = json.load(open(sys.argv[1], encoding="utf-8"))
cur = json.load(open(sys.argv[2], encoding="utf-8"))
assert cur["preview_id"] == orig["preview_id"]
assert cur["worktree_id"] == orig["worktree_id"]
assert cur["revision"]["branch"] == "feat/live-renamed"
assert cur["revision"]["dirty"] is True
PY

git -C "${CLONE_A}" checkout -q --detach HEAD
run_bdev_ok "09-detached" resolve "${CLONE_A_PREVIEW_ID}" --json
run_validate_contract --payload-only --payload "${EVIDENCE_DIR}/09-detached.stdout.txt"
python3 - "${EVIDENCE_DIR}/09-detached.stdout.txt" <<'PY'
import json, sys
cur = json.load(open(sys.argv[1], encoding="utf-8"))
assert cur["revision"]["detached"] is True
assert cur["revision"]["branch"] is None
PY

UNBORN_REPO="${SCRATCH_DIR}/repos/unborn"
mkdir -p "${UNBORN_REPO}"
git init -q -b trunk "${UNBORN_REPO}"
run_bdev_ok "10-unborn" register --path "${UNBORN_REPO}" --json
run_validate_contract --payload-only --payload "${EVIDENCE_DIR}/10-unborn.stdout.txt"
python3 - "${EVIDENCE_DIR}/10-unborn.stdout.txt" <<'PY'
import json, sys
cur = json.load(open(sys.argv[1], encoding="utf-8"))
assert cur["revision"]["unborn"] is True
assert cur["revision"]["head_sha"] is None
assert cur["revision"]["branch"] == "trunk"
PY
record_scenario "drive-3-git-revisions" "bdev resolve <preview_id> --json (switch/rename/dirty/detached) && bdev register --path unborn --json" 0 "passed" \
  "08-branch-switched.stdout.txt" "08-branch-switched.stderr.txt" \
  "09-detached.stdout.txt" "09-detached.stderr.txt" \
  "10-unborn.stdout.txt" "10-unborn.stderr.txt"

echo "==> [drive 4/7] Copy protection (cp -R) and read-only repo register + resolve while read-only"
COPY_REPO="${SCRATCH_DIR}/repos/clone-b-copy"
cp -R "${CLONE_B}" "${COPY_REPO}"
run_bdev_ok "11-cp-copy" register --path "${COPY_REPO}" --json
run_validate_contract --payload-only --payload "${EVIDENCE_DIR}/11-cp-copy.stdout.txt"
verify_and_save_anchor "${COPY_REPO}" "${EVIDENCE_DIR}/11-cp-copy.stdout.txt" "${EVIDENCE_DIR}/11-cp-copy-anchor.txt"
python3 - "${EVIDENCE_DIR}/04-register-clone-b.stdout.txt" "${EVIDENCE_DIR}/11-cp-copy.stdout.txt" <<'PY'
import json, sys
orig = json.load(open(sys.argv[1], encoding="utf-8"))
copy = json.load(open(sys.argv[2], encoding="utf-8"))
assert copy["project_id"] != orig["project_id"]
assert copy["worktree_id"] != orig["worktree_id"]
assert copy["preview_id"] != orig["preview_id"]
PY

RO_REPO="${SCRATCH_DIR}/repos/ro-repo"
init_repo "${RO_REPO}" "ro-main"
chmod -R a-w "${RO_REPO}"
chmod 0555 "${RO_REPO}/.git"
run_bdev_ok "12a-readonly-register" register --path "${RO_REPO}" --json
run_validate_contract --payload-only --payload "${EVIDENCE_DIR}/12a-readonly-register.stdout.txt"
if [[ -e "${RO_REPO}/.git/blood-localhost-worktree-id" ]]; then
  echo "error: anchor file should not be written inside read-only .git directory" >&2
  exit 1
fi
RO_PREVIEW_ID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["preview_id"])' "${EVIDENCE_DIR}/12a-readonly-register.stdout.txt")"

# Resolve the read-only checkout while .git is STILL chmod 0555 read-only.
run_bdev_ok "12b-readonly-resolve" resolve "${RO_PREVIEW_ID}" --json
run_validate_contract --payload-only --payload "${EVIDENCE_DIR}/12b-readonly-resolve.stdout.txt"
python3 - "${EVIDENCE_DIR}/12a-readonly-register.stdout.txt" "${EVIDENCE_DIR}/12b-readonly-resolve.stdout.txt" "${RO_REPO}/.git" <<'PY'
import json, os, stat, sys
reg = json.load(open(sys.argv[1], encoding="utf-8"))
res = json.load(open(sys.argv[2], encoding="utf-8"))
mode = stat.S_IMODE(os.stat(sys.argv[3]).st_mode)
assert mode == 0o555, f"expected .git mode 0555 during resolve, got {oct(mode)}"
assert res["preview_id"] == reg["preview_id"]
assert res["worktree_id"] == reg["worktree_id"]
assert res["revision"]["branch"] == "ro-main"
PY
chmod -R u+w "${RO_REPO}"
record_scenario "drive-4-copy-and-readonly" "bdev register --path clone-b-copy --json && bdev register --path ro-repo --json && bdev resolve <ro_preview_id> --json (while 0555)" 0 "passed" \
  "11-cp-copy.stdout.txt" "11-cp-copy.stderr.txt" "11-cp-copy-anchor.txt" \
  "12a-readonly-register.stdout.txt" "12a-readonly-register.stderr.txt" \
  "12b-readonly-resolve.stdout.txt" "12b-readonly-resolve.stderr.txt"

echo "==> [drive 5/7] Deleted nested worktree inside parent repo and permanent non-resurrection"
PARENT_REPO="${SCRATCH_DIR}/repos/parent"
NESTED_REPO="${PARENT_REPO}/nested"
init_repo "${PARENT_REPO}" "parent-main"
init_repo "${NESTED_REPO}" "nested-main"
run_bdev_ok "13-nested-before" register --path "${NESTED_REPO}" --json
NESTED_PREVIEW_ID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["preview_id"])' "${EVIDENCE_DIR}/13-nested-before.stdout.txt")"

rm -rf -- "${NESTED_REPO}"
mkdir -p "${NESTED_REPO}"

run_bdev_fail "14-nested-removed" resolve "${NESTED_PREVIEW_ID}" --json
run_validate_contract --payload-only --payload "${EVIDENCE_DIR}/14-nested-removed.stderr.txt"
python3 - "${EVIDENCE_DIR}/14-nested-removed.stderr.txt" <<'PY'
import json, sys
doc = json.load(open(sys.argv[1], encoding="utf-8"))
assert doc["error"]["code"] == "WORKTREE_REMOVED", doc
assert doc["error"]["http_status"] == 410, doc
PY
record_scenario "drive-5-nested-tombstone" "bdev resolve <nested_preview_id> --json" "${LAST_FAIL_RC}" "passed" \
  "13-nested-before.stdout.txt" "13-nested-before.stderr.txt" \
  "14-nested-removed.stdout.txt" "14-nested-removed.stderr.txt"

rm -rf -- "${NESTED_REPO}"
init_repo "${NESTED_REPO}" "nested-reborn"
run_bdev_ok "15a-nested-recreated" register --path "${NESTED_REPO}" --json
run_validate_contract --payload-only --payload "${EVIDENCE_DIR}/15a-nested-recreated.stdout.txt"
python3 - "${EVIDENCE_DIR}/13-nested-before.stdout.txt" "${EVIDENCE_DIR}/15a-nested-recreated.stdout.txt" <<'PY'
import json, sys
old = json.load(open(sys.argv[1], encoding="utf-8"))
new = json.load(open(sys.argv[2], encoding="utf-8"))
assert new["preview_id"] != old["preview_id"], "tombstoned route was resurrected!"
assert new["worktree_id"] != old["worktree_id"], "tombstoned worktree_id was reused!"
PY

# Re-resolve the original tombstoned preview_id AFTER recreating and registering the new checkout at the same path!
run_bdev_fail "15b-nested-old-still-removed" resolve "${NESTED_PREVIEW_ID}" --json
run_validate_contract --payload-only --payload "${EVIDENCE_DIR}/15b-nested-old-still-removed.stderr.txt"
python3 - "${EVIDENCE_DIR}/15b-nested-old-still-removed.stderr.txt" <<'PY'
import json, sys
doc = json.load(open(sys.argv[1], encoding="utf-8"))
assert doc["error"]["code"] == "WORKTREE_REMOVED", doc
assert doc["error"]["http_status"] == 410, doc
PY

NEW_NESTED_PREVIEW_ID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["preview_id"])' "${EVIDENCE_DIR}/15a-nested-recreated.stdout.txt")"
run_bdev_ok "15c-nested-new-resolve" resolve "${NEW_NESTED_PREVIEW_ID}" --json
run_validate_contract --payload-only --payload "${EVIDENCE_DIR}/15c-nested-new-resolve.stdout.txt"
record_scenario "drive-5-nested-non-resurrection" "bdev register --path parent/nested --json && bdev resolve <old_preview_id> --json (410) && bdev resolve <new_preview_id> --json" 0 "passed" \
  "15a-nested-recreated.stdout.txt" "15a-nested-recreated.stderr.txt" \
  "15b-nested-old-still-removed.stdout.txt" "15b-nested-old-still-removed.stderr.txt" \
  "15c-nested-new-resolve.stdout.txt" "15c-nested-new-resolve.stderr.txt"

echo "==> [drive 6/7] Concurrent multi-process registration and list verification"
CONC_REPO="${SCRATCH_DIR}/repos/concurrent"
init_repo "${CONC_REPO}" "conc-main"
pids=()
for n in 1 2 3 4; do
  "${BDEV_BIN}" register --path "${CONC_REPO}" --json >"${EVIDENCE_DIR}/16-concurrent-${n}.stdout.txt" 2>"${EVIDENCE_DIR}/16-concurrent-${n}.stderr.txt" &
  pids+=("$!")
done
for pid in "${pids[@]}"; do
  wait "${pid}"
done
for n in 1 2 3 4; do
  [[ ! -s "${EVIDENCE_DIR}/16-concurrent-${n}.stderr.txt" ]] || { echo "error: unexpected stderr on concurrent register #${n}" >&2; exit 1; }
done
python3 - "${EVIDENCE_DIR}/16-concurrent-1.stdout.txt" "${EVIDENCE_DIR}/16-concurrent-2.stdout.txt" "${EVIDENCE_DIR}/16-concurrent-3.stdout.txt" "${EVIDENCE_DIR}/16-concurrent-4.stdout.txt" <<'PY'
import json, sys
docs = [json.load(open(p, encoding="utf-8")) for p in sys.argv[1:]]
wt_ids = {d["worktree_id"] for d in docs}
pv_ids = {d["preview_id"] for d in docs}
assert len(wt_ids) == 1, f"concurrent register diverged worktree_ids: {wt_ids}"
assert len(pv_ids) == 1, f"concurrent register diverged preview_ids: {pv_ids}"
PY
record_scenario "drive-6-concurrent-register" "4x parallel bdev register --path concurrent --json" 0 "passed" \
  "16-concurrent-1.stdout.txt" "16-concurrent-1.stderr.txt" \
  "16-concurrent-2.stdout.txt" "16-concurrent-2.stderr.txt" \
  "16-concurrent-3.stdout.txt" "16-concurrent-3.stderr.txt" \
  "16-concurrent-4.stdout.txt" "16-concurrent-4.stderr.txt"

run_bdev_ok "17-list-all" list --json
run_validate_contract --payload-only --payload "${EVIDENCE_DIR}/17-list-all.stdout.txt"
record_scenario "drive-6-list-all" "bdev list --json" 0 "passed" "17-list-all.stdout.txt" "17-list-all.stderr.txt"

echo "==> [drive 7/7] Strict CLI negative checks"
check_cli_reject() {
  local label="$1"
  shift
  run_bdev_fail "18-cli-${label}" "$@"
  local cmd_desc="bdev"
  if [[ $# -gt 0 ]]; then
    cmd_desc="bdev $*"
  fi
  record_scenario "drive-7-cli-${label}" "${cmd_desc}" "${LAST_FAIL_RC}" "passed" "18-cli-${label}.stdout.txt" "18-cli-${label}.stderr.txt"
}

check_cli_reject "bogus-flag" --bogus
check_cli_reject "version-extra" --version --invalid
check_cli_reject "unknown-subcmd" bogus-subcommand
check_cli_reject "bare-no-args"
check_cli_reject "bogus-json" --bogus --json
run_validate_contract --payload-only --payload "${EVIDENCE_DIR}/18-cli-bogus-json.stderr.txt"

python3 - "${EVIDENCE_DIR}" "${RUN_ID}" "${SCENARIOS_LOG}" <<'PY'
import json, pathlib, sys
ev = pathlib.Path(sys.argv[1])
scenarios_log = pathlib.Path(sys.argv[3])
scenarios = [
    json.loads(line)
    for line in scenarios_log.read_text(encoding="utf-8").splitlines()
    if line.strip()
]
files = sorted(p.name for p in ev.iterdir() if p.is_file())
summary = {
    "run_id": sys.argv[2],
    "status": "passed",
    "evidence_dir": str(ev),
    "scenario_count": len(scenarios),
    "scenarios": scenarios,
    "artifact_count": len(files),
    "artifacts": files,
}
(ev / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
PY

echo "==> [cleanup] Removing scratch directory ${SCRATCH_DIR} and verifying evidence survival"
cleanup_scratch
trap - EXIT

if [[ -e "${SCRATCH_DIR}" ]]; then
  echo "error: scratch directory survived cleanup: ${SCRATCH_DIR}" >&2
  exit 1
fi
if [[ ! -f "${EVIDENCE_DIR}/summary.json" ]]; then
  echo "error: evidence summary missing after cleanup: ${EVIDENCE_DIR}/summary.json" >&2
  exit 1
fi

echo "ok: E2E verification passed; proof artifacts preserved at ${EVIDENCE_DIR}"
