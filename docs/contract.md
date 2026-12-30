# Blood Localhost v1 contract

This document defines the `blood-localhost/v1` machine-readable contract published in [contracts/localhost-v1.schema.json](../contracts/localhost-v1.schema.json) and reported by `bdev contract --json`.

## Discovery document

Blood Localhost writes a pointer-only `discovery.json` file at `~/.local/state/blood-localhost/discovery.json`.

- Override the state directory only through the `BLOOD_LOCALHOST_HOME` environment variable (`$BLOOD_LOCALHOST_HOME/discovery.json`). Using one fixed override lets shells, editors, and GUI apps locate the same daemon without drifting on XDG variables.
- Write `discovery.json` atomically (`std.os.save_atomic` with synced durability) and restrict permissions to `0600`.
- Required fields are `schema` (`"blood-localhost/v1"`), `daemon_id`, `version`, `control_socket`, `ui_url`, and `capabilities`.
- `discovery.json` never stores credentials, secrets, `launch_nonce`, or cached service lists. Callers query the control socket or CLI for live state.

## Canonical service snapshot

Every preview and service returned by the CLI and control API uses the `ServiceSnapshot` object. Absent or unavailable measurements are serialized as explicit `null` values instead of fabricated zeroes.

### Shared token and counter grammar

All Localhost-minted opaque identifiers conform to the Blood DevTools opaque token grammar `^[A-Za-z0-9][A-Za-z0-9._~-]{0,127}$` (`prj_...`, `wt_...`, `prv_...`, `grp_...`, `svc_...`, `run_...`, `prun_...`, `dmn_...`) with no control characters or trailing newlines.

All durable 64-bit counters and cursors (`event_cursor`, `log_cursor`) use canonical `DecimalU64` strings matching `^(0|[1-9][0-9]{0,19})$` with value `<= 18446744073709551615`. Numeric 64-bit counters (`generation`, `expected_generation`, `waited_ms`, `last_wake_ms`, and integer metrics) enforce `0 <= value <= 18446744073709551615`. Optional ports in `ui_url`, `url`, and `https_url` must be in `1..65535` with no leading zeroes.

### Identifiers

- `schema`: always `"blood-localhost/v1"`.
- `daemon_id`: opaque identifier (`dmn_...`) for the owning daemon or registry state store.
- `event_cursor`: canonical `DecimalU64` monotonic event sequence.
- `project_id`: canonical installation/clone repository ID (`prj_...`) bound to the canonical realpath of the Git `common_dir`. Two clones of the same remote always receive distinct `project_id` values. Two linked worktrees sharing a `common_dir` share one `project_id`.
- `worktree_id`: opaque random persisted ID (`wt_...`) anchored in `<git_dir>/blood-localhost-worktree-id` (never in the tracked working tree) and corroborated by the canonical worktree path and directory `(dev, inode)` identity.
- `worktree_path`: canonical absolute path of the registered Git worktree root.
- `preview_id`: opaque persisted ID (`prv_...`) that stays stable across branch switches, commits, sleep/wake cycles, inner-port reassignments, and restarts.
- `group_id`: opaque ID (`grp_...`) shared by all services registered in the same worktree service group.
- `service_id`: opaque ID (`svc_...`) unique to one `(worktree_id, service_name)` entry.
- `service_name`: logical service name (`"default"` for a single-service preview, or a named service such as `"web"` or `"api"`).
- `run_id`: opaque ID (`run_...`) for the logical activation or experiment across sleep/wake cycles.
- `process_run_id`: opaque ID (`prun_...`) for the current OS process incarnation, or `null` when no process is running.
- `generation`: unsigned 64-bit monotonic lifecycle mutation counter projected from internal kernel `bdev.kernel.Revision` (increments on irreversible `Draining -> Stopping`, worktree relocation, orphaning, and worktree removal). Distinct from both `process_run_id` / internal `Incarnation` and Git `revision` metadata (`{ branch, head_sha, detached, unborn, dirty, observed_at }`).
- `scenario_id`, `checkpoint_id`, `fork_id`, `verification_id`: nullable optional companion IDs (`null` when unused).

`launch_nonce` is strictly private to the internal store and child process environment. It must never appear in any public JSON payload, schema property, log tail, or HTTP header.

### Hostnames and routing

- Control UI host: `bdev.localhost`.
- Default single-service preview host: `p-<preview_token>.bdev.localhost`.
- Named service host: `<service_slug>-<preview_token>.bdev.localhost`.
- Every DNS label uses lowercase `[a-z0-9-]`, stays within 63 characters, never begins or ends with `-`, and never contains `--` at positions 3 and 4 (0-indexed 2 and 3).
- Routing performs an exact lookup against the host table. Blood Localhost never parses IDs back out of hostnames.

### Git revision metadata

`revision` records `{ branch, head_sha, detached, unborn, dirty, observed_at }`:

- `branch` is `null` for detached HEAD and nullable for unborn or removed worktrees.
- `head_sha` is `null` for an unborn branch (fresh `git init` with no commits) or removed worktree.
- `detached` and `unborn` are mutually exclusive.
- `observed_at` is an RFC 3339 UTC timestamp.
- Mutable branch metadata refreshes live when checking out or renaming branches while `project_id`, `worktree_id`, `preview_id`, and `host` remain unchanged.

### Lifecycle states and readiness invariants

Valid `state` values are `"stopped"`, `"starting"`, `"ready"`, `"draining"`, `"sleeping"`, `"failed"`, `"orphaned"`, and `"removed"`.

