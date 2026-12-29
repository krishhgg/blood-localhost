# Blood Localhost

Open the branch you mean. Keep the rest of your projects available without running every dev server all day.

Blood Localhost (`bdev`) is a native [Blood](https://github.com/anomalyco/blood) runtime in active development for managing multi-worktree local development environments.

## Development status

Blood Localhost is being built in vertical milestones. Only the features listed under "Implemented today" work in the current `bdev` binary.

### Implemented today

- **Strict CLI dispatch and version reporting.** `bdev --version` / `-V` prints `bdev 0.1.0 (blood-localhost/v1)`. Unknown subcommands, invalid flags, and malformed invocations fail on stderr with a nonzero exit code and never mix diagnostics into `--json` stdout.
- **Readiness and identity contract (`blood-localhost/v1`).** Publishes [contracts/localhost-v1.schema.json](contracts/localhost-v1.schema.json), [docs/contract.md](docs/contract.md), example payloads under [contracts/examples/](contracts/examples/), the validator [scripts/validate-contract.py](scripts/validate-contract.py), and `bdev contract [--json] [--schema-version VER]`.
- **Git worktree identity and durable registry.** `bdev register`, `bdev list`, and `bdev resolve` assign opaque persisted IDs (`project_id`, `worktree_id`, `preview_id`, `group_id`, `service_id`), map worktrees to DNS-safe `*.bdev.localhost` hostnames, track live Git branch/commit/dirty state, detect deleted nested worktrees and `git worktree move` relocations, defeat `cp -R` admin-dir copies, and persist state atomically (`0o600`) with a sequence-, length-, and CRC32C-framed journal.
- **Pure lifecycle kernel and formal verification (`src/kernel/`).** Implements the deterministic lifecycle reducer with distinct `Revision`, `Incarnation`, `RequestId`, `LeaseId`, and `EffectId` identities, host-supplied CSPRNG launch nonces, Option A verified descendant listener ownership (`Root` vs `VerifiedDescendant`) with preserved `LoopbackEndpoint` forwarding, bounded post-spawn foreign-listener collision retry with waiter and startup-deadline preservation, launch-nonce correlation across process/metrics/listener observations, internal reversible `Draining` vs irreversible `Stopping` semantics projected onto public `"draining"`, six frozen process/effect boundary contracts, typed pending-operation and startup-deadline correlation, late `PortReserved` disposal with held-port and independent `quarantined_ports` protection, a shared limit on superseded and given-up launches, upstream write-commit safety, and checked LRU eviction with pending-reclamation accounting and explicit unknown-RSS budget uncertainty. The proofs and pinned mutants cover only this pure reducer in `src/kernel/`. The live daemon does not call the reducer yet, so they do not verify daemon behavior. The admission, eviction-blocker, drain-expiry, activity, worker-mark, and memory budget rules are separate pure functions (`src/kernel/decisions.blood` and `src/kernel/eviction.blood`) that the reducer uses and the daemon does not call yet. The reducer is exhaustively checked via native Blood `pkg/verify` (`src/kernel/formal_tests.blood`) across ten exact finite models, temporal liveness under fairness (plus a `Witness.Lasso` negative control), production-driven concurrent linearizability, 79 exercised guards (77 reachable sites and 2 invariants) plus 1 intentionally unreached negative control, and 64 pinned mutants enforced by [scripts/ci/verify-formal-inventory.sh](scripts/ci/verify-formal-inventory.sh).
- **Cross-platform zero-TUI OS process inspector and dual-stack loopback port allocator (`src/runtime/`).** Generates host OS CSPRNG launch nonces (`src/runtime/nonce.blood`), inspects processes and loopback listeners without `std.Unsafe` across macOS (`proc_pidinfo`, `proc_pidfdinfo`, `proc_listpids`, `KERN_PROCARGS2`, and direct `__error()` capture) and Linux (`/proc` with `do_exit()` `VmSize:` distinction, namespace-accurate `/proc/<pid>/net/{tcp,tcp6}`, and `pidfd_open`/`pidfd_send_signal`), verifies Option A descendant listener ownership and surviving descendants after wrapper exit (`TrackedMemberIdentity`), revalidates full 5-tuple process identity immediately before signaling, binds authoritative `PreparedLaunch` identities, and reserves collision-safe dual-stack (`127.0.0.1` + `[::1]`) loopback ports with zero leaked slots (`src/runtime/ports.blood`).
- **Framework adapters and conservative WebSocket policy (`src/adapters/`).** Builds deterministic loopback launch specifications for Vite (`--host 127.0.0.1 --port <port> --strictPort`, `server.ws` and legacy `server.hmr`, `vite-hmr` and `vite-ping`), Next.js 16.0 (`/_next/webpack-hmr`) and 16.5+ (`/_next/hmr`) with `assetPrefix` over `basePath` precedence and strict `Origin` checks (rejecting Vite's `server.ws`), custom commands with explicit port, readiness, and env precedence, and `--raw` verbatim passthrough mode. Redacts inline and separate-value secret flags in diagnostic command strings and classifies all unknown and lookalike WebSockets conservatively as `StatefulWebSocket`. Current tests verify CLI flag construction, config parsing, and WebSocket classification against bounded offline loopback and wrapper fixtures; pinned real Vite and Next.js npm app installations land in the Phase 7 real-framework test suite.
- **Own-group process supervisor and detached segmented log writer (`src/runtime/supervisor.blood`, `src/runtime/logs.blood`, `bdev __log-writer`).** Launches each supervised process in its own process group (`setpgid(0, 0)`) wired to an independently surviving `bdev __log-writer` process in its own session (`setsid`) after an explicit `--ready-fd` initialization handshake, so daemon crashes never cause `SIGPIPE` or interrupt bounded rotation. Enforces a single monotonic deadline across HTTP readiness connect, send, and receive (with cooperative cancellation), preserves cleanup responsibility and port quarantine for superseded live trees and `Orphaned` outcomes until root and all verified owned descendants exit (refreshing descendant `pgid` only on renewed ownership verification), escalates `SIGTERM` to identity-revalidated `SIGKILL`, enforces single-incarnation authority, adopts persisted launches only on full 5-tuple verification, emits strictly allowlisted public failure reasons without leaking private nonces, and writes `0700`/`0600` segmented logs with atomic 4-step rotation, pre-allocated in-place `log.status` accounting for live drain-only degradation visibility, zero-cursor-reuse crash recovery, `DecimalU64` cursors, `CursorExpired`, unreadable-metadata degradation reporting (`MetadataUnavailable`), writer-death detection, and pre-segment length-preserving streaming `BDEV_LAUNCH_NONCE` redaction.
- **Resident per-user daemon election, durable snapshot+journal store, 6-boundary crash recovery, and peer-UID Unix control IPC (`src/daemon/`, `bdev daemon start|status|stop`, `bdev status`).** Elects a single resident writer per user via an exclusive `FD_CLOEXEC` `flock` on `<state_home>/daemon.lock` inside an owner-verified `0700` directory (`~/.local/state/blood-localhost/`, overridable only via `BLOOD_LOCALHOST_HOME` or `--state-dir`, never XDG env vars), routes standalone `bdev register`/`list`/`resolve`/`status` through the live daemon so CLI calls never race state writes, publishes pointer-only `0600` `discovery.json` conforming to `contracts/localhost-v1.schema.json` (removed cleanly on graceful stop and ignored when stale), binds a peer-UID-authenticated (`getpeereid` / `SO_PEERCRED`) Unix domain control socket (`ctl.sock` with UID + canonical-home-hash `/tmp/bdev-<uid>-<12hex>/ctl.sock` long-path fallback and automatic socket recreation) serving HTTP/1.1 `/v1/health`, `/v1/contract`, `/v1/state`, resumable SSE `/v1/events`, `/v1/worktrees/register|resolve|remove`, `/v1/services/stop`, and `/v1/daemon/shutdown` with conflict guards, and persists atomic `state.json` snapshots plus sequence-, length-, and CRC32C-framed `journal.jsonl` records with pre-spawn dual-nonce (`app_nonce` + `writer_nonce`) `LaunchIntent` commits, never-persisted `"ready": true`, fail-closed interior corruption preservation, and verified 6-boundary crash recovery.
- **Verification skills and scripts.** Includes the end-to-end verification skill at [.cursor/skills/verify-blood-localhost/](.cursor/skills/verify-blood-localhost/), the formal verification skill at [.cursor/skills/verify-blood-localhost-formal/SKILL.md](.cursor/skills/verify-blood-localhost-formal/SKILL.md), and [scripts/verify-e2e.sh](scripts/verify-e2e.sh).

### Planned capabilities

The items below are target architecture and are not implemented yet:

- **Loopback HTTP, HTTPS, and WebSocket routing daemon.** Wire the transport proxy, framework adapters, process supervisor, and lifecycle kernel into a resident `*.bdev.localhost` daemon with optional local HTTPS via explicit certificate trust.
- **Automatic sleep, wake, and memory budgets.** Evict idle eligible servers under idle timeout or memory pressure while respecting pins, active requests, running jobs, and stateful sockets. Coalesce concurrent wake requests without blindly retrying unsafe writes.
- **Service groups and strict isolation.** Orchestrate multi-service groups per worktree with intra-group URL resolution and verified browser context, database, Redis namespace, and queue destination isolation. The `bdev.json` parser, startup planner and URL resolution exist as a library ([docs/service-groups.md](docs/service-groups.md)), but no command uses them and groups do not run yet.
- **Preview grid UI, loopback HTTP API, and MCP server.** Expose the shared control and snapshot contract through a local `bdev.localhost` browser UI, loopback HTTP control API, and stdio MCP server.

## Requirements

- [Blood](https://github.com/anomalyco/blood) `0.0.23` (`blood --version`)
- Clang 16+ (Xcode Command Line Tools on macOS arm64, Clang on Linux x86-64 / arm64)
- Git (for repository and worktree integration tests)
- Python 3 (stdlib only, for contract validation)

## Development

```sh
blood check
blood lint
blood test
BLOOD_NO_VERDICT_CACHE=1 blood test --tag formal
./scripts/ci/verify-formal-inventory.sh
blood build -o bdev
./bdev --version
./bdev contract --json
python3 scripts/validate-contract.py --bdev ./bdev
./scripts/verify-e2e.sh
```

## License

MIT. See [LICENSE](LICENSE).
