# Blood Localhost v1 contract

This document defines the `blood-localhost/v1` machine-readable contract published in [contracts/localhost-v1.schema.json](../contracts/localhost-v1.schema.json) and reported by `bdev contract --json`.

## Discovery document

Blood Localhost writes a pointer-only `discovery.json` file at `~/.local/state/blood-localhost/discovery.json`.

- Override the state directory only through the `BLOOD_LOCALHOST_HOME` environment variable (`$BLOOD_LOCALHOST_HOME/discovery.json`). Using a single fixed override lets shells, editors, and GUI apps locate the same daemon without drifting on XDG variables.
- Write `discovery.json` atomically (`std.os.save_atomic` with synced durability) and restrict permissions to `0600`.
- Required fields are `schema` (`"blood-localhost/v1"`), `daemon_id`, `version`, `control_socket`, `ui_url`, and `capabilities`.
- `discovery.json` never stores credentials, secrets, `launch_nonce`, or cached service lists. Callers query the control socket or CLI for live state.

## Canonical service snapshot

Every preview and service returned by the CLI and control API uses the `ServiceSnapshot` object. Absent or unavailable measurements are serialized as explicit `null` values instead of fabricated zeroes.

### Identifiers

- `schema`: always `"blood-localhost/v1"`.
- `daemon_id`: opaque identifier for the owning daemon or registry state store.
- `event_cursor`: unsigned 64-bit monotonic event sequence encoded as a decimal string (`^[0-9]+$`).
- `repo_id`: opaque persisted ID bound to the canonical realpath of the Git `common_dir`. Two clones of the same remote always receive distinct `repo_id` values. Two linked worktrees sharing a `common_dir` share one `repo_id`.
- `worktree_id`: opaque random persisted ID anchored in `<git_dir>/blood-localhost-worktree-id` (never in the tracked working tree) and corroborated by the canonical worktree path and directory `(dev, inode)` identity.
- `worktree_path`: canonical absolute path of the registered Git worktree root.
- `preview_id`: lowercase alphanumeric opaque ID (`[a-z0-9]+`) that stays stable across branch switches, commits, sleep/wake cycles, inner-port reassignments, and restarts.
- `group_id`: opaque ID shared by all services registered in the same worktree service group.
- `service_id`: opaque ID unique to one `(worktree_id, service_name)` entry.
- `service_name`: logical service name (`"default"` for a single-service preview, or a named service such as `"web"` or `"api"`).
- `run_id`: opaque ID for the logical preview run.
- `launch_id`: opaque ID for the current OS process launch, or `null` when no process is running.
- `generation`: unsigned 64-bit counter incremented on every lifecycle mutation.
- `fork_id`, `checkpoint_id`, `scenario_run_id`: nullable companion tool IDs (`null` when unused).

`launch_nonce` is strictly private to the internal store and child process environment. It must never appear in any public JSON payload, schema property, log tail, or HTTP header.

### Hostnames and routing

- Control UI host: `bdev.localhost`.
- Default single-service preview host: `p-<preview_id>.bdev.localhost`.
- Named service host: `<service_slug>-<preview_id>.bdev.localhost`.
- Every DNS label uses lowercase `[a-z0-9-]`, stays within 63 characters, never begins or ends with `-`, and never contains `--` at positions 3 and 4 (0-indexed 2 and 3).
- Routing performs an exact lookup against the host table. Blood Localhost never parses IDs back out of hostnames.

### Git revision metadata

`revision` records `{ branch, head_sha, detached, unborn, dirty, observed_at }`:

- `branch` is `null` for detached HEAD and nullable for unborn or removed worktrees.
- `head_sha` is `null` for an unborn branch (fresh `git init` with no commits) or removed worktree.
- `detached` and `unborn` are mutually exclusive.
- `observed_at` is an RFC 3339 UTC timestamp.
- Mutable branch metadata refreshes live when checking out or renaming branches while `repo_id`, `worktree_id`, `preview_id`, and `host` remain unchanged.

### Lifecycle states and readiness invariants

Valid `state` values are `"stopped"`, `"starting"`, `"ready"`, `"draining"`, `"sleeping"`, `"failed"`, `"orphaned"`, and `"removed"`.

- `ready` is `true` only when `state == "ready"`.
- `"stopped"`, `"starting"`, `"draining"`, `"sleeping"`, `"failed"`, `"orphaned"`, and `"removed"` must always set `ready: false`.
- `"stopped"`, `"sleeping"`, and `"removed"` must set `process: null`, `launch_id: null`, and `readiness: null`.
- `"ready"` must provide a non-null `launch_id`, non-null `process`, and non-null `readiness` where `process_verified`, `listener_verified`, and `probe_passed` are all `true`.
- `"failed"` must provide a non-null `failure` object.
- `"removed"` is a permanent tombstone (`410 WORKTREE_REMOVED`). Deleting a nested worktree inside a parent repository marks the entry `removed` and never falls back to the parent repository. Creating a new checkout at the same path requires a new registration and never resurrects a tombstoned route.