- `ready` is `true` only when `state == "ready"`.
- `bdev run --json` and `bdev start --json` print the service on stdout even when the app did not become ready. The exit code is then `1`, stderr is empty, and `failure` gives the reason. An `error` object on stderr means that there is no service to show.
- `"stopped"`, `"starting"`, `"draining"`, `"sleeping"`, `"failed"`, `"orphaned"`, and `"removed"` must always set `ready: false`.
- A running service that fails a later check returns to `"starting"` with a `failure` that gives the reason. It keeps its process, port and launch record, and becomes `"ready"` again when its checks pass. Open streams stay open, unless the process stays unverifiable for at least eight checks in a row over at least 10 seconds. Events are `service.not_ready` and then `service.ready`. If the reason changes in between, `service.not_ready` is sent again, once for each change; the event does not contain the reason, so read the service again after each one. An event that cannot be saved is not sent. A lost `service.ready` may be sent later, if the service still counts as ready in the same run. It is not sent once the daemon has recorded that the checkout was moved or removed. If that has just happened, the event can still be sent. A lost `service.not_ready` may be sent later, while the service is still not ready. `service.not_ready` can come just before `service.ready`. Events only say that something changed: read the service to know its state. A start whose process cannot be verified by its deadline is answered with `503 SERVICE_IDENTITY_UNREADABLE`. The service stays `"starting"` and still becomes `"ready"` when its checks pass.
- Stopping a service saves the decision first, then signals the process and waits for it to exit. `POST /v1/services/stop`, a start and a removal can be answered with one of these while that runs:
  - `409 SERVICE_STOP_PENDING`: another request is already stopping this service. The message names the process. Wait a few seconds and try again.
  - `503 SERVICE_STOP_UNCONFIRMED`: the process could not be verified, or its exit could not be confirmed. It may still be running. The message gives the PID and the reason. If the root process has exited, that is the PID of a process it left behind. The service stays `"draining"`, gets no traffic, and keeps its process, port and launch record. The daemon tries again about every two seconds, and an explicit stop or removal tries again at once. A removal stays in force: the host answers `410 WORKTREE_REMOVED` while the old process is still being stopped.
- `503 LAUNCH_NOT_RECORDED` answers a start whose app was started, but whose launch could not be written to the state directory. The message names the service, the process and the cause. The daemon stops the app and keeps its port until the exit is confirmed, also while the state directory still cannot be written. Then the service is `"failed"` with the same code. As long as the state directory cannot be written, every start, stop and removal gets `500 STORE_IO`. Once it can be written again, and until the app has ended, a start gets `409 SERVICE_STOP_PENDING`. If the daemon itself crashes before it has saved anything about this launch, the next daemon treats it like any other interrupted start: it may serve the app, and if the app and its log writer have ended, it clears the launch intent, and the service keeps the state and the failure that were saved before this start. If that daemon finds only the log writer, or cannot list the processes, the service becomes `"orphaned"` with `LAUNCH_ORPHANED` and its port stays reserved. That can also replace a `"failed"` that was already saved, if the crash came before the launch intent was cleared. `bdev remove` and a new `bdev run` of the checkout then work on another port. If the process turns out to be someone else's, it is not signaled, and the service becomes `"orphaned"`.
- `409 SERVICE_LAUNCH_UNRESOLVED` answers a start, a stop or a removal when an earlier start was interrupted and `bdev` does not know whether its app runs. Run `bdev daemon stop`. The next daemon looks for the app when it starts.
- `bdev daemon stop` reports success only when the daemon process has ended and no app it kept a launch for is found running. It fails with a nonzero exit in two cases:
  - `DAEMON_STOP_INCOMPLETE`: the daemon has ended, but the listed apps may still be running, or could not be checked.
  - `DAEMON_STOP_TIMEOUT`: the daemon had not ended in time. The wait is 10 seconds plus 6 seconds for each app, 60 seconds at most. The message lists the daemon and the apps that still run.
- Public `"draining"` projects two distinct internal kernel states and does not guarantee cancellability:
  - Internal `Draining` is a reversible pre-signal drain window (`ready: false`, `process` preserved). An incoming normal request cancels the drain back to `"ready"` while preserving valid leases of the same process incarnation.
  - Internal `Stopping` is an irreversible termination phase (`ready: false`, incremented `generation` from internal `bdev.kernel.Revision`, `process` preserved until confirmed OS exit). An incoming normal request cannot cancel `Stopping`. If the service is stopping in order to sleep, the request waits for the next process incarnation, unless the service is not restartable, in which case it gets `503` at once. If the service was stopped by hand or is stopping after a failure, the request gets `503` at once.
- Public `"starting"` projects three distinct internal kernel states, all with `ready: false`:
  - Internal `Starting` is a launch on its way to its first `"ready"`. A page request waits for it.
  - Internal `ListenerLost` is a running app whose process is verified while its port has no listener, another process's listener, or one that cannot be read. The app is not stopped and keeps its port, and it becomes `"ready"` again by itself once its listener and the readiness probe both pass. On Linux, a process below the app whose open files cannot be read, such as one that made itself non-dumpable, does not matter while readable processes of the app hold every listening socket on the port. The listener counts as one that cannot be read if one of these sockets has no readable holder in the app, or if an unreadable process of the same user is in the app's process group but not known to belong to the app, for example because its parent has ended. A socket that belongs to another user or that a readable process outside the app holds is another process's listener.
  - Internal `RootUnreadable` is a launch whose process cannot be identified right now. That proves nothing, so it is never signaled, never chosen for eviction, and never orphaned because of time or the number of failed checks, and it keeps its port. An explicit stop is refused with an error, and a removal sends its signal after the next check that identifies the process. When a check identifies it, it continues as `ListenerLost`. A start that is still unreadable at its deadline waits here and is not a startup timeout.
  - In the last two, a page request gets `503` at once instead of waiting, and so does a request that was accepted and had sent nothing upstream yet. Streams that are already open stay open. They are cut off only when the process stays unreadable for at least 8 checks in a row and at least 10 seconds.
