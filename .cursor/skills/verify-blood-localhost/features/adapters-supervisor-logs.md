# Framework adapters, own-group supervisor, and segmented logs

Framework adapters build deterministic loopback launch specifications and conservative WebSocket policies for Vite, Next.js, custom commands, and `--adapter raw` passthrough invocations. The own-group supervisor starts each app in its own process group (`setpgid(0, 0)`) wired to an independently surviving `bdev __log-writer` process in its own session (`setsid`) after an explicit `--ready-fd` initialization handshake, rotating bounded `0600` log segments with atomic `log.meta` commits, pre-allocated in-place `log.status` error accounting, and pre-segment streaming nonce redaction.

Scope note: adapter tests in this milestone verify CLI flag construction, config parsing (`server.ws`, legacy `server.hmr`, Next.js 16.0/16.5+ `basePath`/`assetPrefix`), and WebSocket HMR-vs-stateful classification against bounded offline loopback and wrapper fixtures. Full pinned real Vite and Next.js npm app installations are verified in Phase 7.

## Sub-features

- `vite-adapter` injects `--host 127.0.0.1 --port <port> --strictPort` across direct and wrapper commands (`vite`, `npx vite`, `npm run dev`, `pnpm dev`), supports both `server.ws` and legacy `server.hmr`, and allowlists `vite-hmr` and `vite-ping` only on the configured path.
- `nextjs-adapter` injects `--hostname 127.0.0.1 --port <port>`, supports both Next.js 16.0 (`/_next/webpack-hmr`) and 16.5+ (`/_next/hmr`) with `assetPrefix` over `basePath` precedence and strict `Origin` checks, and rejects Vite's `server.ws` option.
- `custom-and-raw-adapters` enforce required port, readiness, and env precedence for custom commands while preserving exact verbatim argv boundaries and nonce-plus-user-only env injection for `--adapter raw` without waiving process identity, Option A listener ownership, or HTTP readiness. Diagnostic command rendering redacts both inline (`--token=VAL`, `--api-key=VAL`, `BDEV_LAUNCH_NONCE=VAL`) and separate-value (`--token VAL`, `--secret VAL`, `--api-key VAL`, `--password VAL`) secret arguments.
- `conservative-ws-policy` classifies every unknown or lookalike WebSocket path (`/_next/hmr-chat`, `/_next/webpack-hmr/custom`, `/vite-hmr`) as `StatefulWebSocket` so it blocks eviction.
- `own-group-supervisor` accepts authoritative kernel `PreparedLaunch` bindings unchanged through spawn, inspection, persistence, and exact `LoopbackEndpoint` publication (keeping the detached log writer on a distinct auxiliary or caller-prepared `writer_nonce`), requires detached log-writer readiness (`--ready-fd 3`) before spawning the app child, isolates each launched child in its own process group before `exec` with default `SIGINT`, `SIGTERM`, `SIGHUP`, `SIGQUIT`, and `SIGPIPE` handling and an empty signal mask, enforces one shared monotonic deadline across HTTP readiness connect, send, and receive (with cooperative cancellation), requires exact `LoopbackEndpoint` equality across readiness probing and post-probe ownership rechecks, fails closed (`Unavailable` or `IdentityMismatch`) on incomplete OS scans, bulk root basic-identity mismatches, unconfirmed missing descendants, or unverified PGID-changed tracked descendants, preserves cleanup ownership and port quarantine for post-spawn identity-capture failures, superseded live trees, and `Orphaned` shutdowns until root and all verified owned descendants exit (refreshing descendant `pgid` only on renewed ownership verification and aborting descendant signaling if root authorization fails), escalates `SIGTERM` to identity-revalidated `SIGKILL`, enforces single-incarnation authority, restores adopted persisted launches unpublished (`ready_published: false`) until fresh ownership and readiness checks succeed, and reports structured startup failures with redacted tails.
- `detached-segmented-log-writer` runs `bdev __log-writer` in its own session (`0700` dir, `0600` `seg-XXXXXX.log`, `log.meta`, and 512-byte pre-allocated `log.status`), performs pre-segment length-preserving streaming `BDEV_LAUNCH_NONCE` redaction before bytes touch segment files (reading nonces from private env `BDEV_LOG_REDACT_NONCE` and never argv), executes atomic 4-step rotation, recovers interruptions with zero cursor reuse, emits `DecimalU64` cursors and `CursorExpired`, surfaces unreadable metadata (`MetadataUnavailable`), live drain-only drop accounting, storage errors, and writer death.