### Process, metrics, eviction, isolation, wait, and guards

- `process`: `{ pid, pgid, start_unix, start_usec }` or `null`.
- `metrics`: `{ rss_bytes, cpu_ns, cpu_percent, active_http, active_sse, hmr_ws, stateful_ws, running_jobs }`. Every field is nullable; unavailable readings are `null`.
- `eviction`: `{ pinned, restartable, eligible, blockers }`. Pinned or non-restartable services cannot be eligible. Eligible services have an empty `blockers` list.
- `isolation`: three-state model with `mode` (`"standard"` or `"strict"`), `verified`, resource IDs (`browser_context_id`, `database_id`, `redis_namespace_id`, `queue_destination_id`), and pairwise disjoint arrays `verified_resources`, `shared`, and `unknown`. In `"strict"` mode, `verified` may be `true` only when `shared` and `unknown` are both empty.
- `wait_result`: `{ schema, status, waited_ms, event_cursor, service, failure }` where `status` is `"ready"`, `"failed"`, or `"timed_out"`.
- `mutation_guard`: `{ expected_generation, expected_process_identity }` for optimistic concurrency checks before lifecycle mutations.
- `failure`: `{ code, stage, message, redacted_command, exit_code, signal, log_cursor, log_tail }` or `null`.

## HTTP correlation headers

When the proxy forwards traffic to an upstream preview server, it strips all inbound `X-Blood-*` headers from untrusted clients and injects authoritative correlation headers:

- `X-Blood-Contract`: `"blood-localhost/v1"`
- `X-Blood-Repo-Id`
- `X-Blood-Worktree-Id`
- `X-Blood-Preview-Id`
- `X-Blood-Group-Id`
- `X-Blood-Service-Id`
- `X-Blood-Run-Id`
- `X-Blood-Launch-Id`
- `X-Blood-Generation`
- `X-Blood-Request-Id`
- Optional companion headers: `X-Blood-Fork-Id`, `X-Blood-Checkpoint-Id`
- Distributed tracing: W3C `traceparent`

`X-Blood-Launch-Nonce` is forbidden and never emitted.

## Cross-project interoperability

Blood Localhost coexists cleanly with Blood DevTools and Blood Time Machine:

- **Disjoint state namespace.** Blood Localhost keeps all persistent state under `~/.local/state/blood-localhost/` (or `$BLOOD_LOCALHOST_HOME`), never overlapping with DevTools or Time Machine directories.
- **Blood DevTools (`bdev.contract` `1.0.0`).** Blood DevTools consumes `blood-localhost/v1` snapshots and `discovery.json` pointers without sharing mutable internal files. The `interop` block in `bdev contract --json` advertises both `blood_localhost_schema` (`"blood-localhost/v1"`) and `devtools_contract_version` (`"1.0.0"`).
- **Blood Time Machine.** Companion tools correlate traces, captures, forks, and checkpoints through opaque IDs (`repo_id`, `worktree_id`, `preview_id`, `group_id`, `service_id`, `run_id`, `launch_id`, `fork_id`, `checkpoint_id`, `scenario_run_id`) rather than ephemeral loopback ports or wall-clock timestamps.
- **Schema version negotiation.** Passing an unknown `--schema-version` to `bdev contract` (or sending an unsupported schema version to a companion consumer) exits nonzero with error code `UNSUPPORTED_SCHEMA_VERSION` listing supported versions (`["blood-localhost/v1"]`).

## Worktree identity relocation and copy protection

- **Read-only repositories.** If `<git_dir>` is read-only and `<git_dir>/blood-localhost-worktree-id` cannot be created, registration succeeds in registry-only mode (`anchor_written: false`) using canonical paths and directory `(dev, inode)` metadata.
- **Legitimate `git worktree move`.** A linked worktree retains its `<git_dir>` inside `<common_dir>/worktrees/<name>` and updates `<git_dir>/gitdir` to point to the moved checkout. Blood Localhost verifies the updated `<git_dir>/gitdir` target and preserves `repo_id`, `worktree_id`, `preview_id`, `service_id`, and `host`.
- **Defeating `cp -R`.** Copying a repository directory also duplicates `<git_dir>/blood-localhost-worktree-id`. When Blood Localhost sees an anchor ID that already belongs to another still-live checkout path, it refuses to alias and mints a fresh `worktree_id` (and `repo_id` when `common_dir` differs) for the copy.
