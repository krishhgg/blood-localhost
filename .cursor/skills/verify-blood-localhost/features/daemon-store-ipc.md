# Resident daemon election, durable snapshot+journal store, crash recovery, and peer-UID control IPC

`bdev daemon` runs a single resident per-user daemon holding an exclusive `FD_CLOEXEC` `flock` on `<state_home>/daemon.lock` inside an owner-verified `0700` directory (`~/.local/state/blood-localhost/`, overridable only via `BLOOD_LOCALHOST_HOME` or `--state-dir`, never XDG env vars). It publishes pointer-only `discovery.json` (`0600`) conforming to `contracts/localhost-v1.schema.json`, serves an HTTP/1.1 + resumable SSE control API over a peer-UID-authenticated Unix domain socket (`ctl.sock` with UID + canonical-home-hash fallback under `/tmp/bdev-<uid>-<12hex>/ctl.sock` when paths exceed 96 bytes), coordinates single-writer CLI routing (`bdev register`/`list`/`resolve`/`status`), and persists atomic `state.json` snapshots + sequence-, length-, and CRC32C-framed `journal.jsonl` records with pre-spawn dual-nonce launch intents and 6-boundary crash recovery.

## Sub-features

- `single-writer-election` acquires an exclusive `flock` on `<state_home>/daemon.lock` (`0600`, `FD_CLOEXEC` verified across `exec`), rejects symlinks, non-directories, foreign owners, and group/world-writable state directories, ignores `XDG_STATE_HOME`, and refuses a second concurrent `bdev daemon start` with structured `DAEMON_ALREADY_RUNNING` without touching the live daemon's lock or socket.
- `pointer-only-discovery` atomically writes `0600` `discovery.json` (`std.os.save_atomic(Synced)` + parent dir `fsync`) containing only `DiscoveryDocument` pointer fields validated against `contracts/localhost-v1.schema.json`, removes `discovery.json` and `ctl.sock` on graceful shutdown, and ignores stale `discovery.json` files left after a hard daemon crash (`SIGKILL`).
- `peer-uid-control-ipc` binds `<state_home>/ctl.sock` (`0600`) only after acquiring `daemon.lock`, falls back to a verified `0700` `/tmp/bdev-<uid>-<12hex>/ctl.sock` directory when `sun_path > 96` bytes (recreating the socket if temp cleanup unlinks it), verifies peer UID == `geteuid()` via `getpeereid` (macOS) / `SO_PEERCRED` (Linux) before reading any request byte, and serves `GET /v1/health`, `GET /v1/contract`, `GET /v1/state` (zero private nonce exposure), `GET /v1/events` (live streaming SSE and `Last-Event-ID` cursor resumption), `POST /v1/worktrees/register|resolve|remove`, `POST /v1/services/stop`, and `POST /v1/daemon/shutdown` with `expected_generation` / `--process-id` conflict guards (`409`).
- `single-writer-cli-routing` routes `bdev register`, `bdev list`, `bdev resolve`, and `bdev status` through the live resident daemon's `ctl.sock` whenever `daemon.lock` is held, retrying discovery when a concurrent daemon wins the nonblocking lock race. Persistent contention returns a retryable busy error.
- `live-service-lifecycle` keeps an adopted service unpublished until listener and HTTP checks pass. Maintenance checks one launch per tick, revokes readiness on lost ownership, releases a port only after confirmed tree exit and quarantines surviving descendants. Orphaning advances the latest generation, including any worktree moves. It revokes signal authority for the launch even if the process becomes verifiable again. A stop returns `409 SERVICE_ORPHANED`. Removal records a tombstone and preserves the quarantined launch across shutdown and restart.
- `event-resumption` uses the same committed projection for state and initial SSE snapshots. While disk reconciliation is pending, the server withholds fresh snapshots. Every new event ID exceeds the durable cursor returned by prior reads.
- `durable-store-and-6-boundary-recovery` replays framed journal records (`seq > snapshot.last_seq`), truncates only a torn EOF frame while failing closed (preserving `journal.jsonl` untouched on disk) on any interior checksum, length, or sequence discontinuity, never persists `"ready": true`, persists BOTH `app_nonce` and `writer_nonce` in `LaunchIntent` before spawn, and recovers all 6 crash boundaries (pre-intent, post-intent/pre-spawn, post-spawn/pre-record with nonce scan and ambiguity quarantine, post-record/pre-readiness unpublished adoption, draining/stopping cleanup preservation and fail-closed orphan quarantine, and torn EOF vs interior corruption).

## How to get to it (user POV)

- Run `bdev daemon start [--foreground|--background] [--state-dir DIR] [--json]`.
- Run `bdev daemon status [--state-dir DIR] [--json]` and `bdev status [--state-dir DIR] [--json]`.
- Run `bdev daemon stop [--state-dir DIR] [--expected-generation N] [--process-id PID] [--daemon-id ID] [--json]`.
- Run `bdev register`, `bdev list`, and `bdev resolve` against the same `BLOOD_LOCALHOST_HOME` while the daemon is live.
- Build and run `bdev.daemon.probe.main --bdev <bdev> --scratch <dir>` or `./scripts/verify-e2e.sh`.

### Targeted process and fault tests

