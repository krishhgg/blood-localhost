# Framework adapters, own-group supervisor, and segmented logs

Framework adapters build deterministic loopback launch specifications and conservative WebSocket policies for Vite, Next.js, custom commands, and `--raw` passthrough invocations. The own-group supervisor starts each app in its own process group (`setpgid(0, 0)`) wired to an independently surviving `bdev __log-writer` process in its own session (`setsid`) that rotates bounded `0600` log segments with atomic `log.meta` commits and nonce redaction.

## Sub-features

- `vite-adapter` injects `--host 127.0.0.1 --port <port> --strictPort` across direct and wrapper commands (`vite`, `npx vite`, `npm run dev`, `pnpm dev`), supports both `server.ws` and legacy `server.hmr`, and allowlists `vite-hmr` and `vite-ping` only on the configured path.
- `nextjs-adapter` injects `--hostname 127.0.0.1 --port <port>`, supports both Next.js 16.0 (`/_next/webpack-hmr`) and 16.5+ (`/_next/hmr`) with `assetPrefix` over `basePath` precedence and strict `Origin` checks, and rejects Vite's `server.ws` option.
- `custom-and-raw-adapters` enforce required port, readiness, and env precedence for custom commands while preserving exact verbatim argv boundaries and nonce-plus-user-only env injection for `--raw` without waiving process identity, Option A listener ownership, or HTTP readiness.
- `conservative-ws-policy` classifies every unknown or lookalike WebSocket path (`/_next/hmr-chat`, `/_next/webpack-hmr/custom`, `/vite-hmr`) as `StatefulWebSocket` so it blocks eviction.
- `own-group-supervisor` isolates each launched child in its own process group before `exec`, preserves cleanup responsibility after root exit while owned descendants survive, escalates `SIGTERM` to identity-revalidated `SIGKILL`, enforces single-incarnation authority, adopts persisted launches only on full 5-tuple verification, and reports structured startup failures with redacted tails.
- `detached-segmented-log-writer` runs `bdev __log-writer` in its own session (`0700` dir, `0600` `seg-XXXXXX.log` and `log.meta`), executes atomic 4-step rotation, recovers interruptions with zero cursor reuse, emits `DecimalU64` cursors and `CursorExpired`, surfaces storage errors and writer death, and redacts `BDEV_LAUNCH_NONCE` across segment and chunk boundaries.

## How to get to it (user POV)

- Run `bdev __log-writer --dir DIR --max-segment-bytes N --max-segments N --max-total-bytes N [--chunk-bytes N]` (internal plumbing spawned by the supervisor in its own session).
- Build and run `bdev.adapters.probe.main` and `bdev.runtime.probe.main --supervisor-e2e --bdev <bdev> --scratch <dir>`.
- Run `./scripts/verify-e2e.sh` for automated end-to-end verification across CLI, contract, worktree identity, adapters, supervisor, and detached segmented logs.

## Driving it with scripts/verify-e2e.sh

Preconditions:

- Blood `0.0.23`, Clang 16+, `git`, and `python3` are available on `PATH`.
- `BLOOD_LOCALHOST_HOME` points to `${SCRATCH_DIR}/state` and `EVIDENCE_DIR` is outside `${SCRATCH_DIR}`.
- Doctor has passed for `${BDEV_BIN}`.

- **Exercise compiled `bdev __log-writer` rotation and permissions.** Pipe 40 numbered lines into `"${BDEV_BIN}" __log-writer --dir "${SCRATCH_DIR}/log-writer-proof" --max-segment-bytes 128 --max-segments 3 --max-total-bytes 384 --chunk-bytes 64`. Exit code is `0`, stdout and stderr are empty, the directory mode is `0700`, `log.meta` and retained `seg-*.log` files have mode `0600`, total segment bytes stay `<= 384`, `earliest_cursor > 0`, `dropped_bytes == 0`, and `writer_exited == true`.
- **Verify strict `__log-writer` CLI error handling.** Run `"${BDEV_BIN}" __log-writer --bogus`. Exit code is nonzero (`2`), stdout is empty, and stderr reports `UNKNOWN_FLAG`.
- **Run compiled adapter and supervisor probes against `${BDEV_BIN}`.** Build `bdev.adapters.probe.main` and `bdev.runtime.probe.main`, then run `"${RUNTIME_PROBE_BIN}" --supervisor-e2e --bdev "${BDEV_BIN}" --scratch "${SCRATCH_DIR}/sup-e2e"`. Exit code is `0`, the supervised server passes own-pgid verification, Option A listener verification, HTTP readiness, `0600` handle persistence and 5-tuple adoption, boundary-spanning nonce redaction in live logs, single-incarnation authority, structured startup failure capture, and full execution-tree termination.
- **Proof and cleanup.** Confirm `${SCRATCH_DIR}` is removed after exit while `${EVIDENCE_DIR}/19-log-writer.meta.json`, `${EVIDENCE_DIR}/22-supervisor-e2e.log-meta.json`, and `${EVIDENCE_DIR}/summary.json` remain readable on disk.

## Gotchas

- Never pass `BDEV_LAUNCH_NONCE` on command-line arguments where process listings (`ps`) can expose it; keep it strictly in process environment variables and apply redaction in readers and startup tails.
- Always reap or terminate spawned fixture processes before failing a step so no background server or log writer outlives the verification run.
- Do not copy persisted launch handles (`0600`) into public evidence artifacts because internal handles contain private launch nonces used for restart adoption; inspect them in scratch and copy only public or redacted metadata (such as `log.meta`) into `${EVIDENCE_DIR}`.
