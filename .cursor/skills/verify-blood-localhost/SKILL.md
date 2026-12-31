---
name: verify-blood-localhost
description: End-to-end verification skill for Blood Localhost (bdev) CLI binary, blood-localhost/v1 contract validation, Git worktree identity, durable registry/store, resident daemon election, peer-UID Unix IPC, live dual-stack HTTP/HTTPS proxy, authenticated HTTP control plane, explicit opt-in TLS trust, secret-free diagnostics, and live daemon CLI lifecycle. Use whenever verifying user-facing behavior of bdev before opening or updating a pull request.
---

# Verify Blood Localhost

This skill drives the compiled `bdev` binary against real Git repositories and an isolated state directory, then records verifiable proof artifacts that survive cleanup.

## Launch

`bdev` supports both standalone CLI commands and a per-user resident daemon (`bdev daemon start|status|stop`, `bdev status`). Launch builds the compiled binary into a disposable scratch directory and isolates all state through `BLOOD_LOCALHOST_HOME` (never reading `XDG_STATE_HOME`).

```sh
REPO_ROOT="$(git rev-parse --show-toplevel)"
RUN_ID="$(date -u +%Y%m%dT%H%M%SZ)-$$"
SCRATCH_DIR="$(mktemp -d "${TMPDIR:-/tmp}/bdev-verify-${RUN_ID}.XXXXXX")"
EVIDENCE_DIR="${BDEV_E2E_EVIDENCE_DIR:-${REPO_ROOT}/evidence/verify-${RUN_ID}}"
mkdir -p "${SCRATCH_DIR}/state" "${SCRATCH_DIR}/repos" "${EVIDENCE_DIR}"

export BLOOD_LOCALHOST_HOME="${SCRATCH_DIR}/state"
BDEV_BIN="${SCRATCH_DIR}/bdev"
blood pkg fetch
blood build -o "${BDEV_BIN}"
```

Ready criteria:

- `${BDEV_BIN}` exists and is executable.
- `${BDEV_BIN} --version` exits `0` and prints exactly `bdev 0.1.0 (blood-localhost/v1)` on stdout with empty stderr.
- `python3 "${REPO_ROOT}/scripts/validate-contract.py" --bdev "${BDEV_BIN}"` exits `0`.

Never point `BLOOD_LOCALHOST_HOME` at `~/.local/state/blood-localhost` during verification. Two verification runs can execute side by side because every run uses its own `${SCRATCH_DIR}` and `${EVIDENCE_DIR}`.

## Doctor

Run this read-only check before driving any feature or whenever results look unexpected:

```sh
test -x "${BDEV_BIN}"
test "${BLOOD_LOCALHOST_HOME}" = "${SCRATCH_DIR}/state"
command -v git >/dev/null
command -v python3 >/dev/null
command -v node >/dev/null
command -v curl >/dev/null
command -v openssl >/dev/null
VERSION_OUT="$("${BDEV_BIN}" --version)"
test "${VERSION_OUT}" = "bdev 0.1.0 (blood-localhost/v1)"
python3 "${REPO_ROOT}/scripts/validate-contract.py" --bdev "${BDEV_BIN}"
```

Doctor passes only when the binary version matches `bdev 0.1.0 (blood-localhost/v1)`, `BLOOD_LOCALHOST_HOME` points inside the disposable scratch directory, and the contract validator confirms exact CLI parity.

## Drive

Read the feature map at [features/README.md](./features/README.md) before driving features, then execute the matching feature file:

- [Contract and worktree identity](./features/contract-and-identity.md) covers version reporting, contract descriptor and schema negotiation, Git worktree registration, live revision refresh, relocation, copy protection, nested worktree tombstones, concurrent registration, and strict CLI errors.
- [Framework adapters, own-group supervisor, and segmented logs](./features/adapters-supervisor-logs.md) covers Vite, Next.js 16, custom and raw adapters (`--adapter raw`), conservative WebSocket policy, own-group process tree supervision and 5-tuple restart adoption, and the detached `bdev __log-writer` segmented log writer.
- [Resident daemon election, durable store, crash recovery, and peer-UID control IPC](./features/daemon-store-ipc.md) covers single-writer `daemon.lock` election (`FD_CLOEXEC`), `0700`/`0600` owner-verified layout, XDG immunity, pointer-only `discovery.json` Draft 2020-12 compliance, peer-UID-verified Unix socket HTTP/1.1 + resumable SSE control API, long-path fallback, single-writer CLI routing, `SIGKILL` stale-discovery recovery, 6-boundary crash recovery, and one registered service through daemon SIGKILL, unpublished adoption, fresh readiness, guarded stop and removal. Fault tests cover restart sync barriers, split HTTP responses, permanent orphan quarantine and delayed port cleanup.
- [Live dual-stack proxy, authenticated HTTP control plane, explicit opt-in TLS trust, diagnostics, and live CLI lifecycle](./features/live-proxy-tls.md) covers live IPv4 and IPv6 HTTP/SSE/WS/HTTPS/WSS routing, spoof stripping and `x-bdev-*` injection, `bdev.localhost` CSRF/Host/Origin/token defenses, secret-free static and runtime diagnostics, explicit opt-in `bdev tls init|status|trust|untrust` with isolated trust-store rollback and fingerprint-checked uninstall proofs, and `bdev run|start|stop|remove|logs|inspect`. Drive 12 also checks concurrent linked worktrees with an occupied preferred upstream port and reuse after release. Verify both original bookmarks after graceful restart and crash adoption, plus conflict refusal and explicit overrides. Check read-only readiness reports and live checkout admission during Git moves, replacement, transient metadata errors and slow cleanup. Drive 12 also verifies caller-relative launches, offline removal guards and read-only targeted queries in `49-cli-worktrees.txt`.
- [Archives and install script](./features/install.md) covers what is in an archive, which systems `install.sh` accepts and refuses, updates, the printed commands, and the first use on a system without Blood and Clang.

