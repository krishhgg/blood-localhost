# Blood Localhost

Open the branch you mean. Keep the rest of your projects available without running every dev server all day.

Blood Localhost (`bdev`) is a native [Blood](https://github.com/anomalyco/blood) runtime in active development for managing multi-worktree local development environments.

## Quick start

There is no published release yet, so build `bdev` yourself with [Blood](https://github.com/anomalyco/blood) `0.0.23` and Clang 16 or newer. The last line copies it to a folder that should be in your `PATH`:

```sh
git clone https://github.com/krishhgg/blood-localhost.git
cd blood-localhost
blood pkg fetch && blood build -o bdev
mkdir -p ~/.local/bin && cp bdev ~/.local/bin/
```

If your terminal does not find `bdev` then, add `export PATH="$HOME/.local/bin:$PATH"` to your shell profile and open a new terminal.

Then go to any Git checkout with a dev server:

```sh
bdev run -- npm run dev
```

It prints the address of this checkout. Open it in your browser. The other commands:

| Command | What it does |
| --- | --- |
| `bdev list` | shows every checkout and its state |
| `bdev logs <preview_id>` | shows what the app printed |
| `bdev stop <preview_id>` | stops this app, its address stays the same |
| `bdev start <preview_id>` | starts it again |
| `bdev daemon stop` | stops everything |

`bdev run` starts the daemon if it is not running. The daemon stays in the background.

Vite and Next.js get their port by themselves. Any other server must listen on `127.0.0.1` and the port in `PORT`.

### A second worktree

A new worktree has no `node_modules`, so install them first:

```sh
git worktree add ../my-feature -b my-feature
cd ../my-feature
npm install
bdev run -- npm run dev
```

Both checkouts now run side by side, each with an address of its own. After `git worktree remove`, the app keeps running until somebody opens its address, you run `bdev remove <preview_id>` or the daemon starts again. Then `bdev` stops the app, and its address answers `410`. A new worktree gets a new address.

### Good to know

- After a crash, `bdev stop` or a restart of the daemon, `bdev start <preview_id>` or the same `bdev run` starts the app again. Its address stays the same.
- If an app does not start, look at `bdev logs <preview_id>`. It shows the last 200 lines. `--limit N` sets how many, up to 4,096 lines and 256 KiB.
- The addresses are tested in Chrome. A tool that cannot find names under `localhost`, as on macOS 15, can connect to `127.0.0.1` with the same port and send the host of the address in the `Host` header. In Node.js that works with `http.get`, but not with `fetch`, which drops this header.

### Remove `bdev`

If you ran `bdev tls trust`, run `bdev tls untrust` first. Then stop everything and delete the command:

```sh
bdev daemon stop
rm ~/.local/bin/bdev
```

The saved addresses and logs are in a folder of their own. Delete it too if you do not want them:

```sh
rm -r ~/.local/state/blood-localhost
```

This folder is the same on macOS and Linux, and `XDG_STATE_HOME` does not change it. If you used `--state-dir` or `BLOOD_LOCALHOST_HOME`, stop the daemon with the same setting and delete that folder instead.

## Archives and install script

The [Builds](.github/workflows/builds.yml) workflow packs `bdev` for three systems, and installs and uses each archive on a system without Blood and Clang. It runs by hand or for a version tag. A run by hand also starts real Vite and Next.js projects with the installed `bdev`, looks at them in a browser and removes `bdev` again. It stores and publishes nothing yet.

| Archive | Oldest system | CPU | Needs |
| --- | --- | --- | --- |
| `macos-arm64` | macOS 15 | Apple silicon | only the system library |
| `linux-x86_64` | glibc 2.34, such as Ubuntu 22.04 or RHEL 9 | with AVX2, since about 2013 (Intel Haswell, AMD Zen) | only `libc.so.6` |
| `linux-arm64` | glibc 2.34, such as Ubuntu 22.04 or RHEL 9 | ARMv8.2 with the dot product instructions (`asimddp`), such as AWS Graviton2 or Raspberry Pi 5 | only `libc.so.6` |

`scripts/ci/build-archive-binary.sh` and `scripts/package.sh` make an archive on your own machine. Put the archive for your system, `SHA256SUMS` and `install.sh` into one folder, and run there:

```sh
sh install.sh --from .
```

The script picks the archive for your system, checks its SHA-256 sum and installs `~/.local/bin/bdev`. It never uses sudo, and at the end it says how to remove `bdev` again. On any other system it stops and installs nothing. The sum shows that a file is damaged. It does not prove who built it.

The Mac binary is not signed with a developer certificate and not notarized. Archives fetched with `curl` install and start without a warning. An archive that a browser downloaded is marked by macOS, and the installed `bdev` keeps that mark. macOS then rates it as rejected and can refuse to open it, because it cannot check it for malware. [Apple describes](https://support.apple.com/en-us/102445) what you see then and how to allow it.

## Development status

Blood Localhost is being built in vertical milestones. Only the features listed under "Implemented today" work in the current `bdev` binary.

### Implemented today

- **Strict CLI dispatch and version reporting.** `bdev --version` / `-V` prints `bdev 0.1.0 (blood-localhost/v1)`. Unknown subcommands, invalid flags, and malformed invocations fail on stderr with a nonzero exit code and never mix diagnostics into `--json` stdout.
- **Readiness and identity contract (`blood-localhost/v1`).** Publishes [contracts/localhost-v1.schema.json](contracts/localhost-v1.schema.json), [docs/contract.md](docs/contract.md), example payloads under [contracts/examples/](contracts/examples/), the validator [scripts/validate-contract.py](scripts/validate-contract.py), and `bdev contract [--json] [--schema-version VER]`.
- **Git worktree identity and durable registry.** `bdev register`, `bdev list`, and `bdev resolve` assign opaque persisted IDs (`project_id`, `worktree_id`, `preview_id`, `group_id`, `service_id`), map worktrees to DNS-safe `*.bdev.localhost` hostnames, track live Git branch/commit/dirty state, detect deleted nested worktrees and `git worktree move` relocations, defeat `cp -R` admin-dir copies, and persist state atomically (`0o600`) with a sequence-, length-, and CRC32C-framed journal.
- **Pure lifecycle kernel and formal verification (`src/kernel/`).** Implements the deterministic lifecycle reducer with distinct `Revision`, `Incarnation`, `RequestId`, `LeaseId`, and `EffectId` identities, host-supplied CSPRNG launch nonces, Option A verified descendant listener ownership (`Root` vs `VerifiedDescendant`) with preserved `LoopbackEndpoint` forwarding, bounded post-spawn foreign-listener collision retry with waiter and startup-deadline preservation, launch-nonce correlation across process/metrics/listener observations, internal reversible `Draining` vs irreversible `Stopping` semantics projected onto public `"draining"`, six frozen process/effect boundary contracts, typed pending-operation and startup-deadline correlation, late `PortReserved` disposal with held-port and independent `quarantined_ports` protection, a shared limit on superseded and given-up launches, upstream write-commit safety, and checked LRU eviction with pending-reclamation accounting and explicit unknown-RSS budget uncertainty. The proofs and pinned mutants cover only this pure reducer in `src/kernel/`. The live daemon does not call the reducer yet, so they do not verify daemon behavior. The admission, eviction-blocker, drain-expiry, activity, worker-mark, and memory budget rules are separate pure functions (`src/kernel/decisions.blood` and `src/kernel/eviction.blood`) that the reducer uses. The daemon calls two of them for sleep and wake, `decide_admission` and `keep_running_reasons`, and none of the others yet. The reducer is exhaustively checked via native Blood `pkg/verify` (`src/kernel/formal_tests.blood`) across eleven exact finite models, temporal liveness under fairness (plus a `Witness.Lasso` negative control), production-driven concurrent linearizability, 86 exercised guards (84 reachable sites and 2 invariants) plus 1 intentionally unreached negative control, and 79 pinned mutants enforced by [scripts/ci/verify-formal-inventory.sh](scripts/ci/verify-formal-inventory.sh).
- **Cross-platform zero-TUI OS process inspector and dual-stack loopback port allocator (`src/runtime/`).** Generates host OS CSPRNG launch nonces (`src/runtime/nonce.blood`), inspects processes and loopback listeners without `std.Unsafe` across macOS (`proc_pidinfo`, `proc_pidfdinfo`, `proc_listpids`, `KERN_PROCARGS2`, and direct `__error()` capture) and Linux (`/proc` with `do_exit()` `VmSize:` distinction, listeners from `sock_diag` or the app's own `/proc/<pid>/net/{tcp,tcp6}`, and `pidfd_open`/`pidfd_send_signal`), verifies Option A descendant listener ownership and surviving descendants after wrapper exit (`TrackedMemberIdentity`), revalidates full 5-tuple process identity immediately before signaling, binds authoritative `PreparedLaunch` identities, and reserves collision-safe dual-stack (`127.0.0.1` + `[::1]`) loopback ports with zero leaked slots (`src/runtime/ports.blood`).
- **Framework adapters and conservative WebSocket policy (`src/adapters/`).** Builds deterministic loopback launch specifications for Vite (`--host 127.0.0.1 --port <port> --strictPort`, `server.ws` and legacy `server.hmr`, `vite-hmr` and `vite-ping`), Next.js 16.0 to 16.2 (`/_next/webpack-hmr`) and 16.3 or newer (`/_next/hmr`) with `assetPrefix` over `basePath` precedence and strict `Origin` checks (rejecting Vite's `server.ws`), custom commands with explicit port, readiness, and env precedence, and a verbatim passthrough mode (`--adapter raw`). Redacts inline and separate-value secret flags in diagnostic command strings and classifies all unknown and lookalike WebSockets conservatively as `StatefulWebSocket`. The daemon uses this policy to count the open hot-reload and stateful WebSockets of each app (`hmr_ws` and `stateful_ws` in `bdev list --json`). Both kinds keep an app awake, like any open page or event stream, and the daemon forwards them in the same way. Current tests verify CLI flag construction, config parsing, and WebSocket classification against bounded offline loopback and wrapper fixtures; pinned real Vite and Next.js npm app installations land in the Phase 7 real-framework test suite.
- **Memory and CPU use of whole apps (`src/runtime/tree_metrics.blood`).** Measures every running app's process tree about every 5 seconds, including detached workers, and reports `memory_bytes`, `cpu_ns` and `cpu_percent` in `bdev list --json` and `bdev status --json`. Anything uncertain is `null`. See `docs/contract.md` for what the numbers mean on Linux and macOS.
- **Own-group process supervisor and detached segmented log writer (`src/runtime/supervisor.blood`, `src/runtime/logs.blood`, `bdev __log-writer`).** Launches each supervised process in its own process group (`setpgid(0, 0)`) wired to an independently surviving `bdev __log-writer` process in its own session (`setsid`) after an explicit `--ready-fd` initialization handshake, so daemon crashes never cause `SIGPIPE` or interrupt bounded rotation. Enforces a single monotonic deadline across HTTP readiness connect, send, and receive (with cooperative cancellation), preserves cleanup responsibility and port quarantine for superseded live trees and `Orphaned` outcomes until root and all verified owned descendants exit (refreshing descendant `pgid` only on renewed ownership verification), escalates `SIGTERM` to identity-revalidated `SIGKILL`, enforces single-incarnation authority, publishes an adopted launch only after full 5-tuple verification (an unreadable identity keeps the record and port, refuses requests and sends no signal until it can be verified), emits strictly allowlisted public failure reasons without leaking private nonces, and writes `0700`/`0600` segmented logs with atomic 4-step rotation, pre-allocated in-place `log.status` accounting for live drain-only degradation visibility, zero-cursor-reuse crash recovery, `DecimalU64` cursors, `CursorExpired`, unreadable-metadata degradation reporting (`MetadataUnavailable`), writer-death detection, and pre-segment length-preserving streaming `BDEV_LAUNCH_NONCE` redaction.
- **Resident per-user daemon election, durable snapshot+journal store, 6-boundary crash recovery, and peer-UID Unix control IPC (`src/daemon/`, `bdev daemon start|status|stop`, `bdev status`).** Elects a single resident writer per user via an exclusive `FD_CLOEXEC` `flock` on `<state_home>/daemon.lock` inside an owner-verified `0700` directory (`~/.local/state/blood-localhost/`, overridable only via `BLOOD_LOCALHOST_HOME` or `--state-dir`, never XDG env vars), routes standalone `bdev register`/`list`/`resolve`/`status`/`remove` through the live daemon so CLI calls never race state writes, publishes pointer-only `0600` `discovery.json` conforming to `contracts/localhost-v1.schema.json` (removed cleanly on graceful stop and ignored when stale), binds a peer-UID-authenticated (`getpeereid` / `SO_PEERCRED`) Unix domain control socket (`ctl.sock` with UID + canonical-home-hash `/tmp/bdev-<uid>-<12hex>/ctl.sock` long-path fallback and automatic socket recreation) serving HTTP/1.1 `/v1/health`, `/v1/contract`, `/v1/state`, resumable SSE `/v1/events`, `/v1/diagnostics`, `/v1/control/token`, `/v1/worktrees/register|resolve|remove`, `/v1/services/run|start|stop|inspect|logs`, and `/v1/daemon/shutdown` with conflict guards, and persists atomic `state.json` snapshots plus sequence-, length-, and CRC32C-framed `journal.jsonl` records with pre-spawn dual-nonce (`app_nonce` + `writer_nonce`) `LaunchIntent` commits, never-persisted `"ready": true`, fail-closed interior corruption preservation, and verified 6-boundary crash recovery.
- **Live dual-stack proxy, authenticated HTTP control plane, explicit opt-in local HTTPS trust, secret-free diagnostics, and live daemon CLI (`src/transport/`, `src/daemon/`, `bdev run|start|stop|remove|logs|inspect`, `bdev tls init|status|trust|untrust`).** Wires the non-blocking dual-stack (`127.0.0.1` and `[::1]`) HTTP/1.1, SSE, WS, and optional TLS 1.3 HTTPS/WSS proxy into the resident daemon with fail-closed 96-bit CSPRNG engine nonces and 256-bit TLS handshake seeds. The daemon saves proxy ports per state directory so bookmarked URLs survive restarts. A busy saved port fails startup. Pass an explicit port to override it or zero for OS allocation. HTTPS still requires `--tls` or `--https-port` at startup. Each new request checks checkout identity before forwarding. After a linked checkout moves, use `bdev start <target>` to relaunch at the new path with the same bookmark. Unreadable metadata returns 503 and can recover in place. Routes strictly by exact persisted `ServiceSnapshot.host` to supervisor-verified IPv4 or IPv6 loopback endpoints under single-writer lock authority, strips spoofed `x-bdev-*` headers and injects authoritative `x-bdev-*` linkage headers and W3C `traceparent`/`tracestate`, returns structured `410 WORKTREE_REMOVED`, `404 ROUTE_NOT_FOUND`, and `503` non-ready responses, and strips preview `Set-Cookie` headers targeting `Domain=bdev.localhost`. Serves the loopback HTTP control plane on `bdev.localhost:<port>` without permissive CORS headers, enforcing exact `Host`, exact listener `Origin`, and constant-time `X-Bdev-Control-Token` (`0600` `control.token`, never in `discovery.json` or cookies). Every request needs the token except `GET` and `HEAD` of `/v1/health` and `/v1/contract`. A read may leave `Origin` out, but one that is sent must match. Inspects allowlisted config files (`vite.config.*`, `next.config.*`, `package.json`, `.env.example`, `.env.sample`, `.env.template`, never `.env` or secret files) plus runtime redirect and cookie telemetry in `GET /v1/diagnostics` and `bdev inspect`. Manages persistent P-256 CA and multi-SAN leaf certificates under `<state_home>/tls/` (`0700`/`0600`) with explicit opt-in `bdev tls trust`/`untrust` (supporting user-level OS trust backends and isolated `--trust-store-dir` mode, never mutating trust stores on `daemon start`).
- **Verification skills and scripts.** Includes the end-to-end verification skill at [.cursor/skills/verify-blood-localhost/](.cursor/skills/verify-blood-localhost/), the formal verification skill at [.cursor/skills/verify-blood-localhost-formal/SKILL.md](.cursor/skills/verify-blood-localhost-formal/SKILL.md), and [scripts/verify-e2e.sh](scripts/verify-e2e.sh).

### Current limits

**Starting an app**

- `bdev` picks a free port before it starts the app. If another process takes that port first, the start fails and `bdev` does not try another port. An app that exits on a busy port fails at once with `PROCESS_EXITED_BEFORE_READY`. An app that keeps running without the port fails at the readiness deadline with `READINESS_TIMEOUT`, and the message names the process that listens on the port if `bdev` can see it. Run the command again.
- `--adapter raw` does not pass a port to your command, so the port in the command must match `--port`. If that port is busy, `bdev` waits on another free port, which your command does not know. An app that exits because of the busy port fails with `PROCESS_EXITED_BEFORE_READY` and says why only in its own log. An app that keeps running fails with `READINESS_TIMEOUT`, and the message names the port that `bdev` waited on, not the one in your command. Free the port or choose another one in both places.
- With `npm`, `pnpm`, `yarn` or `bun`, `bdev` looks up the script that you start in `package.json`. It uses the Vite or Next.js adapter only if the last command of that script is plainly `vite` or `next`, for example `vite`, `tsc && vite` or `cross-env A=1 next dev`. Everything else counts as `custom`: a script that calls another script, quotes or variables in it, `concurrently`, or an npm option such as `--workspace`. The app then gets its port only in `PORT`. Pass `--adapter vite` or `--adapter next` to choose one yourself, for example `bdev run --adapter vite -- npm run dev`.
- A script that calls another script, such as `"start-all": "npm run dev"`, needs one of these, or Vite listens on its own port and the start fails with `READINESS_TIMEOUT`:
  - Start the inner script: `bdev run -- npm run dev`.
  - Let Vite read the port. Put `host: '127.0.0.1', port: Number(process.env.PORT) || 5173, strictPort: true` into `server` in `vite.config.js`.
  - Run `bdev run --adapter vite -- npm run start-all`. With `npm`, the outer script must end with `--` (`npm run dev --`), or `npm` keeps the options for itself. `pnpm` needs no change.
- If an app does not become ready, `bdev run` and `bdev start` print the end of its log, at most 20 lines and 4 KB, without colors and control characters. A log can hold secrets: look at the output before you share it. With `--json`, the end of the log is in `failure.log_tail`.
- `bdev` looks for programs in the `PATH` that its daemon was started with. If it does not find one that your terminal finds, run `bdev daemon stop` and try again. That also stops the running apps.
- `package.json` is not read if it is a symbolic link. `bdev` reads only its first 128 KiB. A larger file is cut off there, normally cannot be read as JSON, and the app then counts as `custom`.
- The app must listen on `127.0.0.1` or `[::1]` only. If it listens on every address or on a network address, the start fails with `READINESS_TIMEOUT`, and the message says so.
- An app has 30 seconds to become ready, and a Next.js app 45. `bdev run --ready-timeout-ms` changes that, and `bdev start` uses the limit of the last `bdev run`. An app that was last run with an older `bdev` keeps its 15 seconds until you run it again. If the daemon itself hangs, the command waits until you press Ctrl-C. Ctrl-C ends only the command. The daemon goes on with the start.
- The command must stay running as long as its server does. If a wrapper exits before the server is ready, the start fails. If it exits later while the server still runs, previews answer `503`, `bdev start` is refused with `SERVICE_PROCESS_EXITED`, and `bdev stop` ends the server. If the daemon also restarted after the wrapper had exited, the service is `orphaned`: then end that process yourself and start the app again.
- On macOS, `bdev` cannot start an app through a shell that keeps running. macOS hides the environment of its own programs, such as `/bin/sh`, `/bin/bash` and `/bin/zsh`, so `bdev` cannot confirm that the process is the one it started.
  - This fails: a `#!/bin/sh` script or a `sh -c "…"` command that starts the server without `exec`, or that first runs something for longer than about half a second, for example `sh -c "npm install && exec node server.js"`. The start ends with `LAUNCH_SPAWN_FAILED`, the message says what to do, and what was started is stopped.
  - This works: `bdev run -- npm run dev` or any other command that is not a system program, and a short script that ends with `exec` in front of the server command. Run a slow step such as `npm install` yourself before you start the app.
- An app that removes `BDEV_LAUNCH_NONCE` from its own environment cannot be identified. `bdev` refuses its requests, keeps its port reserved and never signals it.

**Stopping**

- `bdev daemon stop` ends apps one after another. The command waits 10 seconds plus 6 for each app, at most 60 in total, and then fails with `DAEMON_STOP_TIMEOUT`. The daemon may still finish after that.
- `bdev stop` and `bdev remove` never signal an app that `bdev` cannot identify. They answer `503 SERVICE_STOP_UNCONFIRMED`, and the daemon goes on trying about every two seconds. Which end this has depends on the cause:
  - The app's environment can be read but no longer holds the launch nonce, because the app replaced or cleared it. On macOS this is also what one of the system's own programs shows, such as `/bin/sh`. After at least eight such checks in a row over at least 10 seconds, a stop answers `409 SERVICE_ORPHANED` and `bdev remove` works. The app may still run, so its port stays reserved. End the process yourself, then start the app again. Without a stop nothing is given up, and the app is used again once it can be identified.
  - The app's environment cannot be read at all, for example on Linux when a process made itself non-dumpable. Then `bdev remove` works only after the process has ended.
  - The app itself has exited, but a process that `bdev` never recorded is left in its process group and cannot be identified. The message names that process. After the same eight checks over 10 seconds, a stop answers `409 SERVICE_ORPHANED` and `bdev remove` works. The port stays reserved. End the process yourself, then start the app again.
- After `SERVICE_ORPHANED` you can use the app again with the same link once nothing of it is left. `bdev start`, `bdev run` and `bdev stop` look for that each time. A daemon that starts does so only if it had recorded a process of the app. If something is left, nothing changes, and the message of the command says which process still runs, which one holds the port, or what could not be read. `bdev` never ends any of them. After a restart of the computer only the port still counts.
  - On macOS a program of the system hides its environment, and any program can clear its own. If such a program left the app's process group and `bdev` never saw it as a part of the app, `bdev` notices it only while it holds the port or the app's log open. The same holds for a program that runs as another user. On macOS `bdev` also cannot see which program of another user holds a port.
- `bdev daemon stop` never signals an app that it cannot identify. The daemon ends, the command fails with `DAEMON_STOP_INCOMPLETE` and names the process. End it yourself.
- If `daemon.lock` is deleted from the state directory while the daemon runs, `bdev daemon stop` answers `DAEMON_NOT_RUNNING` although the daemon is still there. End the daemon process yourself.

**Serving previews**

- A page that is opened while its app starts waits for the app, up to its startup limit plus 5 seconds and 60 seconds at most. At most 32 requests can wait for one app and 96 for all together, and no more than half of the connections described below: 40 with 256 open files. The next one gets 503. WebSockets do not wait and get 503 during a start.
- Vite and Next.js apps go to sleep when nobody has used them for 30 minutes, and the next page starts them again. `vite preview` and `next start` are left out, because their pages have no hot-reload connection. They and other apps sleep only with `bdev run --sleep-after 1800s`. An open page counts as use while its hot-reload connection is open.
  - **If another app calls an app that can sleep, let it use the stable address that `bdev run` shows, not the app's own port.** `bdev` does not see calls to the port. So the app can fall asleep although it is in use, and such a call then fails and does not wake it. A call to the address wakes the app and gets its answer. If you cannot change the caller, start the app with `bdev run --sleep-after off`.
  - On macOS 15 the system does not find names under `localhost`, so another app cannot use the stable address directly. There, start the app that is called with `--sleep-after off`. Or call `127.0.0.1` with the port of the address and its host in the `Host` header, in Node.js with `http.get` and not with `fetch`. The names were found on Linux and on macOS 26.2.
  - Between apps on your machine, use the `http://` address. Node.js does not know the certificate of the `https://` address and refuses it with `UNABLE_TO_VERIFY_LEAF_SIGNATURE`. It accepts it if `NODE_EXTRA_CA_CERTS` names the file that `bdev tls status` shows as `ca_cert_path`. Set it in the `package.json` script of the calling app, for example `"dev": "NODE_EXTRA_CA_CERTS=/path/to/ca.pem next dev"`. Apps get the environment of the daemon, not that of the shell in which you type `bdev run`. Do not put `env …` in front of the command instead: `bdev` then no longer recognizes Vite or Next.js.
  - `bdev` does not see work that an app does in the background either, such as a job or a queue. Give such an app a longer time, or `--sleep-after off`.
  - The option belongs to one run. A later `bdev run` without it goes back to the default, while `bdev start` keeps the last one.
  - A client that has ended its side of the connection and waits in silence for longer than that time loses its request, because it looks like one that has left. The same two options help.
- `bdev list --json` counts a WebSocket as hot reload (`hmr_ws`) only on the default path: `/` for Vite, `/_next/webpack-hmr` and `/_next/hmr` for Next.js. The daemon does not read your Vite or Next.js config. With a custom Vite `base` or hot-reload path, or a Next.js `basePath` or `assetPrefix`, hot reload works as before, but its sockets count as `stateful_ws`.
- At most four starts or runs, and four stops or removals, happen at the same time. Up to 40 more of each kind wait for their turn. A stop or removal cancels a start of the same preview that still waits. Other previews keep answering.
- Each request opens a new connection to the app, even when the browser reuses its own.
- About 400 connections to previews can be open at a time. The daemon raises its limit on open files to 1024 and keeps some for its own work. When no place is left, connections that only wait for their next request are closed first, then silent requests whose client has left, such as the event stream of a closed browser tab. After that, new ones are closed at once, and `bdev status` says why. With a lower hard limit there are fewer: 80 with 256 files. A daemon that may already open more than 1024 files keeps that limit and takes more connections.
- Apps inherit that limit. On a Mac, where a shell usually has 256, an app sees a soft limit of 1024 open files.
- `bdev list` and the events can be late about an app that stops working while nobody uses it: about a second with one or two apps, and up to about 4 seconds with eight. Requests, `bdev start` and `bdev run` check the app themselves, so they do not wait for that.
- If a disk hangs without an error, `bdev list`, `status`, `inspect`, `logs` and the state and diagnostics requests can block all previews until it answers.
- Control requests over HTTP and HTTPS cannot use chunked transfer encoding. Their body can be at most 1 MiB and must arrive within 10 seconds.
- Over HTTP, `/v1/events` sends the saved events and then ends. Following new events works only on the control socket.
- On macOS, an app that listens on `::ffff:127.0.0.1` is not accepted. Java programs that bind to `127.0.0.1` may listen in this form.
- If a disk is unmounted and another disk without the checkout takes its place at the same path, the system can give it the same device number. `bdev` then treats the worktree as deleted, and its preview answers 410 from then on.

**Logs and diagnostics**

- `bdev logs <target>` shows the last 200 lines, or the last N with `--limit N`, up to 4,096 lines and 256 KiB.
- `bdev logs` shows `?` for every byte that is not valid UTF-8. The original byte is only in the log files.
- `bdev inspect` looks for hardcoded addresses only in the top folder of the checkout, and only in the first 128 KiB of a file.

**Local HTTPS**

- Only one of `bdev tls init`, `trust` and `untrust` can run at a time for a state directory. A second one fails at once with `TLS_BUSY`, also while the first one waits at a password window. `bdev tls status` always works.
- If you end `bdev tls trust` while a password window is open, the program behind the window may live on. `TLS_BUSY` then stays until you answer or close that window, and an answer still installs the certificate. Run `bdev tls untrust` afterwards to remove it.
- `bdev daemon start --tls` does not wait for a running `bdev tls` command. If it reads the certificates while they are being replaced, it can fail. Start it again.

**Local HTTPS on Linux**

- `bdev tls trust` only writes a copy of the certificate to `~/.local/share/ca-certificates` and shows how to import it: a `certutil` command for Chrome and Chromium, and the steps in the settings of Firefox. `bdev` never runs `certutil` and never opens the certificate database of a browser. The command needs the package `libnss3-tools`, `nss-tools` or `nss`.
- `bdev tls untrust` removes the copy and shows how to remove the certificate from the browser. Until you do that, the browser goes on trusting it.
- `bdev tls status` can only say that the copy is there. It does not know whether a browser trusts the certificate, and never says `trusted: true` for it.

**Local HTTPS on macOS**

- Installing trust in a real macOS login keychain has not been tested end to end.
- `bdev tls trust` and `untrust` can wait for a password window. Over SSH or without a desktop, nobody may see that window. Press Ctrl-C to end the command.
- macOS can leave this window open after the command has ended.

### Planned capabilities

The items below are target architecture and are not implemented yet:

- **Memory budgets.** Evict idle eligible servers under memory pressure while respecting pins, active requests, running jobs, and stateful sockets.
- **Service groups and strict isolation.** Orchestrate multi-service groups per worktree with intra-group URL resolution and verified browser context, database, Redis namespace, and queue destination isolation. The `bdev.json` parser, startup planner and URL resolution exist as a library ([docs/service-groups.md](docs/service-groups.md)), but no command uses them and groups do not run yet.
- **Preview grid UI and MCP server.** Expose the shared control and snapshot contract through a local `bdev.localhost` browser UI and a stdio MCP server.

## Requirements

To build and test:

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
python3 scripts/verify-install-script.py
```

## License

MIT. See [LICENSE](LICENSE). A built `bdev` also contains library code of Blood and, on Linux, small start files of glibc and GCC. [THIRD-PARTY.md](THIRD-PARTY.md) names them and their licenses.
