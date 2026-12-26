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

DAEMON_STATE_DIR="${SCRATCH_DIR}/daemon-state"
LIVE_PROXY_STATE_DIR="${SCRATCH_DIR}/live-proxy-state"
ADOPT_STATE_DIR="${SCRATCH_DIR}/adopt-restart-state"
SLEEP_WAKE_STATE_DIR="${SCRATCH_DIR}/sleep-wake-state"
DAEMON_FALLBACK_SOCKET_DIR=""
LIVE_PROXY_FALLBACK_SOCKET_DIR=""
ADOPT_FALLBACK_SOCKET_DIR=""
SLEEP_WAKE_FALLBACK_SOCKET_DIR=""

cleanup_scratch() {
  if [[ -n "${BDEV_BIN:-}" && -x "${BDEV_BIN}" && -d "${DAEMON_STATE_DIR}" ]]; then
    "${BDEV_BIN}" daemon stop --state-dir "${DAEMON_STATE_DIR}" >/dev/null 2>&1 || true
  fi
  if [[ -n "${BDEV_BIN:-}" && -x "${BDEV_BIN}" && -d "${LIVE_PROXY_STATE_DIR}" ]]; then
    "${BDEV_BIN}" daemon stop --state-dir "${LIVE_PROXY_STATE_DIR}" >/dev/null 2>&1 || true
  fi
  if [[ -n "${BDEV_BIN:-}" && -x "${BDEV_BIN}" && -d "${ADOPT_STATE_DIR}" ]]; then
    "${BDEV_BIN}" daemon stop --state-dir "${ADOPT_STATE_DIR}" >/dev/null 2>&1 || true
  fi
  if [[ -n "${BDEV_BIN:-}" && -x "${BDEV_BIN}" && -d "${SLEEP_WAKE_STATE_DIR}" ]]; then
    "${BDEV_BIN}" daemon stop --state-dir "${SLEEP_WAKE_STATE_DIR}" >/dev/null 2>&1 || true
  fi
  if [[ -n "${DAEMON_FALLBACK_SOCKET_DIR}" && -d "${DAEMON_FALLBACK_SOCKET_DIR}" ]]; then
    rm -rf -- "${DAEMON_FALLBACK_SOCKET_DIR}" 2>/dev/null || true
  fi
  if [[ -n "${LIVE_PROXY_FALLBACK_SOCKET_DIR}" && -d "${LIVE_PROXY_FALLBACK_SOCKET_DIR}" ]]; then
    rm -rf -- "${LIVE_PROXY_FALLBACK_SOCKET_DIR}" 2>/dev/null || true
  fi
  if [[ -n "${ADOPT_FALLBACK_SOCKET_DIR}" && -d "${ADOPT_FALLBACK_SOCKET_DIR}" ]]; then
    rm -rf -- "${ADOPT_FALLBACK_SOCKET_DIR}" 2>/dev/null || true
  fi
  if [[ -n "${SLEEP_WAKE_FALLBACK_SOCKET_DIR}" && -d "${SLEEP_WAKE_FALLBACK_SOCKET_DIR}" ]]; then
    rm -rf -- "${SLEEP_WAKE_FALLBACK_SOCKET_DIR}" 2>/dev/null || true
  fi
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
command -v node >/dev/null 2>&1 || { echo "error: node not found on PATH" >&2; exit 1; }
command -v curl >/dev/null 2>&1 || { echo "error: curl not found on PATH" >&2; exit 1; }
command -v openssl >/dev/null 2>&1 || { echo "error: openssl not found on PATH" >&2; exit 1; }

export BLOOD_LOCALHOST_HOME="${SCRATCH_DIR}/state"
BDEV_BIN="${SCRATCH_DIR}/bdev"

VALIDATE_FLAGS=()
if [[ "${BDEV_E2E_REQUIRE_JSONSCHEMA:-0}" == "1" ]]; then
  VALIDATE_FLAGS+=(--require-jsonschema)
fi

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

if [[ -f "${REPO_ROOT}/package.lock" ]]; then
  echo "==> [launch] Fetching locked Blood dependencies"
  (cd "${REPO_ROOT}" && blood pkg fetch)
fi

echo "==> [launch] Building bdev into ${BDEV_BIN}"
(cd "${REPO_ROOT}" && blood build -o "${BDEV_BIN}")
record_scenario "launch-build" "blood build -o bdev" 0 "passed"

echo "==> [doctor] Verifying compiled binary and contract parity"
[[ -x "${BDEV_BIN}" ]] || { echo "error: compiled bdev binary is not executable" >&2; exit 1; }

VERSION_STDOUT="${EVIDENCE_DIR}/01-version.stdout.txt"
VERSION_STDERR="${EVIDENCE_DIR}/01-version.stderr.txt"
"${BDEV_BIN}" --version >"${VERSION_STDOUT}" 2>"${VERSION_STDERR}"
version_text="$(cat "${VERSION_STDOUT}")"
if [[ "${version_text}" != "bdev 0.1.0 (blood-localhost/v1)" ]]; then
  echo "error: unexpected --version output: '${version_text}'" >&2
  exit 1
fi
if [[ -s "${VERSION_STDERR}" ]]; then
  echo "error: unexpected stderr on --version" >&2
  exit 1
fi
record_scenario "doctor-version" "bdev --version" 0 "passed" "01-version.stdout.txt" "01-version.stderr.txt"

python3 "${REPO_ROOT}/scripts/validate-contract.py" ${VALIDATE_FLAGS[@]+"${VALIDATE_FLAGS[@]}"} --bdev "${BDEV_BIN}" | tee "${EVIDENCE_DIR}/02-contract-validate.txt"
record_scenario "doctor-contract-parity" "python3 scripts/validate-contract.py --bdev bdev" 0 "passed" "02-contract-validate.txt"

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

check_mode_0700() {
  local target="$1"
  python3 - "${target}" <<'PY'
import os, stat, sys
p = sys.argv[1]
mode = stat.S_IMODE(os.stat(p).st_mode)
if mode != 0o700:
    print(f"error: expected 0700 on {p}, got {oct(mode)}", file=sys.stderr)
    sys.exit(1)
PY
}

echo "==> [drive 1/12] Two independent clones at identical commit and ambiguous branch resolve"
ORIGIN_REPO="${SCRATCH_DIR}/repos/origin"
CLONE_A="${SCRATCH_DIR}/repos/clone-a"
CLONE_B="${SCRATCH_DIR}/repos/clone-b"
init_repo "${ORIGIN_REPO}" "main"
git clone -q "${ORIGIN_REPO}" "${CLONE_A}"
git clone -q "${ORIGIN_REPO}" "${CLONE_B}"

"${BDEV_BIN}" register --path "${CLONE_A}" --json >"${EVIDENCE_DIR}/03-register-clone-a.json" 2>"${EVIDENCE_DIR}/03-register-clone-a.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/03-register-clone-a.stderr.txt" ]] || { echo "error: unexpected stderr registering clone-a" >&2; exit 1; }
"${BDEV_BIN}" register --path "${CLONE_B}" --json >"${EVIDENCE_DIR}/04-register-clone-b.json" 2>"${EVIDENCE_DIR}/04-register-clone-b.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/04-register-clone-b.stderr.txt" ]] || { echo "error: unexpected stderr registering clone-b" >&2; exit 1; }

python3 "${REPO_ROOT}/scripts/validate-contract.py" ${VALIDATE_FLAGS[@]+"${VALIDATE_FLAGS[@]}"} \
  --payload-only \
  --payload "${EVIDENCE_DIR}/03-register-clone-a.json" \
  --payload "${EVIDENCE_DIR}/04-register-clone-b.json"

check_mode_0600 "${BLOOD_LOCALHOST_HOME}/state.json"
check_mode_0600 "${BLOOD_LOCALHOST_HOME}/journal.jsonl"

python3 - "${EVIDENCE_DIR}/03-register-clone-a.json" "${EVIDENCE_DIR}/04-register-clone-b.json" "${BLOOD_LOCALHOST_HOME}/state.json" <<'PY'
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
  "03-register-clone-a.json" "04-register-clone-b.json"

set +e
"${BDEV_BIN}" resolve main --json >"${EVIDENCE_DIR}/05-ambiguous-branch.stdout.txt" 2>"${EVIDENCE_DIR}/05-ambiguous-branch.stderr.json"
ambig_rc=$?
set -e
[[ "${ambig_rc}" -ne 0 ]] || { echo "error: ambiguous branch resolve unexpectedly exited 0" >&2; exit 1; }
[[ ! -s "${EVIDENCE_DIR}/05-ambiguous-branch.stdout.txt" ]] || { echo "error: ambiguous branch resolve polluted stdout" >&2; exit 1; }
python3 "${REPO_ROOT}/scripts/validate-contract.py" ${VALIDATE_FLAGS[@]+"${VALIDATE_FLAGS[@]}"} --payload-only --payload "${EVIDENCE_DIR}/05-ambiguous-branch.stderr.json"
python3 - "${EVIDENCE_DIR}/05-ambiguous-branch.stderr.json" <<'PY'
import json, sys
doc = json.load(open(sys.argv[1], encoding="utf-8"))
assert doc["error"]["code"] == "AMBIGUOUS_TARGET", doc
assert len(doc["error"]["candidates"]) == 2, doc
PY
record_scenario "drive-1-ambiguous-branch" "bdev resolve main --json" "${ambig_rc}" "passed" \
  "05-ambiguous-branch.stdout.txt" "05-ambiguous-branch.stderr.json"

echo "==> [drive 2/12] Linked worktree, named service, and git worktree move relocation"
WT_A="${SCRATCH_DIR}/repos/wt-a"
WT_B="${SCRATCH_DIR}/repos/wt-b"
git -C "${CLONE_A}" worktree add -q -b feat/linked "${WT_A}"
"${BDEV_BIN}" register --path "${WT_A}" --service api --json >"${EVIDENCE_DIR}/06-register-linked.json" 2>"${EVIDENCE_DIR}/06-register-linked.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/06-register-linked.stderr.txt" ]] || { echo "error: unexpected stderr registering linked worktree" >&2; exit 1; }
python3 "${REPO_ROOT}/scripts/validate-contract.py" ${VALIDATE_FLAGS[@]+"${VALIDATE_FLAGS[@]}"} --payload-only --payload "${EVIDENCE_DIR}/06-register-linked.json"

LINKED_PREVIEW_ID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["preview_id"])' "${EVIDENCE_DIR}/06-register-linked.json")"
git -C "${CLONE_A}" worktree move "${WT_A}" "${WT_B}"
"${BDEV_BIN}" resolve "${LINKED_PREVIEW_ID}" --json >"${EVIDENCE_DIR}/07-resolved-moved.json" 2>"${EVIDENCE_DIR}/07-resolved-moved.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/07-resolved-moved.stderr.txt" ]] || { echo "error: unexpected stderr resolving moved worktree" >&2; exit 1; }
python3 "${REPO_ROOT}/scripts/validate-contract.py" ${VALIDATE_FLAGS[@]+"${VALIDATE_FLAGS[@]}"} --payload-only --payload "${EVIDENCE_DIR}/07-resolved-moved.json"
python3 - "${EVIDENCE_DIR}/03-register-clone-a.json" "${EVIDENCE_DIR}/06-register-linked.json" "${EVIDENCE_DIR}/07-resolved-moved.json" "${WT_B}" <<'PY'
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
  "06-register-linked.json" "07-resolved-moved.json"

echo "==> [drive 3/12] Branch switch, rename, dirty state, detached HEAD, and unborn branch"
CLONE_A_PREVIEW_ID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["preview_id"])' "${EVIDENCE_DIR}/03-register-clone-a.json")"
git -C "${CLONE_A}" checkout -q -b feat/live-switch
git -C "${CLONE_A}" branch -m feat/live-renamed
printf 'dirty\n' > "${CLONE_A}/dirty.txt"
"${BDEV_BIN}" resolve "${CLONE_A_PREVIEW_ID}" --json >"${EVIDENCE_DIR}/08-branch-switched.json"
python3 "${REPO_ROOT}/scripts/validate-contract.py" ${VALIDATE_FLAGS[@]+"${VALIDATE_FLAGS[@]}"} --payload-only --payload "${EVIDENCE_DIR}/08-branch-switched.json"
python3 - "${EVIDENCE_DIR}/03-register-clone-a.json" "${EVIDENCE_DIR}/08-branch-switched.json" <<'PY'
import json, sys
orig = json.load(open(sys.argv[1], encoding="utf-8"))
cur = json.load(open(sys.argv[2], encoding="utf-8"))
assert cur["preview_id"] == orig["preview_id"]
assert cur["worktree_id"] == orig["worktree_id"]
assert cur["revision"]["branch"] == "feat/live-renamed"
assert cur["revision"]["dirty"] is True
PY

git -C "${CLONE_A}" checkout -q --detach HEAD
"${BDEV_BIN}" resolve "${CLONE_A_PREVIEW_ID}" --json >"${EVIDENCE_DIR}/09-detached.json"
python3 "${REPO_ROOT}/scripts/validate-contract.py" ${VALIDATE_FLAGS[@]+"${VALIDATE_FLAGS[@]}"} --payload-only --payload "${EVIDENCE_DIR}/09-detached.json"
python3 - "${EVIDENCE_DIR}/09-detached.json" <<'PY'
import json, sys
cur = json.load(open(sys.argv[1], encoding="utf-8"))
assert cur["revision"]["detached"] is True
assert cur["revision"]["branch"] is None
PY

UNBORN_REPO="${SCRATCH_DIR}/repos/unborn"
mkdir -p "${UNBORN_REPO}"
git init -q -b trunk "${UNBORN_REPO}"
"${BDEV_BIN}" register --path "${UNBORN_REPO}" --json >"${EVIDENCE_DIR}/10-unborn.json"
python3 "${REPO_ROOT}/scripts/validate-contract.py" ${VALIDATE_FLAGS[@]+"${VALIDATE_FLAGS[@]}"} --payload-only --payload "${EVIDENCE_DIR}/10-unborn.json"
python3 - "${EVIDENCE_DIR}/10-unborn.json" <<'PY'
import json, sys
cur = json.load(open(sys.argv[1], encoding="utf-8"))
assert cur["revision"]["unborn"] is True
assert cur["revision"]["head_sha"] is None
assert cur["revision"]["branch"] == "trunk"
PY
record_scenario "drive-3-git-revisions" "bdev resolve <preview_id> --json (switch/rename/dirty/detached) && bdev register --path unborn --json" 0 "passed" \
  "08-branch-switched.json" "09-detached.json" "10-unborn.json"

echo "==> [drive 4/12] Copy protection (cp -R) and read-only repo"
COPY_REPO="${SCRATCH_DIR}/repos/clone-b-copy"
cp -R "${CLONE_B}" "${COPY_REPO}"
"${BDEV_BIN}" register --path "${COPY_REPO}" --json >"${EVIDENCE_DIR}/11-cp-copy.json"
python3 "${REPO_ROOT}/scripts/validate-contract.py" ${VALIDATE_FLAGS[@]+"${VALIDATE_FLAGS[@]}"} --payload-only --payload "${EVIDENCE_DIR}/11-cp-copy.json"
python3 - "${EVIDENCE_DIR}/04-register-clone-b.json" "${EVIDENCE_DIR}/11-cp-copy.json" <<'PY'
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
"${BDEV_BIN}" register --path "${RO_REPO}" --json >"${EVIDENCE_DIR}/12-readonly.json"
python3 "${REPO_ROOT}/scripts/validate-contract.py" ${VALIDATE_FLAGS[@]+"${VALIDATE_FLAGS[@]}"} --payload-only --payload "${EVIDENCE_DIR}/12-readonly.json"
chmod -R u+w "${RO_REPO}"
record_scenario "drive-4-copy-and-readonly" "bdev register --path clone-b-copy --json && bdev register --path ro-repo --json" 0 "passed" \
  "11-cp-copy.json" "12-readonly.json"