- The internal states above belong to the lifecycle kernel (`src/kernel/`). The daemon does not run the kernel and does not implement these rules yet, so the kernel's tests and proofs do not cover what the daemon does.
  - Kernel only: a running app whose main process has ended while a verified process of it still runs goes to `ListenerLost`, or stays in `Draining` with its route closed. Requests that sent nothing yet get `503`, also while a stop is under way. It keeps its port, launch record and memory, nothing is signaled without a stop, a removal or an expired drain, and it never becomes `"ready"` again. The daemon does something else today: if such an app was `"ready"`, it reports the service as `"orphaned"`.
- `"orphaned"` means the process was confirmed to be a different one, or confirmed to be out of our control. A failed check alone never leads to it.
- `"stopped"` and `"failed"` services stay down until an explicit start. A page request to one gets `503` at once and starts nothing. `"stopped"` means a person stopped the service; `"sleeping"` means Blood Localhost put it to sleep.
- A page request to a `"sleeping"` service starts it and waits. If the service is not restartable, the request gets `503` instead and only an explicit start or wake brings the service back. The daemon does this too, see **Sleep and wake**.
- A page request during a launch (internal `Starting`) waits for that launch, bounded by its deadline. It never begins a second one. The daemon does this too:
  - The wait lasts at most the startup limit of the app plus 5 seconds, and never more than 60 seconds. It begins when the daemon has read the head of the request. After that time the answer is `503 SERVICE_NOT_READY`, and the start goes on. The usual check of the checkout before a request comes after the wait and has its own time limit.
  - If the start fails, the answer is `503 SERVICE_FAILED`. If a new start has already begun by then, it may be `503 SERVICE_NOT_READY`, because a request waits for one start only. If the app is stopped meanwhile, it is `503 SERVICE_NOT_READY`. A removal gives the same until the app has ended, and `410 WORKTREE_REMOVED` from then on. If its checkout is gone when the app is ready, it is `410 WORKTREE_REMOVED`. A stop of the daemon ends the wait too, and the request may then lose its connection without an answer.
  - At most 32 requests can wait for one app and 96 for all apps together. HTTP and HTTPS count together. With few open files it is at most half of the places for connections to previews (see **Open files**), rounded down, but at least one: 40 of 80 with 256 files. With 1024 files it is 96 of 416. The other places are never taken by requests that wait for a start. The next one gets `503 DAEMON_BUSY` with `Retry-After: 1` and does not wait.
  - Nothing of the request goes to the app before the app is ready, and it is sent once at most.
  - A WebSocket does not wait. During a start it gets `503`.
  - When the daemon sees that a waiting client has left, the place is free again. If the client has sent more than 64 KiB, the daemon may not notice, and the place can stay taken until the wait ends.