Always drive the compiled `${BDEV_BIN}` binary directly with `BLOOD_LOCALHOST_HOME="${SCRATCH_DIR}/state"` (or explicit `--state-dir`). Never use internal test helpers or mock stores to claim end-to-end verification.

## Evidence

Write all proof artifacts under `${EVIDENCE_DIR}` (defaulting to `<repo>/evidence/verify-<RUN_ID>`, which `.gitignore` excludes from Git and `scripts/ci/check-repo-hygiene.sh` forbids tracking).

Proof standards:

- Exercise the real compiled `bdev` binary and real `git` CLI against real repositories in `${SCRATCH_DIR}/repos`.
- Capture the command, stdout, stderr, and exit code for every step.
- Verify on-disk side effects alongside stdout: inspect `state.json`, `journal.jsonl`, `daemon.lock`, `discovery.json`, `ctl.sock`, `control.token`, `tls/`, POSIX `0700`/`0600` file permissions, and `<git_dir>/blood-localhost-worktree-id`. Never copy private store or secret files (`state.json`, `journal.jsonl`, `daemon.lock`, `control.token`, `tls/*.key.pem`) into `${EVIDENCE_DIR}`.
- Confirm every registration or mutation from a second user-facing command (`bdev list --json` and `bdev resolve <target> --json`) and validate emitted JSON payloads through `python3 scripts/validate-contract.py --payload <file>`.
- Record a summary manifest at `${EVIDENCE_DIR}/summary.json` listing each scenario, exit status, and artifact paths.

## Cleanup

Stop any resident daemon started against a scratch state directory, restore write permissions on any read-only test fixture, then delete only `${SCRATCH_DIR}` (and any `/tmp/bdev-*` long-path fallback directory created for `${SCRATCH_DIR}`):

```sh
"${BDEV_BIN}" daemon stop --state-dir "${SCRATCH_DIR}/daemon-state" >/dev/null 2>&1 || true
"${BDEV_BIN}" daemon stop --state-dir "${SCRATCH_DIR}/live-proxy-state" >/dev/null 2>&1 || true
chmod -R u+w "${SCRATCH_DIR}/repos" 2>/dev/null || true
rm -rf -- "${SCRATCH_DIR}"
```

Rules:

- Never kill processes by name; stop scratch daemons cleanly via `bdev daemon stop --state-dir` (or signal only verified PIDs spawned by the run) and wait on spawned children.
- Never delete `${EVIDENCE_DIR}` during cleanup.
- Confirm after cleanup that `${SCRATCH_DIR}` is gone and `${EVIDENCE_DIR}/summary.json` still exists on disk.

## Helpers

- `scripts/verify-e2e.sh`: executable end-to-end runner implementing Launch, Doctor, Drive for [features/contract-and-identity.md](./features/contract-and-identity.md), [features/adapters-supervisor-logs.md](./features/adapters-supervisor-logs.md), [features/daemon-store-ipc.md](./features/daemon-store-ipc.md), and [features/live-proxy-tls.md](./features/live-proxy-tls.md), Evidence capture (recording per-scenario commands, exit codes, and artifacts in `summary.json`), Cleanup, and post-cleanup evidence survival verification.
  - Default run: `./scripts/verify-e2e.sh`
  - Custom evidence path: `BDEV_E2E_EVIDENCE_DIR=/tmp/bdev-proof ./scripts/verify-e2e.sh`
  - Require Draft 2020-12 `jsonschema` evaluation and the compiled writer with `BDEV_E2E_REQUIRE_JSONSCHEMA=1 BDEV_E2E_REQUIRE_COMPILED_WRITER=1 ./scripts/verify-e2e.sh`.
- `scripts/verify-install-script.py`: checks `scripts/install.sh` with archives of its own and pretended systems. It needs no built binary and no network. `verify-e2e.sh` does not run it.
  - Invocation: `python3 scripts/verify-install-script.py`, or with another shell, for example `python3 scripts/verify-install-script.py zsh --emulate sh`
- `scripts/verify-installed.py`: installs `bdev` from a folder with an archive, `install.sh` and `SHA256SUMS`, and uses it like a new user. It stops where Blood or Clang works. It ends its daemon and deletes its temporary folder, also after a failure.
  - Invocation: `python3 scripts/verify-installed.py dist`
- `scripts/validate-contract.py`: Python 3 validator running Draft 2020-12 JSON Schema validation (mandatory with `--require-jsonschema`, automatic when `jsonschema` is installed) plus stdlib semantic checks over `contracts/localhost-v1.schema.json`, `contracts/vendor/devtools-run-trace-linkage-1.0.0-rc1.schema.json`, positive and negative examples (including `devtools-localhost-event.json` with exact parity against `service-snapshot-ready.json` and `devtools-localhost-event-bad-envelope.json`), individual JSON snapshots (`--payload FILE`), and live binary parity (`--bdev PATH`).
  - Invocation: `python3 scripts/validate-contract.py --require-jsonschema --bdev "${BDEV_BIN}"`