echo "==> [drive 5/12] Deleted nested worktree inside parent repo and non-resurrection"
PARENT_REPO="${SCRATCH_DIR}/repos/parent"
NESTED_REPO="${PARENT_REPO}/nested"
init_repo "${PARENT_REPO}" "parent-main"
init_repo "${NESTED_REPO}" "nested-main"
"${BDEV_BIN}" register --path "${NESTED_REPO}" --json >"${EVIDENCE_DIR}/13-nested-before.json"
NESTED_PREVIEW_ID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["preview_id"])' "${EVIDENCE_DIR}/13-nested-before.json")"

rm -rf -- "${NESTED_REPO}"
mkdir -p "${NESTED_REPO}"

set +e
"${BDEV_BIN}" resolve "${NESTED_PREVIEW_ID}" --json >"${EVIDENCE_DIR}/14-nested-removed.stdout.txt" 2>"${EVIDENCE_DIR}/14-nested-removed.stderr.json"
nested_rc=$?
set -e
[[ "${nested_rc}" -ne 0 ]] || { echo "error: deleted nested worktree unexpectedly resolved" >&2; exit 1; }
[[ ! -s "${EVIDENCE_DIR}/14-nested-removed.stdout.txt" ]] || { echo "error: deleted nested worktree polluted stdout" >&2; exit 1; }
python3 "${REPO_ROOT}/scripts/validate-contract.py" ${VALIDATE_FLAGS[@]+"${VALIDATE_FLAGS[@]}"} --payload-only --payload "${EVIDENCE_DIR}/14-nested-removed.stderr.json"
python3 - "${EVIDENCE_DIR}/14-nested-removed.stderr.json" <<'PY'
import json, sys
doc = json.load(open(sys.argv[1], encoding="utf-8"))
assert doc["error"]["code"] == "WORKTREE_REMOVED", doc
assert doc["error"]["http_status"] == 410, doc
PY
record_scenario "drive-5-nested-tombstone" "bdev resolve <nested_preview_id> --json" "${nested_rc}" "passed" \
  "13-nested-before.json" "14-nested-removed.stdout.txt" "14-nested-removed.stderr.json"

rm -rf -- "${NESTED_REPO}"
init_repo "${NESTED_REPO}" "nested-reborn"
"${BDEV_BIN}" register --path "${NESTED_REPO}" --json >"${EVIDENCE_DIR}/15-nested-recreated.json"
python3 "${REPO_ROOT}/scripts/validate-contract.py" ${VALIDATE_FLAGS[@]+"${VALIDATE_FLAGS[@]}"} --payload-only --payload "${EVIDENCE_DIR}/15-nested-recreated.json"
python3 - "${EVIDENCE_DIR}/13-nested-before.json" "${EVIDENCE_DIR}/15-nested-recreated.json" <<'PY'
import json, sys
old = json.load(open(sys.argv[1], encoding="utf-8"))
new = json.load(open(sys.argv[2], encoding="utf-8"))
assert new["preview_id"] != old["preview_id"], "tombstoned route was resurrected!"
assert new["worktree_id"] != old["worktree_id"], "tombstoned worktree_id was reused!"
PY
record_scenario "drive-5-nested-non-resurrection" "bdev register --path parent/nested --json" 0 "passed" \
  "15-nested-recreated.json"

echo "==> [drive 6/12] Concurrent multi-process registration and list verification"
CONC_REPO="${SCRATCH_DIR}/repos/concurrent"
init_repo "${CONC_REPO}" "conc-main"
pids=()
for n in 1 2 3 4; do
  "${BDEV_BIN}" register --path "${CONC_REPO}" --json >"${EVIDENCE_DIR}/16-concurrent-${n}.json" 2>"${EVIDENCE_DIR}/16-concurrent-${n}.stderr.txt" &
  pids+=("$!")
done
for pid in "${pids[@]}"; do
  wait "${pid}"
done
python3 - "${EVIDENCE_DIR}/16-concurrent-1.json" "${EVIDENCE_DIR}/16-concurrent-2.json" "${EVIDENCE_DIR}/16-concurrent-3.json" "${EVIDENCE_DIR}/16-concurrent-4.json" <<'PY'
import json, sys
docs = [json.load(open(p, encoding="utf-8")) for p in sys.argv[1:]]
wt_ids = {d["worktree_id"] for d in docs}
pv_ids = {d["preview_id"] for d in docs}
assert len(wt_ids) == 1, f"concurrent register diverged worktree_ids: {wt_ids}"
assert len(pv_ids) == 1, f"concurrent register diverged preview_ids: {pv_ids}"
PY
record_scenario "drive-6-concurrent-register" "4x parallel bdev register --path concurrent --json" 0 "passed" \
  "16-concurrent-1.json" "16-concurrent-2.json" "16-concurrent-3.json" "16-concurrent-4.json"

"${BDEV_BIN}" list --json >"${EVIDENCE_DIR}/17-list-all.json" 2>"${EVIDENCE_DIR}/17-list-all.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/17-list-all.stderr.txt" ]] || { echo "error: unexpected stderr on list --json" >&2; exit 1; }
python3 "${REPO_ROOT}/scripts/validate-contract.py" ${VALIDATE_FLAGS[@]+"${VALIDATE_FLAGS[@]}"} --payload-only --payload "${EVIDENCE_DIR}/17-list-all.json"
record_scenario "drive-6-list-all" "bdev list --json" 0 "passed" "17-list-all.json" "17-list-all.stderr.txt"

echo "==> [drive 7/12] Strict CLI negative checks"
check_cli_reject() {
  local label="$1"
  shift
  local out_file="${EVIDENCE_DIR}/18-cli-${label}.stdout.txt"
  local err_file="${EVIDENCE_DIR}/18-cli-${label}.stderr.txt"
  set +e
  "${BDEV_BIN}" "$@" >"${out_file}" 2>"${err_file}"
  local rc=$?
  set -e
  if [[ "${rc}" -eq 0 ]]; then
    echo "error: expected nonzero exit for CLI case '${label}' ($*)" >&2
    exit 1
  fi
  if [[ -s "${out_file}" ]]; then
    echo "error: CLI error case '${label}' wrote to stdout" >&2
    exit 1
  fi
  if [[ ! -s "${err_file}" ]]; then
    echo "error: CLI error case '${label}' wrote nothing to stderr" >&2
    exit 1
  fi
  local cmd_desc="bdev"
  if [[ $# -gt 0 ]]; then
    cmd_desc="bdev $*"
  fi
  record_scenario "drive-7-cli-${label}" "${cmd_desc}" "${rc}" "passed" "18-cli-${label}.stdout.txt" "18-cli-${label}.stderr.txt"
}

check_cli_reject "bogus-flag" --bogus
check_cli_reject "version-extra" --version --invalid
check_cli_reject "unknown-subcmd" bogus-subcommand
check_cli_reject "bare-no-args"
check_cli_reject "bogus-json" --bogus --json
python3 "${REPO_ROOT}/scripts/validate-contract.py" ${VALIDATE_FLAGS[@]+"${VALIDATE_FLAGS[@]}"} --payload-only --payload "${EVIDENCE_DIR}/18-cli-bogus-json.stderr.txt"
check_cli_reject "log-writer-bogus" __log-writer --bogus
check_cli_reject "daemon-bogus" daemon bogus
check_cli_reject "daemon-start-both" daemon start --foreground --background

echo "==> [drive 8/12] Compiled bdev __log-writer segmented rotation, 0700/0600 modes, and DecimalU64 metadata"
LOG_WRITER_DIR="${SCRATCH_DIR}/log-writer-proof"
LOG_WRITER_OUT="${EVIDENCE_DIR}/19-log-writer.stdout.txt"
LOG_WRITER_ERR="${EVIDENCE_DIR}/19-log-writer.stderr.txt"
python3 - <<'PY' | "${BDEV_BIN}" __log-writer --dir "${LOG_WRITER_DIR}" --max-segment-bytes 128 --max-segments 3 --max-total-bytes 384 --chunk-bytes 64 >"${LOG_WRITER_OUT}" 2>"${LOG_WRITER_ERR}"
import sys
for i in range(1, 41):
    sys.stdout.write(f"LOG-REC-{i:04d}-SEGMENTED-CHECK\n")
sys.stdout.flush()
PY
[[ ! -s "${LOG_WRITER_OUT}" ]] || { echo "error: bdev __log-writer wrote unexpected stdout" >&2; exit 1; }
[[ ! -s "${LOG_WRITER_ERR}" ]] || { echo "error: bdev __log-writer wrote unexpected stderr" >&2; exit 1; }
check_mode_0700 "${LOG_WRITER_DIR}"
check_mode_0600 "${LOG_WRITER_DIR}/log.meta"
check_mode_0600 "${LOG_WRITER_DIR}/log.status"
cp "${LOG_WRITER_DIR}/log.meta" "${EVIDENCE_DIR}/19-log-writer.meta.json"
python3 - "${LOG_WRITER_DIR}" <<'PY'
import json, os, pathlib, stat, sys
d = pathlib.Path(sys.argv[1])
meta = json.loads((d / "log.meta").read_text(encoding="utf-8"))
status_path = d / "log.status"
assert status_path.stat().st_size == 512, f"expected 512B log.status, got {status_path.stat().st_size}"
status = json.loads(status_path.read_text(encoding="utf-8").strip())
assert status["schema"] == "blood-localhost/logs-status/v1", status
assert status["writer_exited"] is True and status["dropped_bytes"] == 0, status
assert meta["schema"] == "blood-localhost/logs-meta/v1", meta
assert meta["writer_exited"] is True, meta
assert meta["writer_exit_reason"] == "eof", meta
assert meta["dropped_bytes"] == 0, meta
assert meta["write_error_count"] == 0, meta
assert meta["total_bytes_written"] == 40 * len("LOG-REC-0001-SEGMENTED-CHECK\n"), meta
assert meta["next_cursor"] == meta["total_bytes_written"], meta
assert meta["earliest_cursor"] > 0, meta
assert 1 <= len(meta["segments"]) <= 3, meta
total_disk = 0
for seg in meta["segments"]:
    p = d / seg["file_name"]
    assert p.is_file(), f"missing segment {p}"
    mode = stat.S_IMODE(os.stat(p).st_mode)
    assert mode == 0o600, f"expected 0600 on {p}, got {oct(mode)}"
    total_disk += p.stat().st_size
assert total_disk <= 384, f"disk usage exceeded max_total_bytes: {total_disk}"
PY
record_scenario "drive-8-log-writer" "bdev __log-writer --dir <dir> --max-segment-bytes 128 --max-segments 3 --max-total-bytes 384" 0 "passed" \
  "19-log-writer.stdout.txt" "19-log-writer.stderr.txt" "19-log-writer.meta.json"

echo "==> [drive 9/12] Compiled adapter probe and own-group supervisor + detached bdev __log-writer E2E"
ADAPTERS_PROBE_BIN="${SCRATCH_DIR}/bdev-adapters-probe"
RUNTIME_PROBE_BIN="${SCRATCH_DIR}/bdev-runtime-probe"
SUP_SCRATCH="${SCRATCH_DIR}/sup-e2e"
mkdir -p "${SUP_SCRATCH}"
(cd "${REPO_ROOT}" && blood build bdev.adapters.probe.main -o "${ADAPTERS_PROBE_BIN}")
(cd "${REPO_ROOT}" && blood build bdev.runtime.probe.main -o "${RUNTIME_PROBE_BIN}")

"${ADAPTERS_PROBE_BIN}" >"${EVIDENCE_DIR}/20-adapters-probe.stdout.txt" 2>"${EVIDENCE_DIR}/20-adapters-probe.stderr.txt"
record_scenario "drive-9-adapters-probe" "bdev-adapters-probe" 0 "passed" \
  "20-adapters-probe.stdout.txt" "20-adapters-probe.stderr.txt"

"${RUNTIME_PROBE_BIN}" >"${EVIDENCE_DIR}/21-runtime-probe.stdout.txt" 2>"${EVIDENCE_DIR}/21-runtime-probe.stderr.txt"
"${RUNTIME_PROBE_BIN}" --supervisor-e2e --bdev "${BDEV_BIN}" --scratch "${SUP_SCRATCH}" >"${EVIDENCE_DIR}/22-supervisor-e2e.stdout.txt" 2>"${EVIDENCE_DIR}/22-supervisor-e2e.stderr.txt"
check_mode_0700 "${SUP_SCRATCH}/e2e-sup-logs"
check_mode_0600 "${SUP_SCRATCH}/e2e-sup-handle.json"
check_mode_0700 "${SUP_SCRATCH}/e2e-daemon-kill-logs"
check_mode_0600 "${SUP_SCRATCH}/e2e-daemon-kill-logs/log.meta"
check_mode_0600 "${SUP_SCRATCH}/e2e-daemon-kill-logs/log.status"
check_mode_0600 "${SUP_SCRATCH}/e2e-daemon-kill-handle.json"
python3 - "${SUP_SCRATCH}/e2e-sup-handle.json" "${SUP_SCRATCH}/e2e-daemon-kill-handle.json" <<'PY'
import json, pathlib, sys
for path_str in sys.argv[1:]:
    raw = pathlib.Path(path_str).read_text(encoding="utf-8")
    doc = json.loads(raw)
    assert doc["schema"] == "blood-localhost/launch-handle/v1", doc
    assert doc["root_pid"] == doc["root_pgid"] and doc["root_pid"] > 0, doc
    assert doc["log_writer_pid"] == doc["log_writer_pgid"] and doc["log_writer_pid"] != doc["root_pid"], doc
    assert "PATH=" not in raw, f"persisted launch handle leaked raw environment: {path_str}"
PY
cp "${SUP_SCRATCH}/e2e-sup-logs/log.meta" "${EVIDENCE_DIR}/22-supervisor-e2e.log-meta.json"
cp "${SUP_SCRATCH}/e2e-daemon-kill-logs/log.meta" "${EVIDENCE_DIR}/22-supervisor-e2e.daemon-kill-log-meta.json"
(cd "${REPO_ROOT}" && BDEV_E2E_BIN="${BDEV_BIN}" BDEV_E2E_REQUIRE_COMPILED_WRITER=1 BLOOD_NO_VERDICT_CACHE=1 blood test -k "supervisor survives daemon SIGKILL") >"${EVIDENCE_DIR}/23-compiled-daemon-kill-test.stdout.txt" 2>"${EVIDENCE_DIR}/23-compiled-daemon-kill-test.stderr.txt"
record_scenario "drive-9-supervisor-e2e" "bdev-runtime-probe --supervisor-e2e --bdev bdev --scratch <dir> + compiled bdev __log-writer daemon-kill test" 0 "passed" \
  "21-runtime-probe.stdout.txt" "21-runtime-probe.stderr.txt" "22-supervisor-e2e.stdout.txt" "22-supervisor-e2e.stderr.txt" "22-supervisor-e2e.log-meta.json" "22-supervisor-e2e.daemon-kill-log-meta.json" "23-compiled-daemon-kill-test.stdout.txt" "23-compiled-daemon-kill-test.stderr.txt"

echo "==> [drive 10/12] Resident daemon election, Draft 2020-12 discovery.json, peer-UID IPC, single-writer CLI routing, and SIGKILL recovery"
DAEMON_REPO="${SCRATCH_DIR}/repos/daemon-app"
init_repo "${DAEMON_REPO}" "feat/daemon-e2e"
IGNORED_XDG_DIR="${SCRATCH_DIR}/ignored-xdg"

XDG_STATE_HOME="${IGNORED_XDG_DIR}" BLOOD_LOCALHOST_HOME="${DAEMON_STATE_DIR}" \
  "${BDEV_BIN}" daemon start --json >"${EVIDENCE_DIR}/24-daemon-start.json" 2>"${EVIDENCE_DIR}/24-daemon-start.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/24-daemon-start.stderr.txt" ]] || { echo "error: unexpected stderr starting daemon" >&2; exit 1; }
