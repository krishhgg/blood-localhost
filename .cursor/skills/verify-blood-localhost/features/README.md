# Blood Localhost verification map

This directory is the maintained source for verifying the user-facing behavior of Blood Localhost (`bdev`). Read this index before driving the binary, then follow the matching feature file.

## Baseline preconditions

- Build the compiled `bdev` binary into a disposable run directory (`SCRATCH_DIR/bdev`).
- Set `BLOOD_LOCALHOST_HOME="${SCRATCH_DIR}/state"` so concurrent runs never share state or touch `~/.local/state/blood-localhost`.
- Create an isolated evidence directory (`EVIDENCE_DIR`) outside `SCRATCH_DIR` so cleanup preserves every proof artifact.
- Run the Doctor check from [SKILL.md](../SKILL.md) and confirm `bdev --version` prints `bdev 0.1.0 (blood-localhost/v1)` and `scripts/validate-contract.py --bdev "${BDEV_BIN}"` exits `0`.
- Require real `git`, `python3`, `node`, `curl`, and `openssl` binaries on `PATH`.

## Driving conventions

- Start each scenario from an isolated repository under `SCRATCH_DIR/repos` unless a scenario builds on the prior step.
- Treat every command and flag as literal.
- Capture stdout, stderr, and exit code separately for every CLI invocation; never merge stderr into stdout when checking `--json` purity.
- Validate emitted JSON snapshots and lists with `python3 scripts/validate-contract.py --payload <file>`.
- Delete only `SCRATCH_DIR` during cleanup; retain `EVIDENCE_DIR` intact.

## Proof and skip reporting

- Capture both the action and the resulting state observed through a second command (`bdev list --json` or `bdev resolve <target> --json`).
- CLI proof records the exact command, stdout, stderr, and exit code.
- Side-effect proof checks `state.json`, `journal.jsonl`, `0600` file permissions, and `<git_dir>/blood-localhost-worktree-id`.
- Report any unreachable path with the attempted command and the unmet precondition. Do not claim an untested entry point passed through a different command.

## Feature entry contract

Each feature file starts with an H1 title and one paragraph describing the user-visible behavior, followed by exactly four H2 sections in this order:

1. `Sub-features` lists short IDs with one line per behavior.
2. `How to get to it (user POV)` lists every user entry point.
3. `Driving it with <harness>` starts with `Preconditions:` and pairs each user action with an exact command and observable result.
4. `Gotchas` lists traps that can invalidate a verification run.

## Features

- [Contract and worktree identity](./contract-and-identity.md) covers strict CLI version/error handling, `blood-localhost/v1` contract output and schema negotiation, Git worktree identity and live revision tracking, relocation, copy protection, nested worktree deletion tombstones, and concurrent registration.
- [Framework adapters, own-group supervisor, and segmented logs](./adapters-supervisor-logs.md) covers Vite, Next.js 16, custom and raw adapters (`--adapter raw`), conservative WebSocket classification, own-group process tree supervision and 5-tuple restart adoption, and the detached `bdev __log-writer` segmented log writer.
- [Resident daemon election, durable store, crash recovery, and peer-UID control IPC](./daemon-store-ipc.md) covers `bdev daemon start|status|stop`, `bdev status`, single-writer `daemon.lock` election (`FD_CLOEXEC`), owner-verified `0700`/`0600` layout, XDG immunity, pointer-only `discovery.json` Draft 2020-12 compliance, peer-UID-verified Unix socket HTTP/1.1 + resumable SSE control API, long-path socket fallback, single-writer CLI routing, `SIGKILL` stale-discovery recovery, 6-boundary crash recovery, and one registered service through daemon SIGKILL, unpublished adoption, fresh readiness, guarded stop and removal. Fault tests cover restart sync barriers, split HTTP responses, permanent orphan quarantine and delayed port cleanup.
- [Live dual-stack proxy, authenticated HTTP control plane, explicit opt-in TLS trust, diagnostics, and live CLI lifecycle](./live-proxy-tls.md) covers live dual-stack HTTP/HTTPS/SSE/WS/WSS routing for IPv4 and IPv6 upstreams, preferred port fallback across linked worktrees, durable readiness publication and orphan quarantine, `x-bdev-*` spoof stripping and injection, authenticated `bdev.localhost` HTTP control plane CSRF/Host/Origin/token defenses, readable error pages for browsers, secret-free static and runtime diagnostics, explicit opt-in `bdev tls init|status|trust|untrust` with isolated trust-store rollback and fingerprint-checked uninstall proofs, and live `bdev run|start|stop|remove|logs|inspect` commands. Verify both original bookmarks after graceful restart and crash adoption, plus conflict refusal and explicit overrides. Check read-only readiness reports and live checkout admission during Git moves, replacement, transient metadata errors and slow cleanup. Drive 12 also verifies caller-relative launches, offline removal guards and read-only targeted queries in `49-cli-worktrees.txt`.
- [Archives and install script](./install.md) covers the archives of the Builds workflow, what each binary needs, `scripts/install.sh` on supported and refused systems, and the first use of an installed `bdev` on a system without Blood, Clang and Git.