- Allowlisted hot-module-replacement WebSocket upgrades, and the background HTTP probes an open tab sends while that socket is down, are refused while `"draining"` (both internal `Draining` and `Stopping`), `"sleeping"`, `"stopped"`, `"starting"`, or `"failed"` so open browser tabs never cancel drains or trigger wake loops.
- `"stopped"`, `"sleeping"`, and `"removed"` must set `process: null`, `process_run_id: null`, and `readiness: null`.
- `"ready"` must provide a non-null `process_run_id`, non-null `process`, and non-null `readiness` where `process_verified`, `listener_verified`, and `probe_passed` are all `true`.
- `"failed"` must provide a non-null `failure` object.
- `"removed"` is a permanent tombstone (`410 WORKTREE_REMOVED`). Deleting a nested worktree inside a parent repository marks the entry `removed` and never falls back to the parent repository. Creating a new checkout at the same path requires a new registration and never resurrects a tombstoned route.
- A route becomes `removed` only when it is certain that its checkout is gone. Requests, the check at daemon start, `bdev resolve` and `bdev list` use the same rule:
  - **Gone (`410`).** Another folder on the same device took the path of the checkout or of its Git folder, the Git folder no longer has the registered ID file, the checkout is an empty folder, or the checkout or its Git folder is missing. A missing folder counts only if its parent (or, if Git's `worktrees` folder is gone too, the nearest folder left up to the one that contains the repository) is still on the device that held it.
  - **Not certain (`503 WORKTREE_METADATA_UNAVAILABLE`).** A folder or its metadata cannot be read, the path is on another device (a disk may not be mounted), the parent folder is missing too, Git has the missing worktree marked as locked, or only `.git` is missing from a checkout that still has files. Nothing is saved, and the route works again once the folder is back. If the folder is gone for good, `bdev remove <preview_id>` ends the route. The message says so.
  - **Same checkout, new device number.** After a restart or a new mount, a folder can have another device number. If its file number and the registered ID file still match, bdev saves the new number and keeps the preview ID and URL. Without the ID file (a read-only Git folder) that cannot be proven and the route stays at `503` until `bdev remove`.
- A daemon checks every registered checkout once when it starts. Until the check of a service is done, its route answers `503`. Checkouts on different devices are checked separately, up to three devices at a time, so one mount that hangs does not hold up the others.

### Sleep and wake

The daemon stops an app that nobody has used for a while, and starts it again for the next page request.

- **Which apps.** Vite and Next.js apps sleep after 30 minutes, also if they were saved by a `bdev` that did not know sleep. Every other app never sleeps. `bdev run --sleep-after 90s` sets another time in whole seconds, for any app, and `--sleep-after off` turns sleep off. In `POST /v1/services/run` this is `sleep_after_ms`, with `0` for off. It is saved with the service, and a later `bdev run` without the option goes back to the default. Services that are pinned or not restartable never sleep. `bdev status` and `bdev inspect` show the time of each app that can sleep, as the diagnostic `SLEEPS_WHEN_IDLE`.
- **What counts as use.** Only requests that go to the app through a proxy, for as long as they are open: pages, uploads, event streams and WebSockets. So an open page keeps its app awake through its hot-reload connection. Requests to `bdev` itself do not count, such as `bdev status` or `bdev logs -f`, and neither do connections that go to the port of the app directly.
  - Known limit: work that an app does without an open request does not count, because the daemon cannot see it. Give such an app a longer time or `--sleep-after off`.
  - Known limit: once a client has ended its side of the connection, its request keeps the app awake only while bytes still move. The app sleeps at the earliest after its idle time has passed since the last byte and since the client ended its side, and the request is then cut off with a `502` or a closed connection. The daemon cannot tell a client that has left from one that still waits in silence. A longer time or `--sleep-after off` helps here too.
- **When the time begins.** When the app becomes ready, and again when its last open request ends. It is kept in memory only, so after a new start of the daemon, or after a time in which the app was not ready, it begins again.
- **Going to sleep** is a normal stop, with `SIGTERM` first. The service is `"draining"` until the app has ended and then `"sleeping"`, with the event `service.sleeping`. A daemon that ends or crashes in between does not change that. An app that has ended by itself just before is `"failed"` with `SERVICE_EXITED`, as at any other time.
- **Waking.** The first page request to a sleeping app begins one start. All requests that arrive until the app is ready wait for that start, under the limits for requests that wait for a launch. A request that arrives while the app is still being stopped waits for the end of the stop first, and its waiting time is longer by the time that a stop may take, still at most 60 seconds. Each request goes to the app once at most, also a write.
  - WebSockets, and the requests with which a page that lost its hot-reload connection asks whether the app is back (`Accept: text/x-vite-ping`, and `/_next/webpack-hmr`, `/_next/hmr` and `/_next/turbopack-hmr`), wake nothing. They get `503 SERVICE_SLEEPING`, or `503 SERVICE_NOT_READY` while the app is being stopped.
  - If the start fails, the waiting requests get `503 SERVICE_FAILED`, with the cause and the commands for the log and for a new start. The service is then `"failed"`, and no later page starts it. If nothing could be started at all, for example because the folder of the app is missing, it stays `"sleeping"`, and the next page tries again.
- **A stop by a person wins.** `bdev stop` on a sleeping app makes it `"stopped"`. On an app that is just going to sleep, it answers once the app has ended, and the service is `"stopped"` too. No page starts it after that. `bdev start` works on a sleeping app. While the app is being stopped, it gets `409 SERVICE_STOP_PENDING`.
- **Older versions.** A `bdev` from before this cannot read state that this version has saved with a service. It fails with `STORE_CORRUPT`, names the file and changes nothing.
- The daemon asks two functions of the lifecycle kernel here, `decide_admission` for a request to a sleeping app and `keep_running_reasons` for what must keep running. It does not run the kernel, and the proofs do not cover the daemon. It differs in one point on the careful side: in the kernel an open hot-reload connection never keeps an app awake, and here it does.

### Process, metrics, eviction, isolation, wait, and guards

- `process`: `{ pid, pgid, start_unix, start_usec }` or `null`.
- `metrics`: `{ memory_bytes, cpu_ns, cpu_percent, active_http, active_sse, hmr_ws, stateful_ws, running_jobs }`. Every field is nullable; unavailable readings are `null`.
  - `memory_bytes`, `cpu_ns` and `cpu_percent` cover the app's whole process tree: the started process, every process that carries its launch marker, and their descendants. A process with the marker counts as the app's if it did not start before the app's started process, also when it got the marker by copying the environment. The daemon measures all running apps about every 5 seconds.
  - A value that is not certain is `null`, never `0` and never a partial sum. That is so before the first scan, when a process of the tree cannot be read, and when no process is left. If the system still reports that the unreadable process has ended (macOS), it has no memory any more: `memory_bytes` stays known, unless the scan saw a living child of it that cannot be linked to an app. On Linux with `hidepid` that is not reported, and `memory_bytes` stays `null`.
  - `memory_bytes` is the memory that the app is responsible for. The two systems count it differently, so do not compare a number from one with a number from the other:
    - Linux: `Pss + SwapPss` of `/proc/<pid>/smaps_rollup`. A page that several processes share is divided among them, so the sum over all apps counts it once. Swapped-out memory is included.
    - macOS: the physical footprint, which Activity Monitor shows as "Memory". It includes compressed and swapped memory and leaves out most memory that is only mapped from files, such as program code.
    - On Linux, an app's number can change when other apps start or stop, because shared pages are then divided differently. Stopping an app frees less than its number: the pages it shared stay in use.
  - `cpu_ns` is the CPU time of the processes that run now, plus the time of ended children that their parent has collected, plus the time of ended processes that nobody has collected yet and whose parent is in the app's tree. It goes down when an ended process is not collected by a process in the tree, for example by PID 1 instead.
  - `cpu_percent` is the CPU use between the last two complete scans of the same launch. `100` is one full core, so it can be higher. It is `null` until there are two, after a restart, and when the time of an ended or newly found process cannot be placed in the interval.
  - Known limit: a process without a readable launch marker that has left the app's process group, and whose parent ended before the daemon first saw it, cannot be linked to the app. It is not counted, and the value is not `null`. The same is true for a new process of the app that the daemon cannot read at all, if neither its marker nor its parent can be read (Linux: `/proc` mounted with `hidepid`, or a process name that is not valid UTF-8).
  - Known limit: when a process is handed to PID 1 and ends, its CPU time is lost to the app, and that interval has no `cpu_percent`. If the app collected many short-lived workers in the same interval, their time can hide the loss. `cpu_percent` is then too low by that amount.
  - Known limit on Linux: if a process cannot be read at all, its start time is unknown too. If it has the PID of a process that an app had at the last scan, the app's values are `null` for as long as it runs, even if the PID was given to a foreign process.
  - Known limit: if the system clock is set back between the start of a process and the start of its child, the child looks older than its parent and is not linked through it.
  - The lifecycle kernel (`src/kernel/`) calls its memory numbers "rss". They are meant to be `memory_bytes`. The daemon does not run that kernel yet.
  - `active_http`, `active_sse`, `stateful_ws` and `hmr_ws` count the requests that are open to the running app through the HTTP and HTTPS proxy, each in exactly one of them. A connection that goes straight to the app's own port is not counted. All four are `null` unless the app is `"ready"`, and start at `0` with every launch.
    - A request counts from the moment the proxy may send it to the app until its exchange has ended. Before that, for example while it waits for the start of the app, it does not count, and a request that never gets that far never does. A connection that is open without a request does not count either.
    - `active_sse` counts answers of the app with `Content-Type: text/event-stream`, from the head of the answer on. `active_http` counts everything else that is not an open WebSocket.
    - Requests to `bdev` itself, such as `bdev logs -f` or its event stream, do not count, and neither do its own readiness checks.
    - Known limit: a client that leaves in the middle of an answer can look like one that has only finished sending. If the app is silent at that moment, the request counts until the app sends more or ends it, or until its place is needed for a new connection (see **Open files**).
  - A WebSocket counts as `hmr_ws` only if all of this holds: the adapter is Vite or Next.js, the path is that adapter's default hot-reload path (Vite: `/`, Next.js: `/_next/webpack-hmr` or `/_next/hmr`), the app chose the right subprotocol (Vite: `vite-hmr` or `vite-ping`, Next.js: none), and there is exactly one `Origin`, equal to the preview's own address at the proxy that got the request: its scheme, its host name and the port of that proxy, even if `Host` has no port. The port may be left out only if it is 80 for HTTP or 443 for HTTPS. Every other WebSocket counts as `stateful_ws`, also one without `Origin`. The proxy forwards both kinds in the same way and refuses none because of its `Origin`.
  - A WebSocket counts until its connection through the proxy has ended. If only the app has closed it, it still counts until the client closes it too.
- `eviction`: `{ pinned, restartable, eligible, blockers }`. Pinned or non-restartable services cannot be eligible. Eligible services have an empty `blockers` list.
  - For a `"ready"` app, `blockers` names what it is in use for: `active_http`, `active_sse`, `stateful_ws` and `hmr_ws`, each if its count in `metrics` is not `0`. `"not_running"` is not among them. `bdev list` and `bdev status` show the same in words, such as `in use: 1 request, 2 hot reloads`.
  - An empty list does not say when `bdev` stops the app. An app that nobody uses is stopped only after its idle time, see **Sleep and wake**. `eligible` is always `false`.
- `isolation`: three-state model with `mode` (`"standard"` or `"strict"`), `verified`, resource IDs (`browser_context_id`, `database_id`, `redis_namespace_id`, `queue_destination_id`), and pairwise disjoint arrays `verified_resources`, `shared`, and `unknown`. In `"strict"` mode, `verified` may be `true` only when `shared` and `unknown` are both empty.
- `wait_result`: `{ schema, status, waited_ms, event_cursor, service, failure }` where `status` is `"ready"`, `"failed"`, or `"timed_out"`.
- `mutation_guard`: `{ expected_generation, expected_process_identity }` for optimistic concurrency checks before lifecycle mutations.
- `failure`: `{ code, stage, message, redacted_command, exit_code, signal, log_cursor, log_tail }` or `null`.

## HTTP correlation headers

When the proxy forwards traffic to an upstream preview server, it strips all inbound `x-bdev-*` headers (case-insensitively) from untrusted clients and injects authoritative correlation headers:

- `x-bdev-contract`: `"blood-localhost/v1"`
- `x-bdev-project-id`
- `x-bdev-worktree-id`
- `x-bdev-preview-id`
- `x-bdev-group-id`
- `x-bdev-service-id`
- `x-bdev-run-id`
- `x-bdev-process-run-id`
- `x-bdev-generation`
- `x-bdev-request-id`
- Optional companion headers: `x-bdev-scenario-id`, `x-bdev-checkpoint-id`, `x-bdev-fork-id`, `x-bdev-verification-id`
- Distributed tracing: W3C `traceparent` and `tracestate`

`x-bdev-launch-nonce` is forbidden and never emitted.

## Answers that come before the upload has ended

An app may answer a request before it has the whole body, for example with a `413`, or with a `202` and store the body afterwards. This holds for HTTP and HTTPS:

- The client gets the answer without waiting for the end of its upload. The rest of the body still goes to the app for as long as the app keeps its side of the connection open, however slowly it reads. There is no time limit for that, as for any other upload.
- An answer that comes while the upload runs says `Connection: close` only if the connection does end after it: if the app or the client asked for that, if the app speaks HTTP/1.0, if the end of the answer is marked by the end of the connection, or if the rest of the body is no longer taken. If the whole body reached the app and none of these cases holds, the connection can take the next request. If the upload broke off, the proxy closes the connection. It never sends the request again.
- An app gets no `Connection: close` in a request with a body. Some servers would stop reading once they have answered. The proxy finds the end of the answer by itself and then closes the connection to the app. An HTTP/1.1 app whose answer has neither a `Content-Length` nor chunks, and that closes only if it is told to, therefore keeps its client waiting. An app that answers, does not read the body and keeps its connection open takes the rest of the body for its next request, as it does without the proxy; such a request inside a body does not get the proxy's headers, and its answer reaches no client.
- Once the app has closed its side, or only its sending side, it gets no more of the body. The proxy ends its own sending side after the answer, over HTTPS with the TLS close message first. That message can be lost if the client does not read and its connection is full. Then it reads the rest of the body and drops it, so that a client which is still sending does not lose the answer. It stops when the body or the connection ends, after 1 second without data, and in any case after 2 seconds. Over HTTPS it cannot see where the body ends, so there it stops when the client closes or at one of the two limits. An app that closes only its sending side and still reads therefore gets only a part of the body: in a test 32 KiB over HTTP and 64 KiB over HTTPS of 2 MiB.
- A client that sent `Expect: 100-continue`, nothing of its body, and got no `100` before the answer is not waited for. An app that sends `100 Continue` has asked for the body, also if its answer is right behind it, so then the body still goes to the app.
- The request counts as in flight until its upload has ended. An app that stays connected and never reads keeps it in flight, as it would without the proxy, until the app closes or the client is gone. While the app takes nothing, the proxy looks about once a second whether the client's connection was reset. Then the request ends at the latest about 30 seconds later, unless the app goes on reading before that, because what has arrived may be the whole upload. Nothing else is noticed while the app takes nothing: a client that only ends its sending side has not left, and one that has read its whole answer and then closes can look the same. This holds once the request is on its way to the app. While a request still waits for the check of its checkout, a client that ends its sending side can count as gone, and its request then ends without an answer. The same holds for a request to the control API that waits for its answer.
- A WebSocket upgrade that announces a body, with a `Content-Length` above 0 or in chunks, gets `400` with the code `websocket-with-body`. The proxy does not look for its app, wake it or connect to it.
- A stop of the app or the daemon treats the rest of the upload like any other running upload.
- If the app resets its connection, its answer can be lost, as it can without the proxy.
- An error of the proxy itself for a request whose head it could read, such as `502` or `504`, reaches a client that is still sending in the same way: the rest of the body is read and dropped within the limits above. This does not hold yet for a head that is too long as the client sent it, or that the proxy cannot read: the connection may break before the client has the `400` or `431`.

## Control API access

- The Unix control socket answers only the user who owns the daemon. It needs no token.
- Over HTTP and HTTPS the control API answers on `bdev.localhost` only. Every request must send `X-Bdev-Control-Token` with the token from `<state_home>/control.token`, except `GET` and `HEAD` of `/v1/health` and `/v1/contract`. A missing, repeated or wrong token gets `403 INVALID_CONTROL_TOKEN`.
- Every method except `GET` and `HEAD` must also send the exact `Origin` of the control listener. A `GET` or `HEAD` may leave `Origin` out, but one that is sent must match. Anything else gets `403 INVALID_ORIGIN`.
- `GET /v1/control/token` answers over the Unix socket only.
- Over HTTP and HTTPS these checks need only the request head. A refused request gets its answer at once, whatever its body is, and the connection ends right after it. The daemon keeps nothing of that body. The limits for dropping it are the ones above.
- Over HTTP and HTTPS a body needs a `Content-Length` of at most 1 MiB, otherwise the answer is `400 UNSUPPORTED_TRANSFER_ENCODING` or `413 PAYLOAD_TOO_LARGE`. Send all of it within 10 seconds of the head. After that the daemon may answer `408 REQUEST_BODY_TIMEOUT`, also if the body arrived in time but could not be handled in time. After a `408` nothing was done.
- Over HTTP and HTTPS the answer to a `HEAD` has no body. Its `Content-Length` names the length of the body that was left out.
- A host that cannot belong to a preview, such as `127.0.0.1`, gets `403 INVALID_CONTROL_HOST` for a path under `/v1/` and `404 ROUTE_NOT_FOUND` for any other.
- `POST /v1/services/run` and `POST /v1/services/start` answer when the launch has ended. It can first wait for a worker, without a limit, and only then does the app's startup limit begin. A start uses the limit that the last run saved. Give the client enough time. If it gives up, the launch may still go on.
- Every other control request over HTTP and HTTPS may get `503 BUSY` once 60 seconds have passed. The message says whether the daemon had begun it. If not, it is not carried out. If so, the daemon still finishes it, unless the daemon itself ends.
- Four starts or runs and four stops or removals can happen at the same time. Up to 40 more of each kind wait for their turn, and further ones may get `503 DAEMON_BUSY`. All other requests, and the checks that a preview needs, have workers of their own, so they do not wait for running starts and stops to end.
- A stop or removal that is accepted wins over every start or run of the same preview that the daemon got before it. A launch that still waits for a worker does not begin and answers `409 LAUNCH_CANCELLED`, as does one in progress. A start or run that comes after the stop is carried out. If the stop still waits for its turn then, it may end the app of that launch too. A stop that is refused, for example with `409 SERVICE_STOP_PENDING` or because it names a process or a generation that is not there, cancels nothing. The exception is a stop that gets `404` or `410` because no live preview has the name, unless it also names a process or a generation. A stop that has begun to end an app cancels older launches also if it then ends with an error.
  - A waiting start is cancelled if its name meant the stopped preview when the stop began. The preview ID and the host always do, a branch or worktree ID only if it did not mean another live preview. A host counts in any case and with a dot at its end, a branch or an ID only as it is written. A start or run is also cancelled if the preview that it gets on its turn is the stopped one.
  - A stop by a name that is no preview ID, worktree ID or host of a preview, live or removed, and no branch of a live one cancels a waiting start by exactly that name. It also cancels a waiting run whose folder is on a branch with that name, and one of every checkout that has that worktree ID in its Git folder, also of a plain copy (`cp -R`).
  - A launch with the same service name is also cancelled if its checkout shares a trace with the record of the stopped preview, live or removed. One is enough:
    - the same folder;
    - the same path of the Git folder;
    - the same number (inode) of the Git folder. Unless both are linked worktrees, the device has to be the same too;
    - if both are linked worktrees, the worktree ID of the stopped preview in the Git folder of the launch's checkout. bdev writes only the first ID there.
  - So a stop can also cancel a launch of another preview. Nothing is started then, and the launch works when it is repeated. Examples are a copied linked worktree and its original, a new preview in the folder of an old one, a checkout that was registered again, and a new worktree whose Git folder got the number of a deleted one. The folder, the path and the number count both ways, the worktree ID does not. If a repository is copied together with its worktrees, a stop of the original cancels a waiting launch of the copy, which has the ID of the original in its Git folder. A stop of the copy, which got an ID of its own when it was registered, does not cancel one of the original.
  - The checkout counts as it is when the launch gets its turn. A change after that may no longer count for this launch.
  - If all of these traces changed while the launch waited, it may still start, for example after a move to another disk. A second stop ends it. A trace that is out of date in the record, such as a device number after a restart, counts as changed.
  - If a later stop was for a preview with the same service name, and the checkout of the waiting launch cannot be read, the launch answers `503 WORKTREE_METADATA_UNAVAILABLE` and does not start, unless its name already cancels it. A run in a folder that is no Git checkout gets the same answer then. A new try works once the checkout can be read.
- The control socket serves 128 connections at a time, and fewer if the daemon may open fewer than 512 files. Of the 128, waiting and running starts and stops leave at least 40 free. With fewer, less than 40 may stay free, or none. Further clients wait until one is free. Connections that send nothing or follow the event stream count too, so if those have all places, others wait until one ends.
- **Open files.** At its start the daemon raises its own soft limit on open files to 1024, or to the hard limit if that is lower. It never lowers a limit and never changes the hard one. Apps and their log writers inherit it. So on a Mac, where a shell usually has 256, an app sees a soft limit of 1024.
  - Each connection to a preview counts as two files. The daemon keeps 192 files for itself: 128 for clients of the control socket and 64 for its own work. The rest is for connections to previews, HTTP and HTTPS together, which makes 416 of them with a limit of 1024. With a limit below 512 the daemon keeps 3 of every 8 files, and at least 40. That makes 80 connections and 32 clients of the control socket with 256 files. However few files there are, one connection and 8 clients are allowed, but the files may not be enough for them.
  - When no place is left, a new connection first takes that of the connection that has waited longest for its next request on the same port. One that never sent a request counts only after 10 seconds. WebSockets, uploads that the app has not taken yet, and requests whose client is still connected are never ended for this. A request that a client sends on a waiting connection can get no answer if the daemon closes that connection before it has read the request. If the daemon is held up, for example by a slow disk, that time is longer.
  - If there is none, a request on the same port whose client has left makes room. The daemon sees this for a silent app too, for example for the event stream of a closed browser tab, but it looks only when no place is left. A client that has reset its connection goes first. Then comes the request in which nothing has moved for the longest time, at least 10 seconds, and whose client has ended its sending side. Such a client may still wait for the answer: it then loses its connection, without an answer or in the middle of one. The connection to the app is closed as well.
  - If there is none of these either, the daemon closes the new connection at once, without an HTTP answer. For one minute after that, `bdev status`, `bdev inspect` and `GET /v1/diagnostics` show the warning `OPEN_FILES_SHORT`. It names the app with the most open requests, if there is one. `bdev status --json` stays a plain service list. `GET /v1/diagnostics?scope=daemon` returns only what concerns the daemon itself.
  - If the daemon or the system has no file left at all, new clients wait, and the daemon tries again about every 100 milliseconds. On macOS each such try can instead end the connection of one waiting client without an answer. The same warning is shown then.
- A daemon stop needs no free worker, so its answer does not wait for running starts and stops to end. Requests that still wait then are not carried out and may get `503 DAEMON_BUSY`. Another daemon stop among them may be answered like the first. Any request that has no answer yet, or that comes later, may lose its connection without one.
- If a client closes its HTTP connection, or only its sending side, before the answer, the daemon may close the connection. The request may still be carried out.

## Local TLS commands

`bdev tls init`, `trust` and `untrust` hold one exclusive lock per state directory, on `tls/tls.lock`, from their first read to their last write. They never wait for it: a second command fails with `TLS_BUSY` and changes nothing. The programs they start inherit the lock, so it also outlives a killed `trust` for as long as its password question can still install the certificate. The file is never deleted. `bdev tls status` and the daemon take no lock.

`bdev tls init --renew` fails with `TLS_CA_KEY_MISMATCH` and changes nothing if `ca.key.pem` is not the key of `ca.pem`.

## Cross-project interoperability

Blood Localhost aligns directly with Blood DevTools (`bdev.contract` `1.0.0` and `bdev.run-trace-linkage/1.0.0-rc1`) and Blood Time Machine so records join with zero translation layer:

- **Standalone operation.** Blood Localhost (`bdev`) runs completely standalone with no dependency on Blood DevTools. When DevTools is absent, optional companion IDs (`scenario_id`, `checkpoint_id`, `fork_id`, `verification_id`) remain `null`.
- **Binary naming.** Blood Localhost ships the `bdev` binary and Blood DevTools ships `bdev-devtools`, so both binaries coexist on `PATH` without collision.
- **Disjoint state namespace.** Blood Localhost keeps all persistent state under `~/.local/state/blood-localhost/` (or `$BLOOD_LOCALHOST_HOME`), never overlapping with DevTools or Time Machine directories.
- **Identity ownership and `bdev.run-trace-linkage/1.0.0-rc1`.** Blood Localhost owns `project_id`, `worktree_id`, `preview_id`, `group_id`, `service_id`, `run_id`, and `process_run_id`. Proxy-correlated HTTP traffic emitted to DevTools uses `evidence_source: "localhost_request"`, string `request_id`, and `x-bdev-contract: blood-localhost/v1`, joining through the shared `x-bdev-*` headers and opaque token IDs without relying on ephemeral loopback ports or wall-clock timestamps.
- **Pinned DevTools schema and companion fixture.** [contracts/vendor/devtools-run-trace-linkage-1.0.0-rc1.schema.json](../contracts/vendor/devtools-run-trace-linkage-1.0.0-rc1.schema.json) pins `contracts/run-trace-linkage.schema.json` from `krishhgg/blood-devtools` at commit `c41acd2224af84a28bf53719d65d971dbeaad7a2` (SHA-256 `8101fa961966364bdbd48cf9b9d93a123334d9f68d2435a1e5bce4bf17383d54`). [contracts/examples/valid/devtools-localhost-event.json](../contracts/examples/valid/devtools-localhost-event.json) is a full `IngestEventEnvelope` derived from [contracts/examples/valid/service-snapshot-ready.json](../contracts/examples/valid/service-snapshot-ready.json), validated directly against the vendored Draft 2020-12 schema alongside exact field-parity checks and negative fixture [contracts/examples/invalid/devtools-localhost-event-bad-envelope.json](../contracts/examples/invalid/devtools-localhost-event-bad-envelope.json).
- **Schema version negotiation.** Passing an unknown `--schema-version` to `bdev contract` (or sending an unsupported schema version to a companion consumer) exits nonzero with error code `UNSUPPORTED_SCHEMA_VERSION` listing supported versions (`["blood-localhost/v1"]`).

## Worktree identity relocation and copy protection

- **Read-only repositories.** If `<git_dir>` is read-only and `<git_dir>/blood-localhost-worktree-id` cannot be created, registration succeeds in registry-only mode (`anchor_written: false`) using canonical paths and directory `(dev, inode)` metadata.
- **Atomic anchor publication across registries.** First-time checkout anchor creation uses atomic create-if-absent (`link(2)` with `EEXIST` read-back) so concurrent registrations targeting different `--state-dir` registries converge on one winning `worktree_id` without clobbering.
- **Legitimate `git worktree move`.** A linked worktree retains its `<git_dir>` inside `<common_dir>/worktrees/<name>` and updates `<git_dir>/gitdir` to point to the moved checkout. Blood Localhost verifies the `<git_dir>/gitdir` backlink, persisted anchor, and admin directory identity before preserving `project_id`, `worktree_id`, `preview_id`, `service_id`, and `host`. If a linked worktree is deleted with `git worktree remove` and a new worktree reuses the same `<git_dir>` basename without a matching anchor and directory identity, the old registration is tombstoned and the new worktree receives fresh IDs.
- **Defeating `cp -R`.** Copying a standalone repository duplicates `<git_dir>/blood-localhost-worktree-id`. Copying a linked worktree leaves both checkouts pointing at the original `<git_dir>` whose `gitdir` backlink still targets the original checkout. Blood Localhost checks the backlink before ever touching an admin directory, mints a fresh registry-only identity for a copied linked worktree without altering the original anchor, and mints a fresh identity for a copied standalone repo.
- **Transient permission or metadata errors.** Temporary `EACCES` or metadata read failures preserve the registration and identity with a transient `WORKTREE_METADATA_UNAVAILABLE` diagnostic instead of creating a permanent `removed` tombstone. Only confirmed absence or verified replacement tombstones a route, as described under `"removed"` above.