[[ ! -e "${IGNORED_XDG_DIR}" ]] || { echo "error: daemon touched XDG_STATE_HOME instead of BLOOD_LOCALHOST_HOME" >&2; exit 1; }

check_mode_0700 "${DAEMON_STATE_DIR}"
check_mode_0600 "${DAEMON_STATE_DIR}/daemon.lock"
check_mode_0600 "${DAEMON_STATE_DIR}/discovery.json"
check_mode_0600 "${DAEMON_STATE_DIR}/state.json"
check_mode_0600 "${DAEMON_STATE_DIR}/journal.jsonl"
cp "${DAEMON_STATE_DIR}/discovery.json" "${EVIDENCE_DIR}/24-discovery.json"

DAEMON_CTL_SOCK="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["control_socket"])' "${DAEMON_STATE_DIR}/discovery.json")"
case "${DAEMON_CTL_SOCK}" in
  "${DAEMON_STATE_DIR}/"*) ;;
  /tmp/bdev-*) DAEMON_FALLBACK_SOCKET_DIR="$(dirname "${DAEMON_CTL_SOCK}")" ;;
esac
check_mode_0600 "${DAEMON_CTL_SOCK}"

python3 "${REPO_ROOT}/scripts/validate-contract.py" ${VALIDATE_FLAGS[@]+"${VALIDATE_FLAGS[@]}"} \
  --payload-only \
  --payload "${EVIDENCE_DIR}/24-daemon-start.json" \
  --payload "${EVIDENCE_DIR}/24-discovery.json"

# Duplicate daemon start MUST fail closed with DAEMON_ALREADY_RUNNING without disturbing live daemon!
set +e
BLOOD_LOCALHOST_HOME="${DAEMON_STATE_DIR}" "${BDEV_BIN}" daemon start --json \
  >"${EVIDENCE_DIR}/25-daemon-duplicate.stdout.txt" 2>"${EVIDENCE_DIR}/25-daemon-duplicate.stderr.json"
dup_rc=$?
set -e
[[ "${dup_rc}" -ne 0 ]] || { echo "error: duplicate daemon start unexpectedly exited 0" >&2; exit 1; }
[[ ! -s "${EVIDENCE_DIR}/25-daemon-duplicate.stdout.txt" ]] || { echo "error: duplicate daemon start polluted stdout" >&2; exit 1; }
python3 "${REPO_ROOT}/scripts/validate-contract.py" ${VALIDATE_FLAGS[@]+"${VALIDATE_FLAGS[@]}"} \
  --payload-only --payload "${EVIDENCE_DIR}/25-daemon-duplicate.stderr.json"
python3 - "${EVIDENCE_DIR}/25-daemon-duplicate.stderr.json" <<'PY'
import json, sys
doc = json.load(open(sys.argv[1], encoding="utf-8"))
assert doc["error"]["code"] == "DAEMON_ALREADY_RUNNING", doc
PY

# Live daemon status + single-writer CLI register/list/resolve/status routed through ctl.sock!
BLOOD_LOCALHOST_HOME="${DAEMON_STATE_DIR}" "${BDEV_BIN}" daemon status --json >"${EVIDENCE_DIR}/26-daemon-status.json" 2>"${EVIDENCE_DIR}/26-daemon-status.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/26-daemon-status.stderr.txt" ]] || { echo "error: unexpected stderr on daemon status" >&2; exit 1; }
BLOOD_LOCALHOST_HOME="${DAEMON_STATE_DIR}" "${BDEV_BIN}" register --path "${DAEMON_REPO}" --json >"${EVIDENCE_DIR}/27-daemon-register.json" 2>"${EVIDENCE_DIR}/27-daemon-register.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/27-daemon-register.stderr.txt" ]] || { echo "error: unexpected stderr on daemon-routed register" >&2; exit 1; }
DAEMON_PREVIEW_ID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["preview_id"])' "${EVIDENCE_DIR}/27-daemon-register.json")"
BLOOD_LOCALHOST_HOME="${DAEMON_STATE_DIR}" "${BDEV_BIN}" status --json >"${EVIDENCE_DIR}/28-status.json" 2>"${EVIDENCE_DIR}/28-status.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/28-status.stderr.txt" ]] || { echo "error: unexpected stderr on bdev status" >&2; exit 1; }
BLOOD_LOCALHOST_HOME="${DAEMON_STATE_DIR}" "${BDEV_BIN}" list --json >"${EVIDENCE_DIR}/29-daemon-list.json" 2>"${EVIDENCE_DIR}/29-daemon-list.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/29-daemon-list.stderr.txt" ]] || { echo "error: unexpected stderr on daemon-routed list" >&2; exit 1; }
BLOOD_LOCALHOST_HOME="${DAEMON_STATE_DIR}" "${BDEV_BIN}" resolve "${DAEMON_PREVIEW_ID}" --json >"${EVIDENCE_DIR}/30-daemon-resolve.json" 2>"${EVIDENCE_DIR}/30-daemon-resolve.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/30-daemon-resolve.stderr.txt" ]] || { echo "error: unexpected stderr on daemon-routed resolve" >&2; exit 1; }

python3 "${REPO_ROOT}/scripts/validate-contract.py" ${VALIDATE_FLAGS[@]+"${VALIDATE_FLAGS[@]}"} \
  --payload-only \
  --payload "${EVIDENCE_DIR}/26-daemon-status.json" \
  --payload "${EVIDENCE_DIR}/27-daemon-register.json" \
  --payload "${EVIDENCE_DIR}/28-status.json" \
  --payload "${EVIDENCE_DIR}/29-daemon-list.json" \
  --payload "${EVIDENCE_DIR}/30-daemon-resolve.json"

# Direct peer-UID Unix socket HTTP/1.1 checks (/v1/health, /v1/contract, /v1/state, /v1/events, 409 conflict guard)
python3 - "${DAEMON_CTL_SOCK}" "${DAEMON_PREVIEW_ID}" "${EVIDENCE_DIR}/24-discovery.json" <<'PY'
import json, socket, sys

sock_path, preview_id, disc_path = sys.argv[1:4]
disc = json.load(open(disc_path, encoding="utf-8"))

def req(method, target, body=None):
    payload = b"" if body is None else json.dumps(body).encode("utf-8")
    headers = [f"{method} {target} HTTP/1.1", "Host: bdev.localhost", "Connection: close"]
    if body is not None:
        headers.append("Content-Type: application/json")
        headers.append(f"Content-Length: {len(payload)}")
    raw = ("\r\n".join(headers) + "\r\n\r\n").encode("utf-8") + payload
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(5.0)
        s.connect(sock_path)
        s.sendall(raw)
        chunks = []
        while True:
            part = s.recv(65536)
            if not part:
                break
            chunks.append(part)
    resp = b"".join(chunks)
    head, _, resp_body = resp.partition(b"\r\n\r\n")
    status_line = head.decode("utf-8").split("\r\n", 1)[0]
    status = int(status_line.split(" ")[1])
    return status, resp_body.decode("utf-8")

st_h, body_h = req("GET", "/v1/health")
assert st_h == 200, (st_h, body_h)
health = json.loads(body_h)
assert health["ready"] is True and health["daemon_id"] == disc["daemon_id"], health

st_c, body_c = req("GET", "/v1/contract")
assert st_c == 200 and json.loads(body_c)["schema"] == "blood-localhost/v1"

st_s, body_s = req("GET", "/v1/state")
assert st_s == 200, (st_s, body_s)
assert "launch_nonce" not in body_s and "writer_nonce" not in body_s, "nonce leaked in /v1/state"
state_doc = json.loads(body_s)
assert len(state_doc["services"]) == 1 and state_doc["services"][0]["preview_id"] == preview_id, state_doc

st_e, body_e = req("GET", "/v1/events?since=0&follow=false")
assert st_e == 200, (st_e, body_e)
assert "event: worktree.registered" in body_e and preview_id in body_e, body_e
assert "launch_nonce" not in body_e and "writer_nonce" not in body_e, "nonce leaked in /v1/events"

st_g, body_g = req("POST", "/v1/services/stop", {"target": preview_id, "expected_generation": 999999})
assert st_g == 409 and json.loads(body_g)["error"]["code"] == "GENERATION_CONFLICT", (st_g, body_g)
PY

# Conflict guard on daemon stop (--process-id mismatch -> 409 PROCESS_ID_CONFLICT, daemon stays alive)
set +e
BLOOD_LOCALHOST_HOME="${DAEMON_STATE_DIR}" "${BDEV_BIN}" daemon stop --process-id 999999 --json \
  >"${EVIDENCE_DIR}/31-daemon-stop-conflict.stdout.txt" 2>"${EVIDENCE_DIR}/31-daemon-stop-conflict.stderr.json"
conflict_rc=$?
set -e
[[ "${conflict_rc}" -ne 0 ]] || { echo "error: daemon stop with wrong --process-id unexpectedly exited 0" >&2; exit 1; }
[[ ! -s "${EVIDENCE_DIR}/31-daemon-stop-conflict.stdout.txt" ]] || { echo "error: daemon stop conflict polluted stdout" >&2; exit 1; }
python3 "${REPO_ROOT}/scripts/validate-contract.py" ${VALIDATE_FLAGS[@]+"${VALIDATE_FLAGS[@]}"} \
  --payload-only --payload "${EVIDENCE_DIR}/31-daemon-stop-conflict.stderr.json"
python3 - "${EVIDENCE_DIR}/31-daemon-stop-conflict.stderr.json" <<'PY'
import json, sys
doc = json.load(open(sys.argv[1], encoding="utf-8"))
assert doc["error"]["code"] == "PROCESS_ID_CONFLICT", doc
PY

# Real SIGKILL daemon crash proof: kill live daemon PID, confirm stale discovery.json is ignored,
# restart daemon cleanly, verify worktree persisted across crash, then stop cleanly!
DAEMON_PID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["pid"])' "${DAEMON_STATE_DIR}/daemon.lock")"
kill -9 "${DAEMON_PID}"
python3 - "${DAEMON_PID}" <<'PY'
import os, sys, time
pid = int(sys.argv[1])
deadline = time.monotonic() + 5.0
while time.monotonic() < deadline:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        sys.exit(0)
    time.sleep(0.02)
sys.exit(1)
PY

set +e
BLOOD_LOCALHOST_HOME="${DAEMON_STATE_DIR}" "${BDEV_BIN}" daemon status --json \
  >"${EVIDENCE_DIR}/32-stale-discovery.stdout.txt" 2>"${EVIDENCE_DIR}/32-stale-discovery.stderr.json"
stale_rc=$?
set -e
[[ "${stale_rc}" -ne 0 ]] || { echo "error: stale discovery.json after SIGKILL unexpectedly reported daemon running" >&2; exit 1; }
[[ ! -s "${EVIDENCE_DIR}/32-stale-discovery.stdout.txt" ]] || { echo "error: stale discovery status polluted stdout" >&2; exit 1; }
python3 "${REPO_ROOT}/scripts/validate-contract.py" ${VALIDATE_FLAGS[@]+"${VALIDATE_FLAGS[@]}"} \
  --payload-only --payload "${EVIDENCE_DIR}/32-stale-discovery.stderr.json"
python3 - "${EVIDENCE_DIR}/32-stale-discovery.stderr.json" <<'PY'
import json, sys
doc = json.load(open(sys.argv[1], encoding="utf-8"))
assert doc["error"]["code"] == "DAEMON_NOT_RUNNING", doc
PY

# Restart daemon cleanly over stale discovery/socket and confirm registered worktree survived!
BLOOD_LOCALHOST_HOME="${DAEMON_STATE_DIR}" "${BDEV_BIN}" daemon start --json >"${EVIDENCE_DIR}/33-daemon-restart.json" 2>"${EVIDENCE_DIR}/33-daemon-restart.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/33-daemon-restart.stderr.txt" ]] || { echo "error: unexpected stderr restarting daemon after SIGKILL" >&2; exit 1; }
BLOOD_LOCALHOST_HOME="${DAEMON_STATE_DIR}" "${BDEV_BIN}" status --json >"${EVIDENCE_DIR}/34-status-after-restart.json" 2>"${EVIDENCE_DIR}/34-status-after-restart.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/34-status-after-restart.stderr.txt" ]] || { echo "error: unexpected stderr on status after daemon restart" >&2; exit 1; }
python3 "${REPO_ROOT}/scripts/validate-contract.py" ${VALIDATE_FLAGS[@]+"${VALIDATE_FLAGS[@]}"} \
  --payload-only \
  --payload "${EVIDENCE_DIR}/33-daemon-restart.json" \
  --payload "${EVIDENCE_DIR}/34-status-after-restart.json"
python3 - "${EVIDENCE_DIR}/34-status-after-restart.json" "${DAEMON_PREVIEW_ID}" <<'PY'
import json, sys
doc = json.load(open(sys.argv[1], encoding="utf-8"))
assert len(doc["services"]) == 1 and doc["services"][0]["preview_id"] == sys.argv[2], doc
PY

# Graceful daemon stop MUST remove discovery.json and ctl.sock cleanly!
BLOOD_LOCALHOST_HOME="${DAEMON_STATE_DIR}" "${BDEV_BIN}" daemon stop --json >"${EVIDENCE_DIR}/35-daemon-stop.json" 2>"${EVIDENCE_DIR}/35-daemon-stop.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/35-daemon-stop.stderr.txt" ]] || { echo "error: unexpected stderr on daemon stop" >&2; exit 1; }
python3 "${REPO_ROOT}/scripts/validate-contract.py" ${VALIDATE_FLAGS[@]+"${VALIDATE_FLAGS[@]}"} \
  --payload-only --payload "${EVIDENCE_DIR}/35-daemon-stop.json"
[[ ! -e "${DAEMON_STATE_DIR}/discovery.json" ]] || { echo "error: discovery.json survived graceful daemon stop" >&2; exit 1; }
[[ ! -e "${DAEMON_CTL_SOCK}" ]] || { echo "error: ctl.sock survived graceful daemon stop" >&2; exit 1; }
record_scenario "drive-10-daemon-election-ipc-sigkill" "bdev daemon start/status/register/list/resolve/status/SIGKILL/restart/stop + Draft 2020-12 discovery.json + Unix IPC" 0 "passed" \
  "24-daemon-start.json" "24-discovery.json" "25-daemon-duplicate.stderr.json" "26-daemon-status.json" "27-daemon-register.json" "28-status.json" "29-daemon-list.json" "30-daemon-resolve.json" "31-daemon-stop-conflict.stderr.json" "32-stale-discovery.stderr.json" "33-daemon-restart.json" "34-status-after-restart.json" "35-daemon-stop.json"