Run these alongside the compiled lifecycle proof with `BLOOD_NO_VERDICT_CACHE=1`.

- `blood test -k 'timeout quarantine survives'` exercises a live child after timeout. Check both explicit removal and checkout deletion, stale cleanup, guarded stop, daemon shutdown and restart. The child must survive until fixture cleanup. The tombstone and port quarantine must persist.
- `blood test -k 'adoption rejects truncated'` uses an owned listener. A truncated or malformed HTTP status line must never publish readiness. A valid HTTP/1.1 line split between CR and LF must succeed only after the LF arrives.
- `blood test -k 'ambiguous ClearLaunchRecord'` verifies that replay frees an ordinary reservation while leaving quarantined and reassigned slots untouched. Unrelated registration and state reads must resume.
- `blood test -k 'failed registration fsync' -k 'ambiguous Stopping sync'` checks that startup synchronizes the journal, snapshot and parent directory before exposing any cursor or acting on a recovered stop. Include a torn tail after a complete frame.

## Driving it with scripts/verify-e2e.sh

Preconditions:

- Blood `0.0.23`, Clang 16+, `git`, and `python3` are available on `PATH`.
- `DAEMON_STATE_DIR` points to `${SCRATCH_DIR}/daemon-state` and `EVIDENCE_DIR` is outside `${SCRATCH_DIR}`.
- Doctor has passed for `${BDEV_BIN}`.

- **Start resident daemon and verify XDG immunity + `0700`/`0600` layout + Draft 2020-12 `discovery.json`.** Run `XDG_STATE_HOME="${SCRATCH_DIR}/ignored-xdg" BLOOD_LOCALHOST_HOME="${DAEMON_STATE_DIR}" "${BDEV_BIN}" daemon start --json`. Exit code is `0`, stderr is empty, `${SCRATCH_DIR}/ignored-xdg` does not exist, `DAEMON_STATE_DIR` is `0700`, `daemon.lock`/`discovery.json`/`state.json`/`journal.jsonl`/`ctl.sock` are `0600`, and both stdout and `discovery.json` pass `scripts/validate-contract.py --payload-only`.
- **Confirm duplicate daemon rejection.** Run `BLOOD_LOCALHOST_HOME="${DAEMON_STATE_DIR}" "${BDEV_BIN}" daemon start --json` a second time. Exit code is nonzero, stdout is empty, stderr is valid `ErrorResponse` JSON with code `DAEMON_ALREADY_RUNNING`, and `bdev daemon status --json` confirms the original daemon remains live.
- **Exercise single-writer CLI routing and direct Unix socket IPC.** Run `bdev register`, `bdev status`, `bdev list`, and `bdev resolve` with `--json` while the daemon runs, validating all payloads; then query `GET /v1/health`, `/v1/contract`, `/v1/state`, `/v1/events?since=0&follow=false`, and `POST /v1/services/stop` (mismatched generation -> `409 GENERATION_CONFLICT`) directly over `ctl.sock` verifying zero `launch_nonce` or `writer_nonce` exposure.
- **Verify conflict guards, `SIGKILL` stale-discovery recovery, and graceful cleanup.** Run `bdev daemon stop --process-id 999999 --json` and verify `409 PROCESS_ID_CONFLICT`; `kill -9` the daemon PID read from `daemon.lock`, verify `bdev daemon status --json` rejects stale `discovery.json` with `DAEMON_NOT_RUNNING`, restart `bdev daemon start --json` and confirm the registered worktree survived, then run `bdev daemon stop --json` and confirm `discovery.json` and `ctl.sock` are removed.
- **Run compiled live-adoption probe.** Run `bdev-daemon-probe --bdev "${BDEV_BIN}" --scratch "${SCRATCH_DIR}/daemon-probe"`. With a compiled writer and one registered HTTP service, verify `starting` before the readiness gate opens, then `ready`. Kill the daemon and verify the next daemon adopts the identical process unpublished. Require fresh readiness, guarded stop with confirmed exit, removal, SSE replay, and a final startup with only the tombstone. Check both proof lines in `36-daemon-probe.stdout.txt` and empty stderr.
- **Proof and cleanup.** Confirm `${SCRATCH_DIR}` (and any `/tmp/bdev-*` fallback dir) is removed after exit while `${EVIDENCE_DIR}/24-discovery.json` through `${EVIDENCE_DIR}/36-daemon-probe.stdout.txt` and `${EVIDENCE_DIR}/summary.json` remain intact.

## Gotchas

- Always stop any resident daemon started in a scratch directory inside the cleanup trap (`bdev daemon stop --state-dir ...`) so failed verification runs never leave background daemon processes or `/tmp/bdev-<uid>-<12hex>` fallback directories behind.
- Never copy `state.json`, `journal.jsonl`, or `daemon.lock` into `${EVIDENCE_DIR}` because durable store files retain private launch nonces used for crash adoption; copy only public `discovery.json` and public CLI/API outputs into `${EVIDENCE_DIR}`.
- On macOS (`UNIX_PATH_MAX = 103`), deep scratch paths trigger the `/tmp/bdev-<uid>-<12hex>/ctl.sock` fallback automatically; always read `control_socket` from `discovery.json` instead of assuming `<state_home>/ctl.sock`.