## How to get to it (user POV)

- Run `bdev __log-writer --dir DIR --max-segment-bytes N --max-segments N --max-total-bytes N [--chunk-bytes N] [--ready-fd N]` (internal plumbing spawned by the supervisor in its own session).
- Build and run `bdev.adapters.probe.main` and `bdev.runtime.probe.main --supervisor-e2e --bdev <bdev> --scratch <dir>`.
- Run `./scripts/verify-e2e.sh` for automated end-to-end verification across CLI, contract, worktree identity, adapters, supervisor, and detached segmented logs.

## Driving it with scripts/verify-e2e.sh

Preconditions:

- Blood `0.0.23`, Clang 16+, `git`, and `python3` are available on `PATH`.
- `BLOOD_LOCALHOST_HOME` points to `${SCRATCH_DIR}/state` and `EVIDENCE_DIR` is outside `${SCRATCH_DIR}`.
- Doctor has passed for `${BDEV_BIN}`.

- **Exercise compiled `bdev __log-writer` rotation and permissions.** Pipe 40 numbered lines into `"${BDEV_BIN}" __log-writer --dir "${SCRATCH_DIR}/log-writer-proof" --max-segment-bytes 128 --max-segments 3 --max-total-bytes 384 --chunk-bytes 64`. Exit code is `0`, stdout and stderr are empty, the directory mode is `0700`, `log.meta`, `log.status` (512 bytes), and retained `seg-*.log` files have mode `0600`, total segment bytes stay `<= 384`, `earliest_cursor > 0`, `dropped_bytes == 0`, and `writer_exited == true`.
- **Verify strict `__log-writer` CLI error handling.** Run `"${BDEV_BIN}" __log-writer --bogus`. Exit code is nonzero (`2`), stdout is empty, and stderr reports `UNKNOWN_FLAG`.
- **Run compiled adapter and supervisor probes plus mandatory compiled `bdev __log-writer` daemon-kill proof against `${BDEV_BIN}`.** Build `bdev.adapters.probe.main` and `bdev.runtime.probe.main`, run `"${RUNTIME_PROBE_BIN}" --supervisor-e2e --bdev "${BDEV_BIN}" --scratch "${SCRATCH_DIR}/sup-e2e"`, and run `BDEV_E2E_BIN="${BDEV_BIN}" BDEV_E2E_REQUIRE_COMPILED_WRITER=1 blood test -k "supervisor survives daemon SIGKILL"`. Exit code is `0`; the probe verifies own-pgid isolation, Option A listener ownership, HTTP readiness, `0600` handle persistence and 5-tuple adoption, daemon `SIGKILL` survival with uninterrupted compiled `bdev __log-writer` rotation and zero raw nonce bytes on disk, writer death detection, single-incarnation authority, structured startup failure capture, and full execution-tree termination.
- **Proof and cleanup.** Confirm `${SCRATCH_DIR}` is removed after exit while `${EVIDENCE_DIR}/19-log-writer.meta.json`, `${EVIDENCE_DIR}/22-supervisor-e2e.log-meta.json`, `${EVIDENCE_DIR}/22-supervisor-e2e.daemon-kill-log-meta.json`, `${EVIDENCE_DIR}/23-compiled-daemon-kill-test.stdout.txt`, and `${EVIDENCE_DIR}/summary.json` remain readable on disk.

## Gotchas

- Never pass `BDEV_LAUNCH_NONCE` or `BDEV_LOG_REDACT_NONCE` on command-line arguments where process listings (`ps`) can expose them; keep secrets strictly in private process environment variables and apply pre-segment redaction in the log writer.
- Always reap or terminate spawned fixture processes before failing a step so no background server or log writer outlives the verification run.
- Do not copy persisted launch handles (`0600`) into public evidence artifacts because internal handles contain private launch nonces used for restart adoption; inspect them in scratch and copy only public or redacted metadata (such as `log.meta`) into `${EVIDENCE_DIR}`.