echo "==> [drive 11/12] Compiled bdev-daemon-probe live adoption, pre-spawn intent, and control API proof"
DAEMON_PROBE_BIN="${SCRATCH_DIR}/bdev-daemon-probe"
DAEMON_PROBE_SCRATCH="${SCRATCH_DIR}/daemon-probe"
mkdir -p "${DAEMON_PROBE_SCRATCH}"
(cd "${REPO_ROOT}" && blood build bdev.daemon.probe.main -o "${DAEMON_PROBE_BIN}")
"${DAEMON_PROBE_BIN}" --bdev "${BDEV_BIN}" --scratch "${DAEMON_PROBE_SCRATCH}" >"${EVIDENCE_DIR}/36-daemon-probe.stdout.txt" 2>"${EVIDENCE_DIR}/36-daemon-probe.stderr.txt"
record_scenario "drive-11-daemon-probe" "bdev-daemon-probe --bdev bdev --scratch <dir>" 0 "passed" \
  "36-daemon-probe.stdout.txt" "36-daemon-probe.stderr.txt"

echo "==> [drive 12/12] Live dual-stack HTTP+HTTPS proxy (IPv4+IPv6, SSE, WS, WSS), authenticated control plane, secret-free diagnostics, isolated TLS trust/untrust, and live CLI lifecycle"
LIVE_TRUST_DIR="${SCRATCH_DIR}/live-trust-store"
LIVE_REPO_V4="${SCRATCH_DIR}/repos/live-proxy-v4"
LIVE_REPO_V6="${SCRATCH_DIR}/repos/live-proxy-v6"
mkdir -p "${LIVE_TRUST_DIR}"
init_repo "${LIVE_REPO_V4}" "feat/live-v4"
init_repo "${LIVE_REPO_V6}" "feat/live-v6"

# Seed allowlisted diagnostic fixtures + strictly forbidden .env secret files in LIVE_REPO_V4
cat > "${LIVE_REPO_V4}/vite.config.ts" <<'EOF'
export default {
  server: { proxy: { "/api": "http://localhost:3000" } }
};
EOF
cat > "${LIVE_REPO_V4}/.env.example" <<'EOF'
NEXTAUTH_URL=http://127.0.0.1:4000/api/auth/callback
VITE_API_URL=http://localhost:8080
EOF
cat > "${LIVE_REPO_V4}/.env" <<'EOF'
NEXTAUTH_URL=http://localhost:9999
DATABASE_SECRET=CANARY_E2E_ENV_SECRET_999
EOF
cat > "${LIVE_REPO_V4}/.env.local" <<'EOF'
LOCAL_API_KEY=CANARY_E2E_LOCAL_SECRET_888
EOF

# Pre-seed an unrelated dummy CA certificate inside the isolated trust-store directory!
DUMMY_CA_PATH="${LIVE_TRUST_DIR}/dummy-unrelated-ca.pem"
DUMMY_KEY_PATH="${SCRATCH_DIR}/dummy-unrelated-ca.key"
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
  -keyout "${DUMMY_KEY_PATH}" -out "${DUMMY_CA_PATH}" -days 1 \
  -subj "/CN=Unrelated Dummy Root CA" >/dev/null 2>&1
rm -f -- "${DUMMY_KEY_PATH}"
DUMMY_CA_SHA256="$(python3 -c 'import hashlib,pathlib,sys; print(hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest())' "${DUMMY_CA_PATH}")"

# Starting daemon with --tls BEFORE bdev tls init MUST fail closed without mutating trust store!
set +e
"${BDEV_BIN}" daemon start --tls --state-dir "${LIVE_PROXY_STATE_DIR}" --json \
  >"${EVIDENCE_DIR}/37-tls-before-init.stdout.txt" 2>"${EVIDENCE_DIR}/37-tls-before-init.stderr.json"
tls_pre_rc=$?
set -e
[[ "${tls_pre_rc}" -ne 0 ]] || { echo "error: daemon start --tls unexpectedly succeeded before bdev tls init" >&2; exit 1; }
[[ ! -s "${EVIDENCE_DIR}/37-tls-before-init.stdout.txt" ]] || { echo "error: daemon start --tls polluted stdout on error" >&2; exit 1; }
python3 - "${EVIDENCE_DIR}/37-tls-before-init.stderr.json" <<'PY'
import json, sys
doc = json.load(open(sys.argv[1], encoding="utf-8"))
assert doc["error"]["code"] == "TLS_NOT_INITIALIZED", doc
PY

# Explicit opt-in TLS init, --renew (preserving CA fp), idempotent isolated trust & status!
"${BDEV_BIN}" tls init --state-dir "${LIVE_PROXY_STATE_DIR}" --json >"${EVIDENCE_DIR}/38-tls-init.json" 2>"${EVIDENCE_DIR}/38-tls-init.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/38-tls-init.stderr.txt" ]] || { echo "error: unexpected stderr on tls init" >&2; exit 1; }
check_mode_0700 "${LIVE_PROXY_STATE_DIR}/tls"
check_mode_0600 "${LIVE_PROXY_STATE_DIR}/tls/ca.key.pem"
check_mode_0600 "${LIVE_PROXY_STATE_DIR}/tls/leaf.key.pem"
check_mode_0600 "${LIVE_PROXY_STATE_DIR}/tls/tls-state.json"

"${BDEV_BIN}" tls init --renew --state-dir "${LIVE_PROXY_STATE_DIR}" --json >"${EVIDENCE_DIR}/39-tls-renew.json" 2>"${EVIDENCE_DIR}/39-tls-renew.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/39-tls-renew.stderr.txt" ]] || { echo "error: unexpected stderr on tls init --renew" >&2; exit 1; }
python3 - "${EVIDENCE_DIR}/38-tls-init.json" "${EVIDENCE_DIR}/39-tls-renew.json" <<'PY'
import json, sys
a = json.load(open(sys.argv[1], encoding="utf-8"))
b = json.load(open(sys.argv[2], encoding="utf-8"))
assert a["initialized"] and a["key_modes_safe"] and not a["trusted"], a
assert b["action"] == "renewed_leaf", b
assert b["ca_fingerprint_sha256"] == a["ca_fingerprint_sha256"], "renew must NOT rotate CA"
assert b["leaf_fingerprint_sha256"] != a["leaf_fingerprint_sha256"], "renew must rotate leaf"
PY

"${BDEV_BIN}" tls trust --state-dir "${LIVE_PROXY_STATE_DIR}" --trust-store-dir "${LIVE_TRUST_DIR}" --json >"${EVIDENCE_DIR}/40-tls-trust-1.json" 2>"${EVIDENCE_DIR}/40-tls-trust-1.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/40-tls-trust-1.stderr.txt" ]] || { echo "error: unexpected stderr on tls trust" >&2; exit 1; }
"${BDEV_BIN}" tls trust --state-dir "${LIVE_PROXY_STATE_DIR}" --trust-store-dir "${LIVE_TRUST_DIR}" --json >"${EVIDENCE_DIR}/40-tls-trust-2.json" 2>"${EVIDENCE_DIR}/40-tls-trust-2.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/40-tls-trust-2.stderr.txt" ]] || { echo "error: unexpected stderr on repeat tls trust" >&2; exit 1; }
"${BDEV_BIN}" tls status --state-dir "${LIVE_PROXY_STATE_DIR}" --trust-store-dir "${LIVE_TRUST_DIR}" --json >"${EVIDENCE_DIR}/41-tls-status.json" 2>"${EVIDENCE_DIR}/41-tls-status.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/41-tls-status.stderr.txt" ]] || { echo "error: unexpected stderr on tls status" >&2; exit 1; }
TRUST_BUNDLE_PATH="$(python3 - "${EVIDENCE_DIR}/40-tls-trust-1.json" "${EVIDENCE_DIR}/40-tls-trust-2.json" "${EVIDENCE_DIR}/41-tls-status.json" <<'PY'
import json, sys
t1 = json.load(open(sys.argv[1], encoding="utf-8"))
t2 = json.load(open(sys.argv[2], encoding="utf-8"))
st = json.load(open(sys.argv[3], encoding="utf-8"))
assert t1["trusted"] and t1["action"] == "trusted" and t1["trust_backend"] == "isolated-dir", t1
assert t2["trusted"] and t2["action"] == "already_trusted", t2
assert st["trusted"] and st["initialized"] and st["key_modes_safe"], st
print(t1["trust_bundle_path"])
PY
)"

# Boot live dual-stack HTTP + HTTPS daemon with --tls!
"${BDEV_BIN}" daemon start --tls --state-dir "${LIVE_PROXY_STATE_DIR}" --json >"${EVIDENCE_DIR}/42-live-daemon-start.json" 2>"${EVIDENCE_DIR}/42-live-daemon-start.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/42-live-daemon-start.stderr.txt" ]] || { echo "error: unexpected stderr starting TLS daemon" >&2; exit 1; }
check_mode_0600 "${LIVE_PROXY_STATE_DIR}/control.token"
check_mode_0600 "${LIVE_PROXY_STATE_DIR}/discovery.json"
cp "${LIVE_PROXY_STATE_DIR}/discovery.json" "${EVIDENCE_DIR}/42-live-discovery.json"
python3 "${REPO_ROOT}/scripts/validate-contract.py" ${VALIDATE_FLAGS[@]+"${VALIDATE_FLAGS[@]}"} \
  --payload-only \
  --payload "${EVIDENCE_DIR}/42-live-daemon-start.json" \
  --payload "${EVIDENCE_DIR}/42-live-discovery.json"

LIVE_CTL_SOCK="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["control_socket"])' "${LIVE_PROXY_STATE_DIR}/discovery.json")"
case "${LIVE_CTL_SOCK}" in
  "${LIVE_PROXY_STATE_DIR}/"*) ;;
  /tmp/bdev-*) LIVE_PROXY_FALLBACK_SOCKET_DIR="$(dirname "${LIVE_CTL_SOCK}")" ;;
esac
LIVE_CONTROL_TOKEN="$(tr -d '\r\n' < "${LIVE_PROXY_STATE_DIR}/control.token")"
LIVE_DAEMON_PID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["pid"])' "${LIVE_PROXY_STATE_DIR}/daemon.lock")"

read -r LIVE_HTTP_PORT LIVE_HTTPS_PORT < <(python3 - "${LIVE_CTL_SOCK}" "${LIVE_PROXY_STATE_DIR}/discovery.json" "${LIVE_CONTROL_TOKEN}" <<'PY'
import json, socket, sys
sock_path, disc_path, tok = sys.argv[1:4]
raw_disc = open(disc_path, encoding="utf-8").read()
assert tok not in raw_disc, "control.token leaked into discovery.json!"
disc = json.loads(raw_disc)
assert "proxy" in disc["capabilities"] and "tls" in disc["capabilities"], disc
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
    s.settimeout(5.0)
    s.connect(sock_path)
    s.sendall(b"GET /v1/health HTTP/1.1\r\nHost: bdev.localhost\r\nConnection: close\r\n\r\n")
    chunks = []
    while True:
        d = s.recv(65536)
        if not d: break
        chunks.append(d)
body = b"".join(chunks).partition(b"\r\n\r\n")[2].decode("utf-8")
h = json.loads(body)
assert h["ready"] and h["tls_enabled"] and h["http_port"] > 0 and h["https_port"] > 0, h
assert disc["ui_url"] == f"https://bdev.localhost:{h['https_port']}", (disc, h)
print(h["http_port"], h["https_port"])
PY
)

# Write real Node.js IPv4 (HTTP + SSE + WS + redirect/cookie) and IPv6 upstream fixtures!
LIVE_UP_V4_JS="${SCRATCH_DIR}/live-upstream-v4.js"
LIVE_UP_V6_JS="${SCRATCH_DIR}/live-upstream-v6.js"
cat > "${LIVE_UP_V4_JS}" <<'EOF'
const crypto = require("crypto");
const http = require("http");
const port = Number(process.env.PORT);
const server = http.createServer((req, res) => {
  if (req.url === "/sse") {
    res.writeHead(200, { "Content-Type": "text/event-stream", "Cache-Control": "no-cache" });
    res.write("data: sse-event-1\n\n");
    setTimeout(() => {
      res.write("data: sse-event-2\n\n");
      res.end();
    }, 40);
    return;
  }
  if (req.url && req.url.startsWith("/auth")) {
    res.writeHead(302, {
      "Location": `http://127.0.0.1:${port}/cb?secret=CANARY_E2E_REDIR_777`,
      "Set-Cookie": [
        "leak=bad; Domain=bdev.localhost; Path=/",
        "good=ok; Path=/"
      ]
    });
    res.end();
    return;
  }
  const body = JSON.stringify({
    family: "ipv4",
    path: req.url,
    headers: req.headers,
  });
  res.writeHead(200, { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(body) });
  res.end(body);
});
server.on("upgrade", (req, socket) => {
  const key = req.headers["sec-websocket-key"] || "";
  const accept = crypto.createHash("sha1").update(key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest("base64");
  socket.write(
    "HTTP/1.1 101 Switching Protocols\r\n" +
    "Upgrade: websocket\r\n" +
    "Connection: Upgrade\r\n" +
    `Sec-WebSocket-Accept: ${accept}\r\n\r\n`
  );
  socket.on("data", (buf) => {
    if (buf.length < 6) return;
    const masked = (buf[1] & 0x80) !== 0;
    const len = buf[1] & 0x7f;
    let off = 2;
    let payload;
    if (masked) {
      const mask = buf.subarray(off, off + 4);
      off += 4;
      payload = Buffer.alloc(len);
      for (let i = 0; i < len; i++) payload[i] = buf[off + i] ^ mask[i % 4];
    } else {
      payload = buf.subarray(off, off + len);
    }
    const reply = Buffer.from("ws-pong:" + payload.toString("utf8"), "utf8");
    const frame = Buffer.alloc(2 + reply.length);
    frame[0] = 0x81;
    frame[1] = reply.length;
    reply.copy(frame, 2);
    socket.write(frame);
  });
  socket.on("end", () => socket.end());
});
server.listen(port, "127.0.0.1", () => {
  console.log("LIVE_V4_BOOT_OK");
  console.log("LEAK_CHECK=" + (process.env.BDEV_LAUNCH_NONCE || ""));
});
EOF

cat > "${LIVE_UP_V6_JS}" <<'EOF'
const http = require("http");
const port = Number(process.env.PORT);
const server = http.createServer((req, res) => {
  const body = JSON.stringify({ family: "ipv6", path: req.url, host: req.headers.host });
  res.writeHead(200, { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(body) });
  res.end(body);
});
server.listen({ host: "::1", port, ipv6Only: true }, () => {
  console.log("LIVE_V6_BOOT_OK");
});
EOF

# Launch BOTH IPv4 and IPv6 services through live `bdev run`!
"${BDEV_BIN}" run --cwd "${LIVE_REPO_V4}" --name default --adapter custom --ready-path / --ready-timeout-ms 10000 \
  --state-dir "${LIVE_PROXY_STATE_DIR}" --json -- node "${LIVE_UP_V4_JS}" \
  >"${EVIDENCE_DIR}/43-live-run-v4.json" 2>"${EVIDENCE_DIR}/43-live-run-v4.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/43-live-run-v4.stderr.txt" ]] || { echo "error: unexpected stderr on live bdev run v4" >&2; exit 1; }

"${BDEV_BIN}" run --cwd "${LIVE_REPO_V6}" --name default --adapter custom --ready-path / --ready-timeout-ms 10000 \
  --state-dir "${LIVE_PROXY_STATE_DIR}" --json -- node "${LIVE_UP_V6_JS}" \
  >"${EVIDENCE_DIR}/44-live-run-v6.json" 2>"${EVIDENCE_DIR}/44-live-run-v6.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/44-live-run-v6.stderr.txt" ]] || { echo "error: unexpected stderr on live bdev run v6" >&2; exit 1; }

python3 "${REPO_ROOT}/scripts/validate-contract.py" ${VALIDATE_FLAGS[@]+"${VALIDATE_FLAGS[@]}"} \
  --payload-only \
  --payload "${EVIDENCE_DIR}/43-live-run-v4.json" \
  --payload "${EVIDENCE_DIR}/44-live-run-v6.json"

read -r V4_PREVIEW_ID V4_HOST V4_PID < <(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); assert d["ready"] and d["state"]=="ready"; print(d["preview_id"], d["host"], d["process"]["pid"])' "${EVIDENCE_DIR}/43-live-run-v4.json")
read -r V6_PREVIEW_ID V6_HOST V6_PID < <(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); assert d["ready"] and d["state"]=="ready"; print(d["preview_id"], d["host"], d["process"]["pid"])' "${EVIDENCE_DIR}/44-live-run-v6.json")

# Real HTTP, SSE, WS, strict TLS 1.3 HTTPS (`curl --cacert` + Node), strict TLS 1.3 WSS, IPv6 upstream,
# preview Set-Cookie stripping, AND HTTP control-plane CSRF/Host/Origin negative + positive checks!
curl -sS --fail --cacert "${TRUST_BUNDLE_PATH}" \
  --resolve "${V4_HOST}:${LIVE_HTTPS_PORT}:127.0.0.1" \
  -H "x-bdev-preview-id: curl-spoof" \
  "https://${V4_HOST}:${LIVE_HTTPS_PORT}/curl-tls" >"${EVIDENCE_DIR}/45-curl-https-strict.json"

node - "${LIVE_HTTP_PORT}" "${LIVE_HTTPS_PORT}" "${V4_HOST}" "${V4_PREVIEW_ID}" "${V6_HOST}" "${V6_PREVIEW_ID}" "${TRUST_BUNDLE_PATH}" "${LIVE_CONTROL_TOKEN}" "${LIVE_REPO_V4}" >"${EVIDENCE_DIR}/46-live-proxy-matrix.txt" <<'NODE'
const assert = require("assert");
const crypto = require("crypto");
const fs = require("fs");
const net = require("net");
const tls = require("tls");

const [
  httpPortStr, httpsPortStr, v4Host, v4Prev, v6Host, v6Prev,
  caFile, ctrlTok, repoV4
] = process.argv.slice(2);
const httpPort = Number(httpPortStr);
const httpsPort = Number(httpsPortStr);
const caPem = fs.readFileSync(caFile);

function rawHttp(port, rawReq) {
  return new Promise((resolve, reject) => {
    const s = net.connect(port, "127.0.0.1", () => s.write(rawReq));
    const chunks = [];
    s.on("data", (c) => chunks.push(c));
    s.on("end", () => resolve(Buffer.concat(chunks).toString("utf8")));
    s.on("error", reject);
  });
}

function wsRoundTrip(useTls, port, host, payloadText) {
  return new Promise((resolve, reject) => {
    const wsKey = crypto.randomBytes(16).toString("base64");
    const opts = useTls
      ? { host: "127.0.0.1", port, servername: host, ca: caPem, minVersion: "TLSv1.3", rejectUnauthorized: true }
      : { host: "127.0.0.1", port };
    const s = useTls ? tls.connect(opts, onConn) : net.connect(opts, onConn);
    let buf = Buffer.alloc(0);
    let upgraded = false;
    let proto = "plain";
    function onConn() {
      if (useTls) {
        proto = s.getProtocol();
        if (proto !== "TLSv1.3") return reject(new Error("expected TLSv1.3, got " + proto));
      }
      s.write(
        `GET /ws HTTP/1.1\r\nHost: ${host}:${port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: ${wsKey}\r\nSec-WebSocket-Version: 13\r\n\r\n`
      );
    }
    s.on("data", (chunk) => {
      buf = Buffer.concat([buf, chunk]);
      if (!upgraded) {
        const idx = buf.indexOf("\r\n\r\n");
        if (idx === -1) return;
        const head = buf.subarray(0, idx).toString("utf8");
        if (!head.startsWith("HTTP/1.1 101 ")) return reject(new Error("bad ws upgrade: " + head));
        upgraded = true;
        buf = buf.subarray(idx + 4);
        const msg = Buffer.from(payloadText, "utf8");
        const mask = crypto.randomBytes(4);
        const frame = Buffer.alloc(6 + msg.length);
        frame[0] = 0x81;
        frame[1] = 0x80 | msg.length;
        mask.copy(frame, 2);
        for (let i = 0; i < msg.length; i++) frame[6 + i] = msg[i] ^ mask[i % 4];
        s.write(frame);
      }
      if (upgraded && buf.length >= 2) {
        const len = buf[1] & 0x7f;
        if (buf.length >= 2 + len) {
          const text = buf.subarray(2, 2 + len).toString("utf8");
          s.end();
          s.destroy();
          resolve({ proto, text });
        }
      }
    });
    s.on("error", reject);
  });
}

(async () => {
  // 1. HTTP preview -> IPv4 upstream + spoof stripping + authoritative x-bdev-* + 96-bit request-id
  const r1 = await rawHttp(
    httpPort,
    `GET /echo HTTP/1.1\r\nHost: ${v4Host}:${httpPort}\r\nx-bdev-preview-id: evil\r\nX-Bdev-Request-Id: forged\r\nConnection: close\r\n\r\n`
  );
  assert(r1.startsWith("HTTP/1.1 200 OK\r\n"), r1);
  const body1 = JSON.parse(r1.split("\r\n\r\n")[1]);
  assert.strictEqual(body1.family, "ipv4");
  assert.strictEqual(body1.headers["x-bdev-contract"], "blood-localhost/v1");
  assert.strictEqual(body1.headers["x-bdev-preview-id"], v4Prev);
  assert(/^req_[0-9a-f]{24}_[0-9]+$/.test(body1.headers["x-bdev-request-id"]), body1.headers["x-bdev-request-id"]);
  assert(/^00-[0-9a-f]{32}-[0-9a-f]{16}-0[01]$/.test(body1.headers["traceparent"]), body1.headers["traceparent"]);
  assert(!("x-bdev-launch-nonce" in body1.headers), "launch nonce leaked");

  // 2. HTTP preview -> IPv6 upstream
  const rV6 = await rawHttp(httpPort, `GET /v6 HTTP/1.1\r\nHost: ${v6Host}:${httpPort}\r\nConnection: close\r\n\r\n`);
  assert(rV6.startsWith("HTTP/1.1 200 OK\r\n"), rV6);
  assert.strictEqual(JSON.parse(rV6.split("\r\n\r\n")[1]).family, "ipv6");

  // 3. SSE streaming
  const rSse = await rawHttp(httpPort, `GET /sse HTTP/1.1\r\nHost: ${v4Host}:${httpPort}\r\nConnection: close\r\n\r\n`);
  assert(rSse.includes("text/event-stream") && rSse.includes("data: sse-event-1") && rSse.includes("data: sse-event-2"), rSse);

  // 4. Plain WS + Strict TLS 1.3 WSS
  const wsRes = await wsRoundTrip(false, httpPort, v4Host, "hello-ws");
  assert.strictEqual(wsRes.text, "ws-pong:hello-ws");
  const wssRes = await wsRoundTrip(true, httpsPort, v4Host, "hello-wss");
  assert.strictEqual(wssRes.proto, "TLSv1.3");
  assert.strictEqual(wssRes.text, "ws-pong:hello-wss");

  // 5. Preview Set-Cookie Domain=bdev.localhost stripping + redirect telemetry trigger
  const rAuth = await rawHttp(httpPort, `GET /auth HTTP/1.1\r\nHost: ${v4Host}:${httpPort}\r\nConnection: close\r\n\r\n`);
  assert(rAuth.startsWith("HTTP/1.1 302 Found\r\n"), rAuth);
  assert(!rAuth.includes("leak=bad") && rAuth.includes("good=ok"), rAuth);

  // 6. Authenticated HTTP control plane negative + positive matrix
  const hCtrl = await rawHttp(httpPort, `GET /v1/health HTTP/1.1\r\nHost: bdev.localhost:${httpPort}\r\nConnection: close\r\n\r\n`);
  assert(hCtrl.startsWith("HTTP/1.1 200 OK\r\n") && !hCtrl.includes("Access-Control-Allow-Origin"), hCtrl);
  const tokHttp = await rawHttp(httpPort, `GET /v1/control/token HTTP/1.1\r\nHost: bdev.localhost:${httpPort}\r\nConnection: close\r\n\r\n`);
  assert(tokHttp.startsWith("HTTP/1.1 403 Forbidden\r\n"), tokHttp);
  const regBody = JSON.stringify({ path: repoV4 });
  const bl = Buffer.byteLength(regBody);
  for (const [label, reqStr] of [
    ["dns-rebind", `POST /v1/worktrees/register HTTP/1.1\r\nHost: evil.com\r\nOrigin: http://bdev.localhost:${httpPort}\r\nX-Bdev-Control-Token: ${ctrlTok}\r\nContent-Length: ${bl}\r\nConnection: close\r\n\r\n${regBody}`],
    ["missing-origin", `POST /v1/worktrees/register HTTP/1.1\r\nHost: bdev.localhost:${httpPort}\r\nX-Bdev-Control-Token: ${ctrlTok}\r\nContent-Length: ${bl}\r\nConnection: close\r\n\r\n${regBody}`],
    ["preview-origin", `POST /v1/worktrees/register HTTP/1.1\r\nHost: bdev.localhost:${httpPort}\r\nOrigin: http://${v4Host}:${httpPort}\r\nSec-Fetch-Site: same-site\r\nX-Bdev-Control-Token: ${ctrlTok}\r\nContent-Length: ${bl}\r\nConnection: close\r\n\r\n${regBody}`],
    ["no-token", `POST /v1/worktrees/register HTTP/1.1\r\nHost: bdev.localhost:${httpPort}\r\nOrigin: http://bdev.localhost:${httpPort}\r\nSec-Fetch-Site: same-site\r\nContent-Length: ${bl}\r\nConnection: close\r\n\r\n${regBody}`],
    ["cookie-only", `POST /v1/worktrees/register HTTP/1.1\r\nHost: bdev.localhost:${httpPort}\r\nOrigin: http://bdev.localhost:${httpPort}\r\nCookie: bdev_control_token=${ctrlTok}\r\nContent-Length: ${bl}\r\nConnection: close\r\n\r\n${regBody}`],
  ]) {
    const resp = await rawHttp(httpPort, reqStr);
    assert(!resp.startsWith("HTTP/1.1 200"), `expected reject for ${label}, got: ${resp}`);
  }
  const okPost = await rawHttp(
    httpPort,
    `POST /v1/worktrees/register HTTP/1.1\r\nHost: bdev.localhost:${httpPort}\r\nOrigin: http://bdev.localhost:${httpPort}\r\nX-Bdev-Control-Token: ${ctrlTok}\r\nContent-Type: application/json\r\nContent-Length: ${bl}\r\nConnection: close\r\n\r\n${regBody}`
  );
  assert(okPost.startsWith("HTTP/1.1 200 OK\r\n") && okPost.includes(v4Prev), okPost);
  console.log("LIVE_PROXY_MATRIX_OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
NODE

# Live `bdev logs` (redacted, monotonic cursor) & `bdev inspect` (secret-free diagnostics)!
"${BDEV_BIN}" logs "${V4_PREVIEW_ID}" --cursor 0 --limit 50 --state-dir "${LIVE_PROXY_STATE_DIR}" --json \
  >"${EVIDENCE_DIR}/47-live-logs.json" 2>"${EVIDENCE_DIR}/47-live-logs.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/47-live-logs.stderr.txt" ]] || { echo "error: unexpected stderr on bdev logs" >&2; exit 1; }

"${BDEV_BIN}" inspect "${V4_PREVIEW_ID}" --state-dir "${LIVE_PROXY_STATE_DIR}" --json \
  >"${EVIDENCE_DIR}/48-live-inspect.json" 2>"${EVIDENCE_DIR}/48-live-inspect.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/48-live-inspect.stderr.txt" ]] || { echo "error: unexpected stderr on bdev inspect" >&2; exit 1; }

python3 - "${EVIDENCE_DIR}/47-live-logs.json" "${EVIDENCE_DIR}/48-live-inspect.json" "${LIVE_CONTROL_TOKEN}" "${EVIDENCE_DIR}/45-curl-https-strict.json" <<'PY'
import json, sys
logs = json.load(open(sys.argv[1], encoding="utf-8"))
insp = json.load(open(sys.argv[2], encoding="utf-8"))
tok = sys.argv[3]
curl_echo = json.load(open(sys.argv[4], encoding="utf-8"))
assert curl_echo["headers"]["x-bdev-preview-id"] == insp["service"]["preview_id"], curl_echo
assert "curl-spoof" not in json.dumps(curl_echo), curl_echo

joined_logs = "\n".join(logs["lines"])
assert "LIVE_V4_BOOT_OK" in joined_logs, logs
assert "[REDACTED:NONCE]" in joined_logs, f"expected launch nonce redaction in logs: {logs}"
assert int(logs["next_cursor"]) > 0, logs

assert insp["endpoint"]["family"] == "ipv4", insp
codes = {d["code"] for d in insp["diagnostics"]}
for expected in ("HARDCODED_LOCALHOST_ENDPOINT", "HARDCODED_CALLBACK_URL", "UPSTREAM_REDIRECT_ESCAPE", "PARENT_DOMAIN_COOKIE_STRIPPED"):
    assert expected in codes, f"missing diagnostic {expected}: {codes}"
combined = open(sys.argv[1], encoding="utf-8").read() + "\n" + open(sys.argv[2], encoding="utf-8").read()
for forbidden in ("CANARY_E2E_ENV_SECRET_999", "CANARY_E2E_LOCAL_SECRET_888", "CANARY_E2E_REDIR_777", "localhost:9999", tok, "launch_nonce", "writer_nonce"):
    assert forbidden not in combined, f"secret leaked into logs/inspect: {forbidden}"
PY

# Isolated trust-store `bdev tls untrust` (idempotent!) -> dummy CA preserved & strict TLS clients FAIL!
"${BDEV_BIN}" tls untrust --state-dir "${LIVE_PROXY_STATE_DIR}" --trust-store-dir "${LIVE_TRUST_DIR}" --json >"${EVIDENCE_DIR}/49-tls-untrust-1.json" 2>"${EVIDENCE_DIR}/49-tls-untrust-1.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/49-tls-untrust-1.stderr.txt" ]] || { echo "error: unexpected stderr on tls untrust" >&2; exit 1; }
"${BDEV_BIN}" tls untrust --state-dir "${LIVE_PROXY_STATE_DIR}" --trust-store-dir "${LIVE_TRUST_DIR}" --json >"${EVIDENCE_DIR}/49-tls-untrust-2.json" 2>"${EVIDENCE_DIR}/49-tls-untrust-2.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/49-tls-untrust-2.stderr.txt" ]] || { echo "error: unexpected stderr on repeat tls untrust" >&2; exit 1; }

DUMMY_CA_SHA256_AFTER="$(python3 -c 'import hashlib,pathlib,sys; print(hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest())' "${DUMMY_CA_PATH}")"
[[ "${DUMMY_CA_SHA256_AFTER}" == "${DUMMY_CA_SHA256}" ]] || { echo "error: tls untrust modified or deleted unrelated dummy CA!" >&2; exit 1; }

set +e
curl -sS --fail --cacert "${TRUST_BUNDLE_PATH}" \
  --resolve "${V4_HOST}:${LIVE_HTTPS_PORT}:127.0.0.1" \
  "https://${V4_HOST}:${LIVE_HTTPS_PORT}/after-untrust" \
  >"${EVIDENCE_DIR}/49-curl-after-untrust.stdout.txt" \
  2>"${EVIDENCE_DIR}/49-curl-after-untrust.stderr.txt"
curl_after_untrust_rc=$?
set -e
# Exit code 60 == CURLE_PEER_FAILED_VERIFICATION (proves strict cert verification failure, never ECONNREFUSED/generic!).
[[ "${curl_after_untrust_rc}" -eq 60 ]] || {
  echo "error: expected curl exit code 60 (CURLE_PEER_FAILED_VERIFICATION) after tls untrust, got ${curl_after_untrust_rc}: $(cat "${EVIDENCE_DIR}/49-curl-after-untrust.stderr.txt")" >&2
  exit 1
}

# Also verify exact Node.js TLS 1.3 certificate-verification error code against the untrusted bundle!
node - "${V4_HOST}" "${LIVE_HTTPS_PORT}" "${TRUST_BUNDLE_PATH}" >"${EVIDENCE_DIR}/49-node-after-untrust.txt" <<'NODE'
const fs = require("fs");
const tls = require("tls");
const [host, port, caFile] = process.argv.slice(2);
const allowedCodes = new Set([
  "UNABLE_TO_VERIFY_LEAF_SIGNATURE",
  "SELF_SIGNED_CERT_IN_CHAIN",
  "DEPTH_ZERO_SELF_SIGNED_CERT",
  "CERT_UNTRUSTED",
]);
const sock = tls.connect(
  { host: "127.0.0.1", port: Number(port), servername: host, ca: fs.readFileSync(caFile), minVersion: "TLSv1.3", rejectUnauthorized: true },
  () => {
    console.error("error: strict Node TLS 1.3 unexpectedly succeeded after tls untrust");
    sock.destroy();
    process.exit(1);
  }
);
sock.on("error", (err) => {
  const code = err.code || "";
  if (!allowedCodes.has(code)) {
    console.error(`error: expected TLS cert-verification error code, got ${code}: ${err}`);
    process.exit(1);
  }
  console.log(`NODE_TLS_UNTRUST_CERT_REJECTED=${code}`);
  process.exit(0);
});
NODE

# Positive control right after untrust failure: hit the EXACT SAME live HTTPS listener trusting
# <state_dir>/tls/ca.pem directly -> MUST return 200 OK!
curl -sS --fail --cacert "${LIVE_PROXY_STATE_DIR}/tls/ca.pem" \
  --resolve "${V4_HOST}:${LIVE_HTTPS_PORT}:127.0.0.1" \
  "https://${V4_HOST}:${LIVE_HTTPS_PORT}/after-untrust-positive-control" \
  >"${EVIDENCE_DIR}/49-curl-positive-control.json"
python3 - "${EVIDENCE_DIR}/49-curl-positive-control.json" <<'PY'
import json, sys
data = json.load(open(sys.argv[1], encoding="utf-8"))
assert data["path"] == "/after-untrust-positive-control", data
PY

# Live `bdev stop` -> `bdev start` -> `bdev stop` -> `bdev remove` -> 410 WORKTREE_REMOVED -> `bdev daemon stop` -> zero orphans!
"${BDEV_BIN}" stop "${V4_PREVIEW_ID}" --state-dir "${LIVE_PROXY_STATE_DIR}" --json >"${EVIDENCE_DIR}/50-live-stop.json" 2>"${EVIDENCE_DIR}/50-live-stop.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/50-live-stop.stderr.txt" ]] || { echo "error: unexpected stderr on bdev stop" >&2; exit 1; }
"${BDEV_BIN}" start "${V4_PREVIEW_ID}" --state-dir "${LIVE_PROXY_STATE_DIR}" --json >"${EVIDENCE_DIR}/51-live-start.json" 2>"${EVIDENCE_DIR}/51-live-start.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/51-live-start.stderr.txt" ]] || { echo "error: unexpected stderr on bdev start" >&2; exit 1; }
V4_RESTARTED_PID="$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); assert d["ready"] and d["state"]=="ready"; print(d["process"]["pid"])' "${EVIDENCE_DIR}/51-live-start.json")"
"${BDEV_BIN}" stop "${V4_PREVIEW_ID}" --state-dir "${LIVE_PROXY_STATE_DIR}" --json >"${EVIDENCE_DIR}/52-live-stop-2.json" 2>"${EVIDENCE_DIR}/52-live-stop-2.stderr.txt"
"${BDEV_BIN}" remove "${V4_PREVIEW_ID}" --state-dir "${LIVE_PROXY_STATE_DIR}" --json >"${EVIDENCE_DIR}/53-live-remove.json" 2>"${EVIDENCE_DIR}/53-live-remove.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/53-live-remove.stderr.txt" ]] || { echo "error: unexpected stderr on bdev remove" >&2; exit 1; }

python3 - "${LIVE_HTTP_PORT}" "${V4_HOST}" <<'PY'
import socket, sys
port, host = int(sys.argv[1]), sys.argv[2]
with socket.create_connection(("127.0.0.1", port), timeout=5.0) as s:
    s.sendall(f"GET / HTTP/1.1\r\nHost: {host}:{port}\r\nConnection: close\r\n\r\n".encode())
    chunks = []
    while True:
        d = s.recv(4096)
        if not d: break
        chunks.append(d)
resp = b"".join(chunks).decode("utf-8", errors="replace")
assert resp.startswith("HTTP/1.1 410 Gone\r\n") and "WORKTREE_REMOVED" in resp, resp
PY

"${BDEV_BIN}" daemon stop --state-dir "${LIVE_PROXY_STATE_DIR}" --json >"${EVIDENCE_DIR}/54-live-daemon-stop.json" 2>"${EVIDENCE_DIR}/54-live-daemon-stop.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/54-live-daemon-stop.stderr.txt" ]] || { echo "error: unexpected stderr on live daemon stop" >&2; exit 1; }
[[ ! -e "${LIVE_PROXY_STATE_DIR}/control.token" ]] || { echo "error: control.token survived graceful daemon stop" >&2; exit 1; }
[[ ! -e "${LIVE_PROXY_STATE_DIR}/discovery.json" ]] || { echo "error: discovery.json survived graceful daemon stop" >&2; exit 1; }

# Verify ZERO orphan processes survived graceful daemon shutdown!
python3 - "${LIVE_DAEMON_PID}" "${V4_PID}" "${V4_RESTARTED_PID}" "${V6_PID}" <<'PY'
import os, sys, time
pids = [int(p) for p in sys.argv[1:] if p]
deadline = time.monotonic() + 5.0
while time.monotonic() < deadline:
    alive = []
    for p in pids:
        try:
            os.kill(p, 0)
            alive.append(p)
        except ProcessLookupError:
            pass
    if not alive:
        sys.exit(0)
    time.sleep(0.05)
print(f"error: orphan processes survived daemon stop: {alive}", file=sys.stderr)
sys.exit(1)
PY

record_scenario "drive-12-live-proxy-tls-diag-cli" "bdev tls init/renew/trust/untrust (curl 60 + Node cert code + direct ca.pem positive control) + daemon start --tls + bdev run/logs/inspect/stop/start/remove + HTTP/SSE/WS/HTTPS/WSS + IPv4/IPv6 + CSRF negative/positive + zero orphans" 0 "passed" \
  "37-tls-before-init.stderr.json" "38-tls-init.json" "39-tls-renew.json" "40-tls-trust-1.json" "41-tls-status.json" "42-live-daemon-start.json" "42-live-discovery.json" "43-live-run-v4.json" "44-live-run-v6.json" "45-curl-https-strict.json" "46-live-proxy-matrix.txt" "47-live-logs.json" "48-live-inspect.json" "49-tls-untrust-1.json" "49-node-after-untrust.txt" "49-curl-positive-control.json" "50-live-stop.json" "51-live-start.json" "53-live-remove.json" "54-live-daemon-stop.json"

echo "==> [drive 13/13] Live daemon SIGKILL restart -> automatic adopted-process proxy traffic restoration with exact surviving PID & process_run_id"
ADOPT_REPO="${SCRATCH_DIR}/repo-adopt-restart"
mkdir -p "${ADOPT_REPO}"
git -C "${ADOPT_REPO}" init -q -b feat/adopt-live
git -C "${ADOPT_REPO}" config user.name "Blood Test"
git -C "${ADOPT_REPO}" config user.email "test@example.invalid"
printf 'adopt live\n' > "${ADOPT_REPO}/README.md"
git -C "${ADOPT_REPO}" add README.md
git -C "${ADOPT_REPO}" commit -q -m "initial"

cat > "${SCRATCH_DIR}/adopt_pid_server.py" <<'PY'
import http.server, json, os, socketserver
port = int(os.environ["PORT"])
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({
            "pid": os.getpid(),
            "prun": self.headers.get("x-bdev-process-run-id", ""),
            "path": self.path,
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *a):
        pass
class S(socketserver.TCPServer):
    allow_reuse_address = True
with S(("127.0.0.1", port), H) as srv:
    srv.serve_forever()
PY

"${BDEV_BIN}" daemon start --state-dir "${ADOPT_STATE_DIR}" --json >"${EVIDENCE_DIR}/55-adopt-daemon1-start.json" 2>"${EVIDENCE_DIR}/55-adopt-daemon1-start.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/55-adopt-daemon1-start.stderr.txt" ]] || { echo "error: unexpected stderr starting adopt daemon1" >&2; exit 1; }
ADOPT_CTL_SOCK="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["control_socket"])' "${ADOPT_STATE_DIR}/discovery.json")"
case "${ADOPT_CTL_SOCK}" in
  "${ADOPT_STATE_DIR}/"*) ;;
  /tmp/bdev-*) ADOPT_FALLBACK_SOCKET_DIR="$(dirname "${ADOPT_CTL_SOCK}")" ;;
esac
ADOPT_DAEMON1_PID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["pid"])' "${ADOPT_STATE_DIR}/daemon.lock")"

"${BDEV_BIN}" run --cwd "${ADOPT_REPO}" --adapter custom --ready-path / --ready-timeout-ms 10000 --state-dir "${ADOPT_STATE_DIR}" --json -- \
  python3 -u "${SCRATCH_DIR}/adopt_pid_server.py" >"${EVIDENCE_DIR}/56-adopt-run.json" 2>"${EVIDENCE_DIR}/56-adopt-run.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/56-adopt-run.stderr.txt" ]] || { echo "error: unexpected stderr on adopt bdev run" >&2; exit 1; }
ADOPT_PREVIEW_ID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["preview_id"])' "${EVIDENCE_DIR}/56-adopt-run.json")"
ADOPT_HOST="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["host"])' "${EVIDENCE_DIR}/56-adopt-run.json")"
ADOPT_CHILD_PID="$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); assert d["ready"]; print(d["process"]["pid"])' "${EVIDENCE_DIR}/56-adopt-run.json")"
ADOPT_PRUN="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["process_run_id"])' "${EVIDENCE_DIR}/56-adopt-run.json")"

# Forcefully kill Daemon #1 (SIGKILL) leaving the supervised child running untouched!
kill -9 "${ADOPT_DAEMON1_PID}"
python3 - "${ADOPT_DAEMON1_PID}" "${ADOPT_CHILD_PID}" <<'PY'
import os, sys, time
d1, child = int(sys.argv[1]), int(sys.argv[2])
deadline = time.monotonic() + 5.0
while time.monotonic() < deadline:
    try:
        os.kill(d1, 0)
        time.sleep(0.02)
    except ProcessLookupError:
        break
else:
    raise SystemExit("daemon1 did not exit after SIGKILL")
os.kill(child, 0)  # surviving child MUST still be alive!
PY

# Boot fresh Daemon #2 on the EXACT SAME --state-dir!
"${BDEV_BIN}" daemon start --state-dir "${ADOPT_STATE_DIR}" --json >"${EVIDENCE_DIR}/57-adopt-daemon2-start.json" 2>"${EVIDENCE_DIR}/57-adopt-daemon2-start.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/57-adopt-daemon2-start.stderr.txt" ]] || { echo "error: unexpected stderr starting adopt daemon2" >&2; exit 1; }
ADOPT_DAEMON2_PID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["pid"])' "${ADOPT_STATE_DIR}/daemon.lock")"
ADOPT_DAEMON2_CTL_SOCK="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["control_socket"])' "${ADOPT_STATE_DIR}/discovery.json")"
ADOPT_DAEMON2_HTTP_PORT="$(python3 - "${ADOPT_DAEMON2_CTL_SOCK}" <<'PY'
import json, socket, sys
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
    s.settimeout(5.0)
    s.connect(sys.argv[1])
    s.sendall(b"GET /v1/health HTTP/1.1\r\nHost: bdev.localhost\r\nConnection: close\r\n\r\n")
    chunks = []
    while True:
        d = s.recv(65536)
        if not d: break
        chunks.append(d)
h = json.loads(b"".join(chunks).partition(b"\r\n\r\n")[2].decode("utf-8"))
assert h["ready"] and h["http_port"] > 0, h
print(h["http_port"])
PY
)"

# Wait for automatic adoption verification WITHOUT calling any manual helper!
python3 - "${BDEV_BIN}" "${ADOPT_STATE_DIR}" "${ADOPT_PREVIEW_ID}" "${ADOPT_CHILD_PID}" "${ADOPT_PRUN}" "${EVIDENCE_DIR}/58-adopt-daemon2-status.json" <<'PY'
import json, subprocess, sys, time
bdev_bin, state_dir, preview_id, exp_pid, exp_prun, out_path = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4]), sys.argv[5], sys.argv[6]
deadline = time.monotonic() + 10.0
last = None
while time.monotonic() < deadline:
    proc = subprocess.run([bdev_bin, "status", "--state-dir", state_dir, "--json"], capture_output=True, text=True, check=True)
    data = json.loads(proc.stdout)
    last = data
    for svc in data.get("services", []):
        if svc["preview_id"] == preview_id and svc["ready"] and svc["state"] == "ready":
            assert svc["process"]["pid"] == exp_pid, f"PID changed! expected {exp_pid}, got {svc}"
            assert svc["process_run_id"] == exp_prun, f"process_run_id changed! expected {exp_prun}, got {svc}"
            open(out_path, "w", encoding="utf-8").write(proc.stdout)
            sys.exit(0)
    time.sleep(0.05)
raise SystemExit(f"adopted service never became automatically ready: {last}")
PY

# Send live HTTP request through Daemon #2's proxy -> assert 200 OK from EXACT SAME surviving PID & process_run_id!
curl -sS --fail --resolve "${ADOPT_HOST}:${ADOPT_DAEMON2_HTTP_PORT}:127.0.0.1" \
  "http://${ADOPT_HOST}:${ADOPT_DAEMON2_HTTP_PORT}/after-sigkill-adopt" \
  >"${EVIDENCE_DIR}/59-adopt-proxy-response.json"
python3 - "${EVIDENCE_DIR}/59-adopt-proxy-response.json" "${ADOPT_CHILD_PID}" "${ADOPT_PRUN}" <<'PY'
import json, sys
resp = json.load(open(sys.argv[1], encoding="utf-8"))
assert resp["pid"] == int(sys.argv[2]), f"expected surviving PID {sys.argv[2]}, got {resp}"
assert resp["prun"] == sys.argv[3], f"expected surviving process_run_id {sys.argv[3]}, got {resp}"
assert resp["path"] == "/after-sigkill-adopt", resp
PY

"${BDEV_BIN}" daemon stop --state-dir "${ADOPT_STATE_DIR}" --json >"${EVIDENCE_DIR}/60-adopt-daemon2-stop.json" 2>"${EVIDENCE_DIR}/60-adopt-daemon2-stop.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/60-adopt-daemon2-stop.stderr.txt" ]] || { echo "error: unexpected stderr stopping adopt daemon2" >&2; exit 1; }
python3 - "${ADOPT_DAEMON2_PID}" "${ADOPT_CHILD_PID}" <<'PY'
import os, sys, time
pids = [int(p) for p in sys.argv[1:]]
deadline = time.monotonic() + 5.0
while time.monotonic() < deadline:
    alive = []
    for p in pids:
        try:
            os.kill(p, 0)
            alive.append(p)
        except ProcessLookupError:
            pass
    if not alive:
        sys.exit(0)
    time.sleep(0.05)
raise SystemExit(f"orphan processes survived adopt daemon2 stop: {alive}")
PY

record_scenario "drive-13-live-adopted-restart-proxy" "SIGKILL daemon #1 leaving supervised child alive -> start daemon #2 -> automatic adoption verification -> live proxy 200 OK from exact surviving PID and process_run_id -> zero orphans" 0 "passed" \
  "55-adopt-daemon1-start.json" "56-adopt-run.json" "57-adopt-daemon2-start.json" "58-adopt-daemon2-status.json" "59-adopt-proxy-response.json" "60-adopt-daemon2-stop.json"

echo "==> [drive 14/14] Live sleep/wake, single-flight coalescing, post-commit 502, HMR WS soak, blockers, RSS drop, and unknown-RSS uncertainty"
mkdir -p "${SLEEP_WAKE_STATE_DIR}"
chmod 700 "${SLEEP_WAKE_STATE_DIR}"

SW_REPO_VITE="${SCRATCH_DIR}/repos/sw-vite"
SW_REPO_NEXT="${SCRATCH_DIR}/repos/sw-next"
SW_REPO_WRITE="${SCRATCH_DIR}/repos/sw-write"
SW_REPO_MEM="${SCRATCH_DIR}/repos/sw-mem"
SW_REPO_WORKER="${SCRATCH_DIR}/repos/sw-worker"
for sw_repo in "${SW_REPO_VITE}" "${SW_REPO_NEXT}" "${SW_REPO_WRITE}" "${SW_REPO_MEM}" "${SW_REPO_WORKER}"; do
  mkdir -p "${sw_repo}"
  git init -q -b main "${sw_repo}"
  git -C "${sw_repo}" config user.email "e2e-sw@blood-localhost.invalid"
  git -C "${sw_repo}" config user.name "E2E Sleep Wake"
  printf 'ok\n' >"${sw_repo}/README.md"
  git -C "${sw_repo}" add README.md
  git -C "${sw_repo}" commit -q -m "init"
done

SW_FIXTURE_JS="${SCRATCH_DIR}/sw-fixture.cjs"
cat >"${SW_FIXTURE_JS}" <<'JS'
const crypto = require("node:crypto");
const fs = require("node:fs");
const http = require("node:http");

const port = Number(process.env.PORT);
const delayMs = Number(process.argv[2] || "0");
const spawnLog = process.argv[3] || "";
const writeLog = process.argv[4] || "";
const allocMb = Number(process.argv[5] || "0");

let memHold = null;
if (allocMb > 0) {
  memHold = Buffer.alloc(allocMb * 1024 * 1024);
  for (let i = 0; i < memHold.length; i += 4096) memHold[i] = (i >>> 12) & 0xff;
}

if (spawnLog) {
  fs.appendFileSync(spawnLog, `${process.pid}\n`);
}

function startServer() {
  const server = http.createServer((req, res) => {
    if (req.method === "POST" && req.url.startsWith("/write")) {
      req.on("data", () => {});
      req.on("end", () => {
        if (writeLog) {
          const fd = fs.openSync(writeLog, "a", 0o600);
          fs.writeSync(fd, "COMMITTED\n");
          fs.fsyncSync(fd);
          fs.closeSync(fd);
        }
        process.exit(1);
      });
      return;
    }
    if (req.url.startsWith("/events")) {
      res.writeHead(200, {
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        Connection: "close",
      });
      res.write("data: sse-open\n\n");
      const timer = setInterval(() => {
        try { res.write(": ping\n\n"); } catch { clearInterval(timer); }
      }, 250);
      req.on("close", () => clearInterval(timer));
      return;
    }
    const body = JSON.stringify({
      pid: process.pid,
      path: req.url,
      process_run_id: req.headers["x-bdev-process-run-id"] || "",
      mem_bytes: memHold ? memHold.length : 0,
    });
    res.writeHead(200, {
      "Content-Type": "application/json",
      "Content-Length": String(Buffer.byteLength(body)),
      Connection: "close",
    });
    res.end(body);
  });

  server.on("upgrade", (req, socket) => {
    const key = req.headers["sec-websocket-key"] || "";
    const accept = crypto
      .createHash("sha1")
      .update(key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11")
      .digest("base64");
    const offered = String(req.headers["sec-websocket-protocol"] || "")
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
    let protoLine = "";
    if (offered.some((p) => p.toLowerCase() === "vite-hmr")) {
      protoLine = "Sec-WebSocket-Protocol: vite-hmr\r\n";
    } else if (offered.length > 0) {
      protoLine = `Sec-WebSocket-Protocol: ${offered[0]}\r\n`;
    }
    socket.write(
      `HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ${accept}\r\n${protoLine}\r\n`
    );
    socket.on("data", () => {});
    socket.on("end", () => socket.end());
    socket.on("error", () => {});
  });

  server.listen(port, "127.0.0.1");
}

if (delayMs > 0) {
  setTimeout(startServer, delayMs);
} else {
  startServer();
}
JS

"${BDEV_BIN}" daemon start --background --state-dir "${SLEEP_WAKE_STATE_DIR}" --json \
  >"${EVIDENCE_DIR}/55-sw-daemon-start.json" 2>"${EVIDENCE_DIR}/55-sw-daemon-start.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/55-sw-daemon-start.stderr.txt" ]] || { echo "error: unexpected stderr on sw daemon start" >&2; exit 1; }
python3 "${REPO_ROOT}/scripts/validate-contract.py" ${VALIDATE_FLAGS[@]+"${VALIDATE_FLAGS[@]}"} --payload-only --payload "${EVIDENCE_DIR}/55-sw-daemon-start.json"

SW_HTTP_PORT="$(python3 -c 'import json,urllib.parse,sys; u=urllib.parse.urlparse(json.load(open(sys.argv[1]))["ui_url"]); print(u.port)' "${EVIDENCE_DIR}/55-sw-daemon-start.json")"
SW_SOCK_PATH="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["control_socket"])' "${EVIDENCE_DIR}/55-sw-daemon-start.json")"
case "${SW_SOCK_PATH}" in
  /tmp/bdev-*) SLEEP_WAKE_FALLBACK_SOCKET_DIR="$(dirname "${SW_SOCK_PATH}")" ;;
esac
SW_CONTROL_TOKEN="$(tr -d '\r\n' <"${SLEEP_WAKE_STATE_DIR}/control.token")"

SW_VITE_SPAWN_LOG="${SCRATCH_DIR}/sw-vite-spawns.log"
SW_WRITE_LOG="${SCRATCH_DIR}/sw-write-effects.log"

"${BDEV_BIN}" run --cwd "${SW_REPO_VITE}" --name vite-e2e --adapter vite --state-dir "${SLEEP_WAKE_STATE_DIR}" --json \
  -- node "${SW_FIXTURE_JS}" 200 "${SW_VITE_SPAWN_LOG}" "" 0 \
  >"${EVIDENCE_DIR}/56-sw-run-vite.json" 2>"${EVIDENCE_DIR}/56-sw-run-vite.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/56-sw-run-vite.stderr.txt" ]] || { echo "error: unexpected stderr on sw run vite" >&2; exit 1; }
python3 "${REPO_ROOT}/scripts/validate-contract.py" ${VALIDATE_FLAGS[@]+"${VALIDATE_FLAGS[@]}"} --payload-only --payload "${EVIDENCE_DIR}/56-sw-run-vite.json"

"${BDEV_BIN}" run --cwd "${SW_REPO_NEXT}" --name next-e2e --adapter next --state-dir "${SLEEP_WAKE_STATE_DIR}" --json \
  -- node "${SW_FIXTURE_JS}" 0 "" "" 0 \
  >"${EVIDENCE_DIR}/57-sw-run-next.json" 2>"${EVIDENCE_DIR}/57-sw-run-next.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/57-sw-run-next.stderr.txt" ]] || { echo "error: unexpected stderr on sw run next" >&2; exit 1; }
python3 "${REPO_ROOT}/scripts/validate-contract.py" ${VALIDATE_FLAGS[@]+"${VALIDATE_FLAGS[@]}"} --payload-only --payload "${EVIDENCE_DIR}/57-sw-run-next.json"

"${BDEV_BIN}" run --cwd "${SW_REPO_WRITE}" --name writer-e2e --adapter custom --state-dir "${SLEEP_WAKE_STATE_DIR}" --json \
  -- node "${SW_FIXTURE_JS}" 0 "" "${SW_WRITE_LOG}" 0 \
  >"${EVIDENCE_DIR}/58-sw-run-writer.json" 2>"${EVIDENCE_DIR}/58-sw-run-writer.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/58-sw-run-writer.stderr.txt" ]] || { echo "error: unexpected stderr on sw run writer" >&2; exit 1; }

"${BDEV_BIN}" run --cwd "${SW_REPO_MEM}" --name mem-e2e --adapter custom --state-dir "${SLEEP_WAKE_STATE_DIR}" --json \
  -- node "${SW_FIXTURE_JS}" 0 "" "" 32 \
  >"${EVIDENCE_DIR}/59-sw-run-mem.json" 2>"${EVIDENCE_DIR}/59-sw-run-mem.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/59-sw-run-mem.stderr.txt" ]] || { echo "error: unexpected stderr on sw run mem" >&2; exit 1; }

"${BDEV_BIN}" run --cwd "${SW_REPO_WORKER}" --name worker-e2e --adapter custom --worker --state-dir "${SLEEP_WAKE_STATE_DIR}" --json \
  -- node "${SW_FIXTURE_JS}" 0 "" "" 0 \
  >"${EVIDENCE_DIR}/60-sw-run-worker.json" 2>"${EVIDENCE_DIR}/60-sw-run-worker.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/60-sw-run-worker.stderr.txt" ]] || { echo "error: unexpected stderr on sw run worker" >&2; exit 1; }

SW_VITE_ID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["preview_id"])' "${EVIDENCE_DIR}/56-sw-run-vite.json")"
SW_VITE_HOST="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["host"])' "${EVIDENCE_DIR}/56-sw-run-vite.json")"
SW_NEXT_ID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["preview_id"])' "${EVIDENCE_DIR}/57-sw-run-next.json")"
SW_NEXT_HOST="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["host"])' "${EVIDENCE_DIR}/57-sw-run-next.json")"
SW_WRITE_HOST="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["host"])' "${EVIDENCE_DIR}/58-sw-run-writer.json")"
SW_MEM_ID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["preview_id"])' "${EVIDENCE_DIR}/59-sw-run-mem.json")"
SW_MEM_SVC_ID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["service_id"])' "${EVIDENCE_DIR}/59-sw-run-mem.json")"
SW_MEM_HOST="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["host"])' "${EVIDENCE_DIR}/59-sw-run-mem.json")"
SW_WORKER_ID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["preview_id"])' "${EVIDENCE_DIR}/60-sw-run-worker.json")"

node - "${BDEV_BIN}" "${SLEEP_WAKE_STATE_DIR}" "${SW_HTTP_PORT}" "${SW_CONTROL_TOKEN}" \
  "${SW_VITE_ID}" "${SW_VITE_HOST}" "${SW_VITE_SPAWN_LOG}" \
  "${SW_NEXT_ID}" "${SW_NEXT_HOST}" \
  "${SW_WRITE_HOST}" "${SW_WRITE_LOG}" \
  "${SW_MEM_ID}" "${SW_MEM_SVC_ID}" "${SW_MEM_HOST}" \
  "${SW_WORKER_ID}" "${EVIDENCE_DIR}" >"${EVIDENCE_DIR}/61-sw-protocol-matrix.json" <<'NODE'
const assert = require("node:assert");
const { spawnSync } = require("node:child_process");
const fs = require("node:fs");
const net = require("node:net");
const path = require("node:path");

const [
  bdevBin, stateDir, portStr, ctrlTok,
  viteId, viteHost, viteSpawnLog,
  nextId, nextHost,
  writeHost, writeLog,
  memId, memSvcId, memHost,
  workerId, evidenceDir,
] = process.argv.slice(2);
const httpPort = Number(portStr);

function bdev(args, allowFail = false) {
  const res = spawnSync(bdevBin, [...args, "--state-dir", stateDir, "--json"], { encoding: "utf8" });
  if (res.status !== 0 && !allowFail) {
    throw new Error(`bdev ${args.join(" ")} failed (${res.status}):\nSTDOUT:${res.stdout}\nSTDERR:${res.stderr}`);
  }
  return {
    status: res.status,
    stdout: res.stdout ? JSON.parse(res.stdout) : null,
    stderr: res.stderr ? JSON.parse(res.stderr) : null,
  };
}

function rawHttp(rawReq) {
  return new Promise((resolve, reject) => {
    const s = net.createConnection({ host: "127.0.0.1", port: httpPort }, () => s.write(rawReq));
    const chunks = [];
    s.on("data", (d) => chunks.push(d));
    s.on("end", () => resolve(Buffer.concat(chunks).toString("utf8")));
    s.on("error", reject);
  });
}

function openPersistent(rawReq) {
  return new Promise((resolve, reject) => {
    const s = net.createConnection({ host: "127.0.0.1", port: httpPort }, () => s.write(rawReq));
    let buf = "";
    const onData = (d) => {
      buf += d.toString("utf8");
      if (buf.includes("\r\n\r\n")) {
        s.off("data", onData);
        resolve({ socket: s, head: buf });
      }
    };
    s.on("data", onData);
    s.on("error", reject);
  });
}

function waitMs(ms) { return new Promise((r) => setTimeout(r, ms)); }

async function waitLeasesClear(target) {
  for (let i = 0; i < 40; i++) {
    const s = bdev(["resolve", target]).stdout;
    if (s.metrics.active_http === 0 && s.metrics.active_sse === 0 && s.metrics.stateful_ws === 0) return s;
    await waitMs(25);
  }
  throw new Error(`Timed out waiting for leases to clear on ${target}`);
}

async function ctrlPost(apiPath, payload) {
  const body = JSON.stringify(payload);
  const resp = await rawHttp(
    `POST ${apiPath} HTTP/1.1\r\nHost: bdev.localhost:${httpPort}\r\nOrigin: http://bdev.localhost:${httpPort}\r\nX-Bdev-Control-Token: ${ctrlTok}\r\nContent-Type: application/json\r\nContent-Length: ${Buffer.byteLength(body)}\r\nConnection: close\r\n\r\n${body}`
  );
  assert(resp.startsWith("HTTP/1.1 200 OK\r\n"), `POST ${apiPath} failed: ${resp}`);
  return JSON.parse(resp.split("\r\n\r\n")[1]);
}

(async () => {
  const report = {};

  // 1. Open Vite (vite-hmr), Next 16.0 (/_next/webpack-hmr), Next 16.5+ (/_next/hmr) HMR WS -> non-blocking!
  const viteWs = await openPersistent(
    `GET / HTTP/1.1\r\nHost: ${viteHost}:${httpPort}\r\nOrigin: http://${viteHost}:${httpPort}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Protocol: vite-hmr\r\n\r\n`
  );
  assert(viteWs.head.startsWith("HTTP/1.1 101 "), viteWs.head);
  const next160Ws = await openPersistent(
    `GET /_next/webpack-hmr HTTP/1.1\r\nHost: ${nextHost}:${httpPort}\r\nOrigin: http://${nextHost}:${httpPort}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n`
  );
  assert(next160Ws.head.startsWith("HTTP/1.1 101 "), next160Ws.head);
  const next165Ws = await openPersistent(
    `GET /_next/hmr HTTP/1.1\r\nHost: ${nextHost}:${httpPort}\r\nOrigin: http://${nextHost}:${httpPort}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n`
  );
  assert(next165Ws.head.startsWith("HTTP/1.1 101 "), next165Ws.head);

  const viteSnapWs = bdev(["resolve", viteId]).stdout;
  const nextSnapWs = bdev(["resolve", nextId]).stdout;
  assert.strictEqual(viteSnapWs.metrics.hmr_ws, 1);
  assert.strictEqual(viteSnapWs.metrics.stateful_ws, 0);
  assert.strictEqual(viteSnapWs.eviction.eligible, true);
  assert.strictEqual(nextSnapWs.metrics.hmr_ws, 2);
  assert.strictEqual(nextSnapWs.metrics.stateful_ws, 0);
  assert.strictEqual(nextSnapWs.eviction.eligible, true);

  // Sleep BOTH while HMR WS clients are open!
  const viteSlept = bdev(["sleep", viteId, "--drain-ms", "0"]).stdout;
  const nextSlept = bdev(["sleep", nextId, "--drain-ms", "0"]).stdout;
  viteWs.socket.destroy();
  next160Ws.socket.destroy();
  next165Ws.socket.destroy();
  assert.strictEqual(viteSlept.state, "sleeping");
  assert.strictEqual(viteSlept.process, null);
  assert.strictEqual(viteSlept.last_capture_at, null);
  assert.strictEqual(nextSlept.state, "sleeping");
  fs.writeFileSync(path.join(evidenceDir, "62-sw-vite-sleeping.json"), JSON.stringify(viteSlept, null, 2) + "\n");

  // Reconnect soak loops during sleep -> EVERY HMR WS / Vite ping returns 503 with 0 unintended wakes!
  let refused503 = 0;
  for (let i = 0; i < 4; i++) {
    for (const req of [
      `GET / HTTP/1.1\r\nHost: ${viteHost}:${httpPort}\r\nOrigin: http://${viteHost}:${httpPort}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Protocol: vite-hmr\r\n\r\n`,
      `GET / HTTP/1.1\r\nHost: ${viteHost}:${httpPort}\r\nOrigin: http://${viteHost}:${httpPort}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Protocol: vite-ping\r\n\r\n`,
      `GET / HTTP/1.1\r\nHost: ${viteHost}:${httpPort}\r\nAccept: text/x-vite-ping\r\nConnection: close\r\n\r\n`,
      `GET /_next/webpack-hmr HTTP/1.1\r\nHost: ${nextHost}:${httpPort}\r\nOrigin: http://${nextHost}:${httpPort}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n`,
      `GET /_next/hmr HTTP/1.1\r\nHost: ${nextHost}:${httpPort}\r\nOrigin: http://${nextHost}:${httpPort}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n`,
    ]) {
      const r = await rawHttp(req);
      assert(r.startsWith("HTTP/1.1 503 ") && r.includes("HMR_REFUSED_WHILE_INACTIVE"), `expected 503 HMR refusal, got: ${r}`);
      refused503 += 1;
    }
  }
  assert.strictEqual(bdev(["resolve", viteId]).stdout.state, "sleeping");
  assert.strictEqual(bdev(["resolve", nextId]).stdout.state, "sleeping");
  report.hmr_sleep_503_refusals = refused503;

  // 2. 8 concurrent cold HTTP requests waking sleeping Vite preview -> strictly 1 spawn, all 8 receive 200 + identical process_run_id!
  const wakeResponses = await Promise.all(
    Array.from({ length: 8 }, (_, idx) =>
      rawHttp(`GET /cold-${idx} HTTP/1.1\r\nHost: ${viteHost}:${httpPort}\r\nConnection: close\r\n\r\n`)
    )
  );
  const runIds = new Set();
  for (const r of wakeResponses) {
    assert(r.startsWith("HTTP/1.1 200 OK\r\n"), `expected 200 from coalesced wake, got: ${r}`);
    const body = JSON.parse(r.split("\r\n\r\n")[1]);
    assert(body.process_run_id.length > 0);
    runIds.add(body.process_run_id);
  }
  assert.strictEqual(runIds.size, 1, `expected 1 single-flight process_run_id, got: ${[...runIds]}`);
  const spawnLines = fs.readFileSync(viteSpawnLog, "utf8").trim().split(/\r?\n/).filter(Boolean);
  assert.strictEqual(spawnLines.length, 2, `expected 1 initial + 1 single-flight wake spawn, got ${spawnLines.length}`);
  const wokeSnap = await waitLeasesClear(viteId);
  assert(wokeSnap.last_wake_ms > 0, `expected last_wake_ms > 0: ${JSON.stringify(wokeSnap)}`);
  assert.strictEqual(wokeSnap.last_capture_at, null);
  const capSnap = await ctrlPost("/v1/services/capture", { target: viteId, captured_at: "2026-04-01T15:30:00Z" });
  assert.strictEqual(capSnap.last_capture_at, "2026-04-01T15:30:00Z");
  fs.writeFileSync(path.join(evidenceDir, "63-sw-vite-woke-captured.json"), JSON.stringify(capSnap, null, 2) + "\n");
  report.concurrent_wake_count = 8;
  report.concurrent_wake_spawns = spawnLines.length;
  report.vite_last_wake_ms = wokeSnap.last_wake_ms;

  // 3. Post-commit POST /write crash -> 502 UPSTREAM_AMBIGUOUS_AFTER_COMMIT, side-effect count == 1!
  const postBody = JSON.stringify({ op: "debit", amount: 42 });
  const writeResp = await rawHttp(
    `POST /write HTTP/1.1\r\nHost: ${writeHost}:${httpPort}\r\nContent-Type: application/json\r\nContent-Length: ${Buffer.byteLength(postBody)}\r\nConnection: close\r\n\r\n${postBody}`
  );
  assert(writeResp.startsWith("HTTP/1.1 502 Bad Gateway\r\n"), writeResp);
  assert(writeResp.includes("UPSTREAM_AMBIGUOUS_AFTER_COMMIT"), writeResp);
  const effects = fs.readFileSync(writeLog, "utf8").trim().split(/\r?\n/).filter(Boolean);
  assert.strictEqual(effects.length, 1, `expected exactly 1 side effect, got ${effects.length}`);
  report.post_commit_502_side_effects = effects.length;

  // 4. Stateful WS, SSE, Pin, Non-Restartable, and Unobserved Worker blockers!
  const chatWs = await openPersistent(
    `GET /app-chat HTTP/1.1\r\nHost: ${viteHost}:${httpPort}\r\nOrigin: http://${viteHost}:${httpPort}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Protocol: app-chat\r\n\r\n`
  );
  assert(chatWs.head.startsWith("HTTP/1.1 101 "), chatWs.head);
  const chatBlocked = bdev(["sleep", viteId, "--drain-ms", "0"], true);
  assert.notStrictEqual(chatBlocked.status, 0);
  assert.strictEqual(chatBlocked.stderr.error.code, "EVICTION_BLOCKED");
  assert(bdev(["resolve", viteId]).stdout.eviction.blockers.includes("stateful_ws"));
  chatWs.socket.destroy();
  await waitLeasesClear(viteId);

  const sseConn = await openPersistent(
    `GET /events HTTP/1.1\r\nHost: ${viteHost}:${httpPort}\r\nAccept: text/event-stream\r\nConnection: close\r\n\r\n`
  );
  assert(sseConn.head.startsWith("HTTP/1.1 200 OK\r\n") && sseConn.head.includes("text/event-stream"));
  assert(bdev(["resolve", viteId]).stdout.eviction.blockers.includes("active_sse"));
  sseConn.socket.destroy();
  await waitLeasesClear(viteId);

  assert.strictEqual(bdev(["pin", viteId]).stdout.eviction.pinned, true);
  assert(bdev(["resolve", viteId]).stdout.eviction.blockers.includes("pinned"));
  assert.strictEqual(bdev(["unpin", viteId]).stdout.eviction.pinned, false);

  assert.strictEqual(bdev(["restartable", viteId, "--off"]).stdout.eviction.restartable, false);
  assert(bdev(["resolve", viteId]).stdout.eviction.blockers.includes("not_restartable"));
  assert.strictEqual(bdev(["restartable", viteId, "--on"]).stdout.eviction.restartable, true);

  const workerSnap = bdev(["resolve", workerId]).stdout;
  assert(workerSnap.eviction.blockers.includes("job_visibility_unavailable"), JSON.stringify(workerSnap));

  // Pin vite & stop writer/worker so mem-e2e is the sole over-budget eviction target for crisp RSS measurement.
  bdev(["pin", viteId]);
  bdev(["stop", workerId]);

  // 5. Unknown-RSS uncertainty when known RSS <= budget, then real OS RSS drop on memory-target LRU eviction!
  await ctrlPost("/v1/services/metrics", { target: memId, force_rss_unknown: true });
  const uncReport = bdev(["budget", "--memory-mb", "10000"]).stdout;
  assert.strictEqual(uncReport.budget_status, "uncertain", JSON.stringify(uncReport));
  assert.strictEqual(uncReport.remaining_deficit_bytes, 0);
  assert(uncReport.unknown_rss_services.includes(memSvcId), JSON.stringify(uncReport));
  fs.writeFileSync(path.join(evidenceDir, "64-sw-budget-uncertain.json"), JSON.stringify(uncReport, null, 2) + "\n");

  await ctrlPost("/v1/services/metrics", { target: memId, force_rss_unknown: false });
  const beforeEvict = bdev(["budget"]).stdout;
  assert(beforeEvict.physical_rss_bytes > 20 * 1024 * 1024, `expected >20 MiB RSS before eviction: ${JSON.stringify(beforeEvict)}`);
  // Touch memHost once so everything is valid, then trigger tiny memory budget eviction!
  const memResp = await rawHttp(`GET /mem HTTP/1.1\r\nHost: ${memHost}:${httpPort}\r\nConnection: close\r\n\r\n`);
  assert(memResp.startsWith("HTTP/1.1 200 OK\r\n"));
  await waitLeasesClear(memId);

  const afterEvict = bdev(["budget", "--memory-bytes", "1048576", "--drain-ms", "0", "--tick"]).stdout;
  assert(afterEvict.evicted_services.includes(memSvcId), JSON.stringify(afterEvict));
  const rssDelta = beforeEvict.physical_rss_bytes - afterEvict.physical_rss_bytes;
  assert(rssDelta > 20 * 1024 * 1024, `expected >20 MiB real OS RSS drop, got ${rssDelta} (${beforeEvict.physical_rss_bytes} -> ${afterEvict.physical_rss_bytes})`);
  const memAfter = bdev(["resolve", memId]).stdout;
  assert.strictEqual(memAfter.state, "sleeping");
  assert.strictEqual(memAfter.process, null);
  fs.writeFileSync(path.join(evidenceDir, "65-sw-budget-evicted.json"), JSON.stringify(afterEvict, null, 2) + "\n");

  report.rss_before_bytes = beforeEvict.physical_rss_bytes;
  report.rss_after_bytes = afterEvict.physical_rss_bytes;
  report.rss_drop_bytes = rssDelta;
  report.unknown_rss_status = uncReport.budget_status;
  console.log(JSON.stringify(report, null, 2));
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
NODE

python3 "${REPO_ROOT}/scripts/validate-contract.py" ${VALIDATE_FLAGS[@]+"${VALIDATE_FLAGS[@]}"} --payload-only --payload "${EVIDENCE_DIR}/62-sw-vite-sleeping.json"
python3 "${REPO_ROOT}/scripts/validate-contract.py" ${VALIDATE_FLAGS[@]+"${VALIDATE_FLAGS[@]}"} --payload-only --payload "${EVIDENCE_DIR}/63-sw-vite-woke-captured.json"

SW_DAEMON_PID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["pid"])' "${SLEEP_WAKE_STATE_DIR}/daemon.lock")"
"${BDEV_BIN}" daemon stop --state-dir "${SLEEP_WAKE_STATE_DIR}" --json \
  >"${EVIDENCE_DIR}/66-sw-daemon-stop.json" 2>"${EVIDENCE_DIR}/66-sw-daemon-stop.stderr.txt"
[[ ! -s "${EVIDENCE_DIR}/66-sw-daemon-stop.stderr.txt" ]] || { echo "error: unexpected stderr on sw daemon stop" >&2; exit 1; }

python3 - "${SW_DAEMON_PID}" "${SW_VITE_SPAWN_LOG}" <<'PY'
import os, pathlib, sys, time
pids = [int(sys.argv[1])]
p = pathlib.Path(sys.argv[2])
if p.exists():
    for ln in p.read_text(encoding="utf-8").splitlines():
        if ln.strip().isdigit():
            pids.append(int(ln.strip()))
deadline = time.monotonic() + 5.0
while time.monotonic() < deadline:
    alive = []
    for pid in pids:
        try:
            os.kill(pid, 0)
            alive.append(pid)
        except ProcessLookupError:
            pass
    if not alive:
        sys.exit(0)
    time.sleep(0.05)
print(f"error: orphan processes survived drive-13 daemon stop: {alive}", file=sys.stderr)
sys.exit(1)
PY

record_scenario "drive-13-live-sleep-wake-eviction-hmr-soak" "bdev sleep/wake/pin/unpin/restartable/budget + 8x single-flight wake + post-commit 502 write-once + Vite/Next 16.0/16.5+ HMR 503 soak + stateful WS/SSE/worker blockers + real OS RSS drop + unknown-RSS uncertainty" 0 "passed" \
  "55-sw-daemon-start.json" "56-sw-run-vite.json" "57-sw-run-next.json" "58-sw-run-writer.json" "59-sw-run-mem.json" "60-sw-run-worker.json" "61-sw-protocol-matrix.json" "62-sw-vite-sleeping.json" "63-sw-vite-woke-captured.json" "64-sw-budget-uncertain.json" "65-sw-budget-evicted.json" "66-sw-daemon-stop.json"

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
