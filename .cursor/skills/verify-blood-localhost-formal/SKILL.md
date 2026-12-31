---
name: verify-blood-localhost-formal
description: Formal verification skill for the Blood Localhost pure lifecycle kernel (src/kernel/). Use whenever reading, editing, or reviewing src/kernel/types.blood, src/kernel/effects.blood, src/kernel/eviction.blood, src/kernel/decisions.blood, src/kernel/reducer.blood, docs/contract.md lifecycle states, or any code touching host routing, single-flight wake, Draining vs Stopping transitions, upstream write-commit safety, process and listener identity checks, late PortReserved disposal, worker metric resets, memory-budget LRU eviction, superseded spawn backpressure, or worktree removal tombstones.
---

# Verify Blood Localhost formal properties

This skill runs exhaustive native Blood `pkg/verify` checks against the pure lifecycle reducer in `src/kernel/`. The live daemon does not call `bdev.kernel.step`. It calls two of the shared decision functions, `decide_admission` and `keep_running_reasons`, for sleeping apps, and makes everything around them itself, so these proofs and pinned mutants do not verify daemon behavior. Every reference `Model<S, A>` and signal-authorization check in `src/kernel/formal_tests.blood` is written without calling production helpers and checked against `bdev.kernel.step` using `try_explore`, `try_liveness`, `try_refine_out` (`max_stutter: 0`, verifying full exact ordered `Vec<Effect>` outputs across all eleven models with zero partial wildcards on semantic fields, and that actions a model does not allow are refused), `try_linearizable`, `ReachTracker`, and `verify.breaks`.

## Tool choice

This suite uses Blood's first-party `pkg/verify` package (`test_deps` only, `Blood 0.0.23`, `caps: []`, `allow_ffi: false`). Every developer and CI runner already installs `blood 0.0.23`, so checks need no external model checker, run in a few seconds per model, and verify the real `src/kernel/` reducer state and exact ordered `Vec<Effect>` output stream instead of a hand-translated model.

## Coverage record and sync commit

- Covered production files:
  - `src/kernel/types.blood` (`ServiceId`, `Revision`, `Incarnation`, `RequestId`, `LeaseId`, `EffectId`, `PendingOpKind`, `PendingOp`, `InternalState`, `InternalState.public_state`, `ServiceRecord.public_projection`, `ServiceRecord.quarantined_ports`, `ServiceRecord.unfinished_launches`, `ServiceRecord.published_endpoint`, `ServiceRecord.root_exited`, active process `launch_nonce`, `WritePhase`, `ActiveLease`, `WakeWaiter`, `SupersededSpawn`, `ServiceMetrics`, `State`)
  - `src/kernel/effects.blood` (`ProcessEvidence`, `InspectionOutcome`, `ObservationSource`, `LoopbackFamily`, `EndpointAddress`, `LoopbackEndpoint`, `ListenerRelationship`, `ListenerOwnership`, `SignalKind`, `SignalOutcome`, `SpawnFailureReason`, `PortReservation`, `RejectCode`, `OrphanReason`, `StaleReason`, `Effect`, `Event`, `StepError`)
  - `src/kernel/eviction.blood` (`eviction_blockers`, `is_eviction_eligible`, `occupies_physical_memory`, `memory_candidates`, `compute_memory_accounting`, `select_lru_victim_index`, `build_budget_unmet_report`, `decide_memory_budget`, `checked_add_u64`, `checked_sub_u64`)
  - `src/kernel/decisions.blood` (`decide_admission`, `keep_running_reasons`, `decide_eviction_blockers`, `decide_drain_expiry`, `decide_unreadable_abort`, `counts_as_activity`, `marks_as_worker`)
  - `src/kernel/reducer.blood` (`step`)
- Formal suite and gate files:
  - `src/kernel/formal_tests.blood` (`@tag("formal")`)
  - `scripts/ci/verify-formal-inventory.sh`
  - `scripts/ci/check-formal-mutants.py`
- Sync commit (`src/kernel/` last verified true to the formal models): `d12a193e79aa3b8b63827cee13fcc242a14c39a9`

Before trusting a change to `src/kernel/`, check whether production kernel code moved past the sync commit:

```sh
git diff d12a193e79aa3b8b63827cee13fcc242a14c39a9..HEAD -- src/kernel/types.blood src/kernel/effects.blood src/kernel/eviction.blood src/kernel/decisions.blood src/kernel/reducer.blood
```

If that diff is non-empty, inspect every changed transition, update the models or production code until they agree, run the full formal gate, and advance `Sync commit` only after confirming model-to-code fidelity. For broader drift recovery across changes that did not recheck this skill, use `/maintain-formal-verification-skill`.

## Live or model only

Say which of these a claim rests on. A proof about a function says something about the daemon only if the daemon calls that function.

| Kernel function | Status |
| --- | --- |
| `ProcessEvidence.matches_identity`, `.authorizes_signal`, `.public_identity` | Live: called by `src/runtime/` or `src/daemon/` |
| `LoopbackEndpoint.ipv4_loopback`, `.ipv6_loopback`, `.is_exact_loopback`, `.matches_reserved_loopback` | Live: called by `src/runtime/` or `src/daemon/` |
| `ListenerOwnership.verified_endpoint`, `.authorizes_route_publish` | Live: called by `src/runtime/` or `src/daemon/` |
| `decide_admission` | Live for apps that sleep or are being stopped in order to sleep: called by `src/daemon/sleep.blood`. For every other state the daemon follows the same rule by hand |
| `keep_running_reasons` | Live: called by `src/daemon/sleep.blood` for an app that is ready. It counts an open hot-reload socket as a stateful one, which the kernel does not |
| `decide_eviction_blockers` | Ready for the daemon, not called yet |
| `decide_drain_expiry` | Ready for the daemon, not called yet |
| `decide_unreadable_abort` | Ready for the daemon, not called yet |
| `counts_as_activity` | Ready for the daemon, not called yet |
| `marks_as_worker` | Ready for the daemon, not called yet |
| `decide_memory_budget` (and `compute_memory_accounting`, `select_lru_victim_index`, `build_budget_unmet_report`) | Ready for the daemon, not called yet |
| `step` and every other kernel function | Model only |

`step` calls all of the shared decision functions, so the models check them through `step`. Every pinned mutant is model only: none of them changes code the daemon runs.

`decide_admission` answers `503 ServiceNotReady` at once for a page request to a service that is running but cannot take requests, and `503 HmrRefusedWhileInactive` for hot-reload traffic to it. The kernel says so with the states `ListenerLost` and `RootUnreadable`. A caller without those states can pass `route_open: false` for the same answer. The kernel does so for an app that is draining after its root process ended, and `formal_root_exited` covers that. No model sends hot-reload traffic to an app that runs and is not ready. A unit test in `src/kernel/kernel_tests.blood` checks the function directly.

The worker mark is permanent only if the host keeps it. The kernel holds it in `ServiceRecord.is_worker`, so the daemon must save it with the service and pass it back as `is_worker` when it registers the service again. No model covers that save.

The public API names two kernel answers differently. The daemon must translate them:

| Kernel answer | Public answer |
| --- | --- |
| `StartService` for a service that is already running (`Starting`, `Ready`, `ListenerLost`, or `RootUnreadable`) is accepted and changes nothing | `409 SERVICE_ALREADY_RUNNING` |
| `RejectCode.ServiceNotReady` for a start whose process still cannot be identified at its deadline | `503 SERVICE_IDENTITY_UNREADABLE` |

## Properties and harms in plain language

1. **Exact host routing and permanent removal tombstones (`formal_routing`).**
   - Property: Requests route only by exact normalized hostname match, removed worktrees always return `410 WorktreeRemoved`, and unknown hosts always return `404 UnknownHost`.
   - Harm if broken: Traffic for a deleted feature worktree hits `main` or another branch and mutates the wrong database or session.
2. **Single-flight wake, leader cancellation, and `Draining` vs `Stopping` non-confusion (`formal_wake`).**
   - Property: Concurrent cold requests share one startup flight, cancelling the wake leader never cancels startup for other waiters, readiness forwards every waiter in exact FIFO `(request_id, incarnation, lease_id, endpoint)` order without duplicates or omissions, stale incarnation completions are ignored even when `effect_id` and process fields match, allowlisted HMR upgrades never cancel drains or trigger wake loops, reversible `Draining` cancels back to `Ready` on the same incarnation, and irreversible `Stopping` queues callers for the next incarnation even though both project to public `"draining"`.
   - Harm if broken: Cold starts spawn duplicate servers on colliding ports, one cancelled tab kills startup for other callers, stale events corrupt a newer process, readiness duplicates or drops queued requests, or a request gets forwarded to a dying process.
3. **Upstream write-commit safety and exactly-once lease accounting (`formal_write_safety`).**
   - Property: Requests may retry at most once before the first upstream byte (`PreCommit`), and only when `Config.precommit_retry` is on (it is off in the product, and this model turns it on), never auto-retry after `Committed` or `ResponseStarted` (failing as `Ambiguous` instead), crashes assign exact per-`request_id` `FailRequestAmbiguous` versus `RejectRequest` outcomes without swapping callers, and duplicate lease releases never decrement active connection counts a second time.
   - Harm if broken: Non-idempotent `POST` mutations run twice on a server restart, the wrong caller receives an ambiguous error instead of a safe retryable failure, or a duplicate release undercounts active HTTP traffic and lets eviction kill a busy server.
4. **Process ownership, Option A descendant listener ownership, post-spawn collision retry, launch-nonce correlation, typed operation correlation, startup deadlines, and late port disposal (`formal_process_identity`).**
   - Property: Publishing `Ready` requires verified 5-tuple process identity `(pid, pgid, start_unix, start_usec, launch_nonce)`, `control_capable`, verified loopback (`127.0.0.1` or `::1`, never wildcard) listener ownership (`ListenerRelationship.Root` matching root PID/start time or `ListenerRelationship.VerifiedDescendant` with distinct PID, `(listener_start_unix, listener_start_usec) >= (root_start_unix, root_start_usec)`, matching root 5-tuple, matching incarnation, and matching reserved port) while preserving exact verified `LoopbackEndpoint` on `Effect.ForwardRequest`, and a passing probe. Route authorization stays strictly separate from signal authorization. Host-supplied non-zero CSPRNG `launch_nonce` values are passed through `PortReserved` into every spawn and collision-retry replacement. When `ReadinessObserved` reports `ForeignOwner` during startup, the kernel cleanly stops ONLY its verified owned child (never signaling the foreign listener), preserves waiters and incarnation startup deadline accounting, and retries on a fresh port + launch nonce up to `max_port_retries` before failing cleanly. Unsolicited `ProcessInspectionObserved`, `ListenerOwnershipObserved`, and `UpdateMetrics` correlate with the active process's `launch_nonce` so delayed observations from a collided launch cannot finalize, poison, or kill its replacement. Failed startup cleanup does not require listener ownership. Mismatched identities and confirmed loss of control transition to `Orphaned` with signal authorization revoked and emit zero `SendSignal` commands. An identity that cannot be read proves nothing: the launch and port stay, and no signal is sent until it can be read. Solicited completions validate both `incarnation` and `(PendingOpKind, effect_id)` using the exact emitted effect tokens, unsolicited observations enforce monotonic `watch_seq`, pre-spawn `ConfirmedExited` cannot finalize startup, re-probes emit fresh full `ProbeReadiness` tokens while preserving the incarnation-scoped `startup_deadline_id`, live orphan transitions emit exact ordered `Vec<Effect>` lists with no extra intervening effects, stale `PortReserved` events dispose of unheld tentative ports with `ReleasePort`, and replayed `PortReserved` events for already-held `Reserved`, `BoundByIncarnation`, or `Quarantined` ports emit `IgnoreStaleEvent` alone with no `ReleasePort`.
   - Harm if broken: `bdev` routes user traffic to a foreign server or wildcard/mismatched endpoint, kills an unrelated OS process or foreign listener on port collision, drops waiters or loops infinitely on collision retries, allows a delayed exit/metric/listener event from a collided launch to kill its live replacement, accepts a probe completion as a port reservation, loses the startup timeout after transient readiness retries, leaks an unrecorded port reservation after a timeout, or releases a port still owned by a live or quarantined service.
5. **Deterministic LRU eviction, blockers, unknown RSS, and pending-reclamation accounting (`formal_eviction`).**
   - Property: Eviction selects eligible `Ready` services whose own memory was measured, by oldest `last_active_at` with smallest `service_id` tie-breaking, blocks on pins, non-restartable flags, active HTTP or SSE, stateful WebSockets, running jobs, or missing worker job visibility (including a job report older than `max_job_sample_age`), ignores allowlisted HMR sockets, keeps `Draining` and `Stopping` services in physical RSS until `ConfirmedExited`, tracks pending reclamation separately so repeated budget ticks neither over-evict nor double-signal, emits `BudgetUnmet` whenever any live service has unknown RSS even if known RSS is within budget (with `remaining_deficit_bytes == 0`), lists services it left running only because nobody measured them in `skipped_unmeasured_services`, and emits exact `ArmDrainTimer`, `ReleaseLease`, and `BudgetUnmetReport` service identities.
   - Harm if broken: Memory pressure kills pinned services, drops live stateful WebSockets or unobserved background jobs, kills newly used previews before idle ones, misreports blocked services, reports the budget as met when a live service's memory was never measured, puts an unmeasured app to sleep and then another one because the measured total did not drop, or kills extra servers while earlier victims are still shutting down.
6. **Worker metric resets, pre-spawn rejection, and correlated sample monotonicity (`formal_worker_incarnation_metrics`).**
   - Property: `Event.UpdateMetrics` requires `process != .None` and an eligible live state (`Starting`, `Ready`, `ListenerLost`, `Draining`, or `Stopping`), rejecting pre-reservation, pending-spawn, `Stopped`, `Sleeping`, `Failed`, `Orphaned`, `RootUnreadable`, and `Removed` samples with `IgnoreStaleEvent` without advancing `last_metrics_seq`. Confirmed exit and incarnation replacement clear `rss_bytes`, reset worker `running_jobs` to `.None`, and clear sample sequence tracking so every new worker incarnation starts blocked with `JobVisibilityUnavailable`. Obsolete incarnations and non-increasing `sample_seq` values are rejected with `IgnoreStaleEvent`, and every intermediate startup and replacement step emits exact ordered `Vec<Effect>` commands.
   - Harm if broken: A pre-spawn or restarted worker inherits `running_jobs: Some(0)` before a real process is observed, or accepts a delayed metric sample and gets evicted while running an unobserved background job.
7. **Cross-service composed lifecycle under removal, live authorization revocation, late port disposal, persistent quarantine retention, and bounded superseded spawns (`formal_composed_lifecycle`).**
   - Property: Fresh `InspectionOutcome.Observed { control_capable: false }` or `InspectionOutcome.IdentityMismatch` during post-spawn `Starting`, `Ready`, `Draining`, or `Stopping` revokes `signal_authorized`, unpublishes the route, quarantines the port, and transitions to `Orphaned` (or preserves `Removed` tombstone if already removed) without signaling; subsequent `RemoveWorktree` and stale `DrainTimerExpired` emit zero `SendSignal` commands. A fresh `InspectionOutcome.Unavailable` closes the route and keeps the port and launch, a removal then sends no signal until the process can be identified, and a readable inspection leads back to `Ready` through the listener probe. Removing one worktree isolates sibling services, rejects every waiter and pre-commit lease by exact `request_id` with `410 WorktreeRemoved`, fails every committed lease by exact `request_id` with `FailRequestAmbiguous`, emits `SendSignal` only when authorized (with exact full `ProcessEvidence` and `effect_id`), never duplicates termination signaling during `Stopping`, and emits `PersistTombstone`. Late `PortReserved` completions arriving after `RemoveWorktree` dispose of unheld ports with `ReleasePort` while protecting ports held by active `SupersededSpawn` records, sibling services, or retained `quarantined_ports` (recorded independently of `superseded_spawns` slots and `port_reservation` on every `QuarantinePort` emission, so replaying `PortReserved` after superseded-spawn cleanup or a later incarnation emits `IgnoreStaleEvent` alone). Spawning reserves a place up front (`503 SpawnBackpressure` when none is free). A launch that timed out keeps its place until it is known to have failed or exited, also after we gave it up. Its quarantined port takes no place. `SpawnFailed` closes launches cleanly, verified late children receive exact `SendSignal(Terminate)` and `ReleasePort` on exit, and unverified late children emit `QuarantinePort` and `RecordOrphaned` without any signal.
   - Harm if broken: Deleting a worktree resurrects a dead route, disrupts sibling previews, signals an unrelated PID after authorization loss or orphaning, double-signals a stopping process, leaks a tentative port reservation after removal, releases a port still held by a superseded spawn, sibling preview, or quarantined port record, leaks an untracked child process under capacity saturation, or lets repeated failed starts pile up processes that nobody controls.
8. **Shared lifecycle decisions (`formal_shared_decisions`).**
   - Property: A page request wakes only a restartable service that is asleep or stopping in order to sleep. `Stopped` and `Failed` services answer `503` and stay down until an explicit start, and a non-restartable sleeping service answers `503 WakeNotAllowed`. A request during any startup waits for that startup and emits nothing. Hot-reload sockets and background probes never start a service, cancel a drain, or count as activity. A drain that expires while work or an unknown, untrusted, or expired job report exists returns to `Ready`. Finished work restarts the idle clock. Lost job trust survives exit and restart until a job report arrives for the current run. An orphaned service reports no RSS, and later metric reports for it are ignored. The first job report for the current run marks the service as a worker for good, and so does a report marked as untrusted. From then on, every run must report its jobs before the service can sleep.
   - Harm if broken: A service the user stopped comes back by itself, a crashed service restarts in a loop on every page load, an open browser tab keeps a service awake or wakes it forever, or a service goes to sleep while a background job is still running, for example because a restart made us forget that it runs jobs.
9. **Apps that are running and not ready (`formal_not_ready`).**
   - Property: Losing the listener closes the route, answers requests that sent nothing yet with `503`, keeps open streams, the process, and the port, and probes until the listener is proven again. An unreadable process is never signaled, orphaned, or timed out, and its launch and port stay. It becomes `Ready` only after one check identifies it and a probe then proves its listener. Open streams are given up only when enough unreadable checks in a row have happened and the timer has expired, and one check that identifies the process resets both. An explicit stop is refused while the process is unreadable. A stop whose signal could not be sent is called off, and a removal in the same position sends its signal after the next check that identifies the process. A confirmed different process, or confirmed loss of control, still orphans the launch. Confirmed loss of control wins over a check that could not read the process: a launch that was spawned out of our control is orphaned with its port quarantined at the first check, deadline, or stop, and a removal gives it up without a signal.
   - Harm if broken: One failed process lookup kills a healthy app or gives it up for good, a page request reaches a stranger that took over the port, every open tab loses its connection during a short hiccup, or a removed app keeps running because its signal was never sent again.
10. **Memory nobody measured (`formal_memory_budget`).**
   - Property: A budget check says nothing only when all memory is measured and within the budget. Using exactly the budget is within it. A launch that timed out before its process was reported may still be running, so its service is listed as unmeasured until that launch is known to have failed or exited, even when the service's current run is measured, it has no current run, or it was removed. Losing control of that process, or of the current run, does not end this: only `ProcessInspectionObserved` with `ConfirmedExited` for exactly that launch does, and its port stays quarantined even then. A service in state `Orphaned` leaves the report with that exit.
   - Harm if broken: The budget is reported as met while a leftover process, perhaps one we can no longer stop, uses memory nobody counted, or every check raises a report even though nothing is wrong, for example for an orphaned service whose process is long gone.
11. **Apps whose root process ended while a verified process of theirs still lives (`formal_root_exited`).**
   - Property: The report `RootExitedObserved` closes the route, answers requests that sent nothing yet with `503`, also while a stop is under way, and keeps the launch, its port, and its memory until all of its processes have ended. A request that waits for the current start waits until its deadline, and one that waits for the next launch goes on waiting. No next run starts before the current launch has ended. The report alone never sends a signal. Only a stop, a removal, the startup deadline, or a drain that expires sends one, at most one is out at a time, and a later report sends one again that could not be sent. A report about another launch changes nothing. The app never becomes ready again, a stop and a removal are accepted, a start is refused (during the first start it is accepted and changes nothing), and a check of the root's old PID no longer counts, because that PID may belong to another process. A launch that timed out before its process was reported is also kept, with its port, until all of its processes have ended. It must end, so it gets its signal at once. Beside such a launch a new one may start, up to `max_superseded_spawns`, because a launch whose result never arrives must not block the service for good. This model leaves that sequence out and proves nothing about it. If a stop or a removal still owes its signal, it does not owe it for ever, as long as the host keeps reporting. This says nothing about when the processes end. The next run starts without the mark.
   - Harm if broken: A second copy starts beside a process that still holds the port, a page request reaches an app that is half gone, an app with a living process is killed without being asked, a stop or a removal waits forever for a root that is gone, a request waits without end for an app that is stopping, or a signal reaches a stranger that got the old PID.

## How to run

Run the mandatory uncached formal and inventory gate from the repository root:

```sh
BLOOD_NO_VERDICT_CACHE=1 ./scripts/ci/verify-formal-inventory.sh
```

This script verifies `blood pkg info verify --json` (`test_only: true`, `caps: []`, `allow_ffi: false`) and parses `package.blood` with a balanced-bracket scan to keep `verify` out of runtime `deps`. It runs `scripts/ci/check-formal-mutants.py`, which reads `src/kernel/formal_tests.blood` and fails if any mutant test body, or the aggregate test, does anything other than run its pinned mutant and assert the pinned failure. The checker also refuses backslashes, raw strings, and triple-quoted strings in that file, because they could hide a test, and fails when the guard, mutant, or required test counts in `README.md`, `AGENTS.md`, or this file differ from the tests. It pins the full text of the helpers `dec_refine`, `dec_refine_not_registered`, `dec_refine_case`, `nr_refine`, `mem_refine`, and `rex_refine`, and of the output checks `check_dec_out`, `check_nr_out`, `check_mem_out`, and `check_rex_out`, so nobody can loosen their stutter bound or output check for all their tests at once. Comments in the test file must also state the right number of mutants. It then runs `BLOOD_NO_VERDICT_CACHE=1 blood test --json --tag formal`, checks that all 96 required tests executed without verdict caching, and rejects any missing, skipped, refused, or failed test.

Run the tagged suite directly during local iteration:

```sh
BLOOD_NO_VERDICT_CACHE=1 blood test --tag formal
```

Run a single model or mutant by test name filter:

```sh
BLOOD_NO_VERDICT_CACHE=1 blood test --tag formal -k formal_eviction
BLOOD_NO_VERDICT_CACHE=1 blood test --tag formal -k formal_mutant_21
```

Also run the repository checks before opening or updating a PR:

```sh
blood check --all-errors
blood lint
BLOOD_NO_VERDICT_CACHE=1 blood test
```

## Model-to-production transition map

| Model in `src/kernel/formal_tests.blood` | Production functions and `Event` arms in `src/kernel/` |
| --- | --- |
| `RoutingModel` (`RoutingSut`) | `State.find_host_index`, `step` arms `IncomingRequest`, `ReleaseLease`, `RelocateWorktree`, `RemoveWorktree`, `RegisterService` |
| `WakeModel` (`WakeSut`) | `step` arms `IncomingRequest`, `CancelWaitingRequest`, `PortReserved`, `ProcessSpawned`, `ReadinessObserved`, `StartupTimedOut`, `InitiateDrain`, `DrainTimerExpired`, `SignalResultObserved`, `ProcessInspectionObserved`, `ReleaseLease`; `ServiceRecord.public_projection` |
| `WriteSafetyModel` (`WriteSut`) | `WritePhase.can_auto_retry`, `step` arms `IncomingRequest`, `RequestWriteCommitted`, `RequestResponseStarted`, `UpstreamFailedForRequest`, `ReleaseLease`, `ProcessInspectionObserved` |
| `ProcessIdentityModel` (`ProcIdSut`) | `ProcessEvidence.matches_identity`, `ListenerOwnership.authorizes_route_publish`, `LoopbackEndpoint.matches_reserved_loopback`, `PortReservation.reserved_port_for`, `port_is_held_by_any_service`, `emit_stale_port_reserved`, `PendingOpKind` and `ObservationSource` validation, active process `launch_nonce` correlation, `startup_deadline_id` tracking, post-spawn collision retry (`PortReservation.CollisionRetry`), `step` arms `PortReserved`, `ProcessSpawned`, `SpawnFailed`, `ReadinessObserved`, `StartupTimedOut`, `ListenerOwnershipObserved`, `ProcessInspectionObserved`, `UpdateMetrics`, `SignalResultObserved` |
| `EvictionModel` (`EvictSut`) | `eviction_blockers`, `is_eviction_eligible`, `occupies_physical_memory`, `memory_candidates`, `compute_memory_accounting`, `select_lru_victim_index`, `build_budget_unmet_report`, `decide_memory_budget`, `step` arms `SetEvictionPolicy`, `UpdateMetrics`, `IncomingRequest`, `ReleaseLease`, `MemoryBudgetTick`, `InitiateDrain`, `DrainTimerExpired`, `ProcessInspectionObserved` |
| `WorkerMetricsModel` (`WorkerMetricsSut`) | `reset_process_metrics`, `eviction_blockers`, `revoke_or_orphan_on_inspection`, `step` arms `IncomingRequest`, `PortReserved`, `ProcessSpawned`, `ReadinessObserved`, `ReleaseLease`, `UpdateMetrics`, `InitiateDrain`, `DrainTimerExpired`, `ProcessInspectionObserved` |
| `DecisionModel` (`DecSut`) | `decide_admission`, `decide_eviction_blockers`, `keep_running_reasons`, `decide_drain_expiry`, `counts_as_activity`, `marks_as_worker`, all through `step` arms `IncomingRequest`, `StartService`, `StopService`, `PortReserved`, `ProcessSpawned`, `ReadinessObserved`, `StartupTimedOut`, `ReleaseLease`, `UpdateMetrics`, `InitiateDrain`, `DrainTimerExpired`, `ProcessInspectionObserved` |
| `NotReadyModel` (`NrSut`) | `suspend_route`, `enter_listener_lost`, `enter_root_unreadable`, `orphan_if_control_was_lost`, `note_unreadable_root`, `note_verified_root`, `undo_unsent_signal`, `clear_unreadable`, `decide_unreadable_abort`, `ServiceRecord.has_unreadable_root`, `step` arms `ProcessSpawned`, `IncomingRequest`, `RequestWriteCommitted`, `ReleaseLease`, `ReadinessObserved`, `StartupTimedOut`, `ListenerOwnershipObserved`, `ProcessInspectionObserved`, `UnreadableTimerExpired`, `StopService`, `RemoveWorktree`, `SignalResultObserved`, `InitiateDrain` |
| `MemoryModel` (`MemSut`) | `memory_candidates`, `compute_memory_accounting`, `build_budget_unmet_report`, `decide_memory_budget`, `occupies_physical_memory`, `step` arms `StartService`, `PortReserved`, `ProcessSpawned`, `SpawnFailed`, `ReadinessObserved`, `StartupTimedOut`, `UpdateMetrics`, `ProcessInspectionObserved`, `RemoveWorktree`, `MemoryBudgetTick`; `orphan_superseded_at`, `confirm_orphaned_launch_exit` |
| `RootExitedModel` (`RexSut`) | `note_ended_root`, `note_ended_superseded_root`, `stale_observation`, `close_route`, `suspend_route`, `undo_unsent_signal`, `finalize_confirmed_exit`, `decide_admission` with a closed route, `step` arms `RootExitedObserved`, `StartService`, `IncomingRequest`, `RequestWriteCommitted`, `ReleaseLease`, `PortReserved`, `ProcessSpawned`, `ReadinessObserved`, `StartupTimedOut`, `ProcessInspectionObserved`, `SignalResultObserved`, `UpdateMetrics`, `MemoryBudgetTick`, `DrainTimerExpired`, `StopService`, `RemoveWorktree` |
| `ComposedLifecycleModel` (`ComposedSut`) | Composed `step` interactions across two services for `IncomingRequest`, `PortReserved` (including late post-removal disposal, independent `quarantined_ports` retention via `emit_quarantine_port`, and superseded/sibling held-port protection), `ProcessSpawned`, `SpawnFailed`, `ReadinessObserved`, `StartupTimedOut`, `RequestWriteCommitted`, `ReleaseLease`, `InitiateDrain`, `DrainTimerExpired`, `SignalResultObserved`, `ProcessInspectionObserved` (including live `Unavailable` and recovery from it, and `control_capable: false` authorization revocation), `RemoveWorktree`, `RelocateWorktree`, and backpressure from 2 places that superseded and given-up launches share |

## Measured exact verification coverage

Measured with `BLOOD_NO_VERDICT_CACHE=1 blood test --tag formal --slowest 80` on Apple Silicon macOS (`blood 0.0.23`, native engine, exact unfolded state spaces, `max_stutter: 0`):

| Model | Abstract states | Abstract edges | Depth | Tarjan SCCs | Concrete `refine_out` states | Concrete `refine_out` edges | Concrete depth | Runtime |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `formal_routing` | 120 | 668 | 8 | 24 | 232 | 1272 | 7 | 31 ms |
| `formal_wake` | 504 | 1034 | 22 | 108 | 568 | 1140 | 21 | 42 ms |
| `formal_write_safety` | 187 | 611 | 9 | 112 | 1067 | 2994 | 11 | 70 ms |
| `formal_process_identity` | 831 | 2223 | 18 | 187 | 2601 | 5501 | 22 | 223 ms |
| `formal_eviction` | 2046 | 4758 | 14 | 418 | 5658 | 12806 | 14 | 1136 ms |
| `formal_worker_incarnation_metrics` | 290 | 405 | 22 | N/A | 290 | 405 | 21 | 22 ms |
| `formal_composed_lifecycle` | 5317 | 21779 | 20 | 1350 | 24856 | 95155 | 21 | 6727 ms |
| `formal_shared_decisions` | 333 | 2994 | 11 | N/A | 495 | 4121 | 10 | 26 ms |
| `formal_shared_decisions_not_restartable` | 251 | 2225 | 10 | N/A | 343 | 2798 | 9 | 18 ms |
| `formal_shared_decisions_first_job_report` | 429 | 3851 | 10 | N/A | 645 | 5359 | 10 | 37 ms |
| `formal_not_ready` | 44 | 349 | 8 | N/A | 203 | 1344 | 12 | 13 ms |
| `formal_memory_budget` | 54 | 249 | 8 | N/A | 232 | 925 | 11 | 22 ms |
| `formal_root_exited` | 218 | 2018 | 14 | 23 | 1187 | 10902 | 19 | 235 ms |

The runtimes of `formal_composed_lifecycle`, `formal_memory_budget`, and `formal_root_exited` were measured on Linux arm64.

Additional formal checks in the same `@tag("formal")` run:
- `formal_linearizability`: Wing-Gong linearizability with Lowe memoization driven by real `bdev.kernel.step` executions. Covers five positive linearizability scenarios (concurrent wake, leader cancel, indeterminate `:info` arrival, cross-service budget LRU with indeterminate touches, and 2-key coupled per-client program order) organized into three independently checked positive `try_linearizable` histories (`formal_lin_wake`, `formal_lin_budget`, and `formal_lin_coupled`), plus two production-driven negative controls (`prod_mutant_non_linearizable_wrong_lru_victim`, `prod_mutant_non_linearizable_leader_cancel_drops_follower`) and one synthetic verifier self-test (`verifier_selftest_non_linearizable_stale_read`).
- `formal_liveness_negative_control`: Temporal liveness negative control proving a deliberately stranded waiter fails liveness with a concrete `Witness.Lasso` counterexample.
- `formal_reachability`: `verify.ReachTracker` asserting 86 exercised guards (84 reachable sites and 2 invariants) across all eleven models plus 1 intentionally unreached negative control.
- `formal_mutants_all_79`: `verify.assert_all_break` asserting `Result.Ok(79)` across all 79 pinned mutants.

## Pinned fail-first mutant catalog

Every mutant is pinned by exact `op` and typed `FailureKind` via `verify.breaks`. Unrelated errors, timeouts, or `Bounded`, `Sampled`, or `Unknown` verdicts count as `Survived` and fail CI. Behavioral guard mutants (such as M1, M6, M19, and M21) exercise real reducer transitions via controlled input or pending-operation substitutions in the test SUT, whereas cold scratch-break validation tests literal source edits in `src/kernel/`.

| # | Mutant | Model | Pinned `op` | Pinned `FailureKind` | Shortest reproducible witness |
| ---: | --- | --- | --- | --- | --- |
| 1 | `mutant_drop_incarnation_check` | `formal_wake` | `stale_readiness_inc1` | `conform.drift` | `arrive_c0 -> cancel_c0 -> port_reserved -> process_spawned -> readiness_ok -> initiate_drain -> drain_expire -> arrive_c1 -> signal_signaled -> confirmed_exited -> port_reserved -> process_spawned -> stale_readiness_inc1` |
| 2 | `mutant_wrong_lru_victim` | `formal_eviction` | `budget_tick` | `conform.drift` | `set_s2_jobs_zero -> budget_tick` |
| 3 | `mutant_retry_post_after_commit` | `formal_write_safety` | `upstream_fail_r0` | `conform.drift` | `admit_r0 -> commit_r0 -> upstream_fail_r0` |
| 4 | `mutant_publish_before_listener_ownership` | `formal_process_identity` | `readiness_not_listening` | `conform.drift` | `port_reserved -> spawn_capable -> readiness_not_listening` |
| 5 | `mutant_cancelled_leader_kills_flight` | `formal_wake` | `cancel_c0` | `conform.drift` | `arrive_c0 -> arrive_c1 -> cancel_c0` |
| 6 | `mutant_signal_pid_only` | `formal_process_identity` | `readiness_pid_reused_diff_start_unix` | `conform.drift` | `port_reserved -> spawn_capable -> readiness_pid_reused_diff_start_unix` |
| 7 | `mutant_deleted_worktree_fallback_to_main` | `formal_routing` | `route_s2_removed` | `conform.output` | `route_s2_removed` |
| 8 | `mutant_unknown_ws_classified_as_hmr` | `formal_eviction` | `attach_stateful_ws_s1` | `conform.drift` | `attach_stateful_ws_s1` |
| 9 | `mutant_double_lease_release` | `formal_write_safety` | `release_dup_r0` | `conform.drift` | `admit_r0 -> admit_r1 -> release_clean_r0 -> release_dup_r0` |
| 10 | `mutant_stale_readiness_after_removal_or_replacement` | `formal_composed_lifecycle` | `s0_stale_readiness_after_remove_or_replace` | `conform.drift` | `c0_arrive_s0 -> s0_remove_worktree -> s0_stale_readiness_after_remove_or_replace` |
| 11 | `mutant_mark_sleeping_before_confirmed_exit` | `formal_wake` | `drain_expire` | `conform.drift` | `arrive_c0 -> cancel_c0 -> port_reserved -> process_spawned -> readiness_ok -> initiate_drain -> drain_expire` |
| 12 | `mutant_count_pending_reclaim_as_freed` | `formal_eviction` | `budget_tick` | `conform.output` | `budget_tick` |
| 13 | `mutant_duplicate_forward_on_readiness` | `formal_wake` | `readiness_ok` | `conform.output` | `arrive_c0 -> arrive_c1 -> port_reserved -> process_spawned -> readiness_ok` |
| 14 | `mutant_swapped_crash_outcomes` | `formal_write_safety` | `crash_inc1` | `conform.output` | `admit_r0 -> admit_r1 -> commit_r0 -> crash_inc1` |
| 15 | `mutant_omitted_release_effect` | `formal_eviction` | `drain_cancel_s0` | `conform.output` | `budget_tick -> drain_cancel_s0` |
| 16 | `mutant_wrong_blocked_service_identity` | `formal_eviction` | `budget_tick` | `conform.output` | `budget_tick` |
| 17 | `mutant_signal_orphaned_on_remove` | `formal_composed_lifecycle` | `s0_remove_worktree` | `conform.output` | `c0_arrive_s0 -> s0_process_spawned -> s0_orphan_by_identity_mismatch -> s0_remove_worktree` |
| 18 | `mutant_stale_worker_zero_survives_replacement` | `formal_worker_incarnation_metrics` | `confirm_exit` | `conform.drift` | `port_reserved -> process_spawned -> readiness_ok -> release_wake_lease -> observe_zero_jobs -> initiate_drain -> drain_expire -> confirm_exit` |
| 19 | `mutant_wrong_kind_completion_accepted` | `formal_process_identity` | `wrong_kind_port_reserved_during_probe` | `conform.drift` | `port_reserved -> spawn_capable -> wrong_kind_port_reserved_during_probe` |
| 20 | `mutant_reprobe_invalidates_startup_deadline` | `formal_process_identity` | `startup_timed_out` | `conform.drift` | `port_reserved -> spawn_capable -> readiness_not_listening -> startup_timed_out` |
| 21 | `mutant_prespawn_worker_metric_accepted` | `formal_worker_incarnation_metrics` | `premature_pending_spawn_metrics` | `conform.drift` | `port_reserved -> premature_pending_spawn_metrics` |
| 22 | `mutant_reprobe_emits_stale_effect_token` | `formal_process_identity` | `readiness_not_listening` | `conform.output` | `port_reserved -> spawn_capable -> readiness_not_listening` |
| 23 | `mutant_wrong_signal_expected_process` | `formal_composed_lifecycle` | `s0_remove_worktree` | `conform.output` | `c0_arrive_s0 -> s0_process_spawned -> s0_remove_worktree` |
| 24 | `mutant_extra_intervening_effect_on_orphan` | `formal_process_identity` | `live_inspect_mismatch` | `conform.output` | `port_reserved -> spawn_capable -> readiness_verified_owned -> live_inspect_mismatch` |
| 25 | `mutant_wrong_eviction_signal_target` | `formal_eviction` | `drain_expire_s0` | `conform.output` | `budget_tick -> drain_expire_s0` |
| 26 | `mutant_extra_replacement_effect` | `formal_write_safety` | `replace_inc2` | `conform.output` | `crash_inc1 -> replace_inc2` |
| 27 | `mutant_wrong_retry_port` | `formal_write_safety` | `upstream_fail_r0` | `conform.output` | `admit_r0 -> upstream_fail_r0` |
| 28 | `mutant_omit_late_port_reserved_release` | `formal_process_identity` | `late_port_reserved_after_timeout` | `conform.output` | `startup_timed_out -> late_port_reserved_after_timeout` |
| 29 | `mutant_release_already_held_port_on_stale_reserved` | `formal_process_identity` | `replay_port_reserved_while_held` | `conform.output` | `port_reserved -> spawn_capable -> replay_port_reserved_while_held` |
| 30 | `mutant_drop_quarantined_port_retention` | `formal_composed_lifecycle` | `s0_replay_port_reserved_quarantined` | `conform.output` | `c0_arrive_s0 -> s0_timeout_during_spawn -> s0_late_spawn_superseded_bad_nonce -> s0_replay_port_reserved_quarantined` |
| 31 | `mutant_descendant_bad_root_identity` | `formal_process_identity` | `readiness_descendant_bad_root` | `conform.drift` | `port_reserved -> spawn_capable -> wrong_kind_port_reserved_during_probe -> readiness_descendant_bad_root` |
| 32 | `mutant_descendant_wrong_inc_or_port` | `formal_process_identity` | `readiness_descendant_wrong_inc_or_port` | `conform.drift` | `port_reserved -> spawn_capable -> wrong_kind_port_reserved_during_probe -> readiness_descendant_bad_root -> readiness_descendant_wrong_inc_or_port` |
| 33 | `mutant_descendant_pre_root_start_time` | `formal_process_identity` | `readiness_descendant_pre_root_start` | `conform.drift` | `port_reserved -> spawn_capable -> wrong_kind_port_reserved_during_probe -> readiness_descendant_bad_root -> readiness_descendant_wrong_inc_or_port -> readiness_descendant_pre_root_start` |
| 34 | `mutant_signal_foreign_listener_on_collision` | `formal_process_identity` | `readiness_foreign_owner` | `conform.drift` | `port_reserved -> spawn_capable -> readiness_foreign_owner` |
| 35 | `mutant_collision_retry_drops_waiters` | `formal_process_identity` | `readiness_foreign_owner` | `conform.drift` | `port_reserved -> spawn_capable -> readiness_foreign_owner` |
| 36 | `mutant_collision_retry_ignores_retry_bound` | `formal_process_identity` | `readiness_foreign_owner` | `conform.drift` | `port_reserved -> spawn_capable -> readiness_foreign_owner -> signal_already_exited -> port_reserved -> spawn_capable -> readiness_foreign_owner` |
| 37 | `mutant_stale_collided_exit_finalizes_retry` | `formal_process_identity` | `stale_collided_exit_after_retry` | `conform.drift` | `port_reserved -> spawn_capable -> readiness_foreign_owner -> signal_already_exited -> port_reserved -> spawn_capable -> stale_collided_exit_after_retry` |
| 38 | `mutant_stale_collided_metrics_accepted` | `formal_process_identity` | `stale_collided_metrics_after_retry` | `conform.output` | `port_reserved -> spawn_capable -> readiness_foreign_owner -> signal_already_exited -> port_reserved -> spawn_capable -> stale_collided_exit_after_retry -> stale_collided_metrics_after_retry` |
| 39 | `mutant_stale_collided_listener_kills_retry` | `formal_process_identity` | `stale_collided_listener_after_retry` | `conform.drift` | `port_reserved -> spawn_capable -> readiness_foreign_owner -> signal_already_exited -> port_reserved -> spawn_capable -> readiness_verified_owned -> stale_collided_listener_after_retry` |
| 40 | `mutant_suppress_unknown_rss_budget_uncertainty` | `formal_eviction` | `budget_tick` | `conform.output` | `budget_tick -> drain_expire_s0 -> confirm_exit_s0 -> budget_tick` |
| 41 | `mutant_hmr_socket_cancels_drain` | `formal_shared_decisions` | `hmr_socket` | `conform.drift` | `explicit_start -> launch_ok -> report_jobs -> begin_drain -> hmr_socket` |
| 42 | `mutant_request_during_startup_rejected` | `formal_shared_decisions` | `page_request` | `conform.drift` | `explicit_start -> page_request` |
| 43 | `mutant_request_restarts_stopped_service` | `formal_shared_decisions` | `page_request` | `conform.drift` | `page_request` |
| 44 | `mutant_hmr_probe_wakes_sleeping_service` | `formal_shared_decisions` | `hmr_probe` | `conform.drift` | `explicit_start -> launch_ok -> report_jobs -> begin_drain -> drain_expire -> process_exit -> hmr_probe` |
| 45 | `mutant_stale_job_sample_allows_eviction` | `formal_shared_decisions` | `drain_expire` | `conform.drift` | `explicit_start -> launch_ok -> report_jobs -> begin_drain -> clock_advance -> drain_expire` |
| 46 | `mutant_lost_job_trust_restored_on_restart` | `formal_shared_decisions` | `launch_ok` | `conform.drift` | `explicit_start -> launch_ok -> lose_job_trust -> process_exit -> explicit_start -> launch_ok` |
| 47 | `mutant_finished_work_not_activity` | `formal_shared_decisions` | `finish_page` | `conform.drift` | `explicit_start -> page_request -> launch_ok -> clock_advance -> finish_page` |
| 48 | `mutant_orphan_keeps_rss` | `formal_shared_decisions` | `lose_control` | `conform.drift` | `explicit_start -> launch_ok -> report_jobs -> lose_control` |
| 49 | `mutant_unreadable_check_orphans` | `formal_not_ready` | `check_unreadable` | `conform.drift` | `spawn_controlled -> probe_ok -> check_unreadable` |
| 50 | `mutant_unreadable_start_times_out` | `formal_not_ready` | `startup_deadline` | `conform.drift` | `spawn_controlled -> probe_unreadable -> startup_deadline` |
| 51 | `mutant_streams_aborted_by_count_alone` | `formal_not_ready` | `check_unreadable` | `conform.drift` | `spawn_controlled -> page_request -> probe_ok -> write_committed -> check_unreadable -> check_unreadable` |
| 52 | `mutant_unreadable_count_not_reset` | `formal_not_ready` | `check_verified` | `conform.drift` | `spawn_controlled -> probe_unreadable -> check_verified` |
| 53 | `mutant_lost_listener_stops_app` | `formal_not_ready` | `lose_listener` | `conform.drift` | `spawn_controlled -> probe_ok -> lose_listener` |
| 54 | `mutant_recovery_skips_listener_proof` | `formal_not_ready` | `check_verified` | `conform.drift` | `spawn_controlled -> probe_ok -> check_unreadable -> check_verified` |
| 55 | `mutant_removal_signals_unreadable_process` | `formal_not_ready` | `remove_worktree` | `conform.drift` | `spawn_controlled -> probe_unreadable -> remove_worktree` |
| 56 | `mutant_unsent_removal_signal_not_retried` | `formal_not_ready` | `signal_unverifiable` | `conform.drift` | `spawn_controlled -> remove_worktree -> signal_unverifiable` |
| 57 | `mutant_unsent_signal_orphans` | `formal_not_ready` | `signal_unverifiable` | `conform.drift` | `spawn_controlled -> startup_deadline -> signal_unverifiable` |
| 58 | `mutant_job_report_does_not_mark_worker` | `formal_shared_decisions_first_job_report` | `report_jobs` | `conform.drift` | `explicit_start -> launch_ok -> report_jobs` |
| 59 | `mutant_worker_mark_lost_on_exit` | `formal_shared_decisions_first_job_report` | `process_exit` | `conform.drift` | `explicit_start -> launch_ok -> report_jobs -> process_exit` |
| 60 | `mutant_leftover_launch_not_reported` | `formal_memory_budget` | `check_roomy_budget` | `conform.output` | `start -> launch_timeout -> check_roomy_budget` |
| 61 | `mutant_budget_report_with_nothing_to_say` | `formal_memory_budget` | `check_roomy_budget` | `conform.output` | `check_roomy_budget` |
| 62 | `mutant_budget_evicts_unmeasured_service` | `formal_eviction` | `budget_tick` | `conform.drift` | `pin_s0 -> attach_stateful_ws_s1 -> set_s2_jobs_zero -> budget_tick` |
| 63 | `mutant_orphan_reported_after_exit` | `formal_memory_budget` | `check_roomy_budget` | `conform.output` | `start -> launch_ok -> lose_control -> process_exit -> check_roomy_budget` |
| 64 | `mutant_given_up_launch_takes_no_place` | `formal_composed_lifecycle` | `s0_arrive_under_saturation` | `conform.refused` | `c0_arrive_s0 -> s0_timeout_during_spawn -> c1_arrive_s0 -> s0_timeout_during_spawn -> s0_late_spawn_superseded_bad_nonce -> s0_arrive_under_saturation` |
| 65 | `mutant_root_exit_releases_port` | `formal_root_exited` | `root_exit` | `conform.drift` | `port_reserved -> launch_ok -> probe_ok -> root_exit` |
| 66 | `mutant_root_exit_starts_next_run` | `formal_root_exited` | `root_exit` | `conform.drift` | `port_reserved -> launch_ok -> probe_ok -> measure -> budget_tick -> drain_expire -> page_request -> root_exit` |
| 67 | `mutant_root_exit_keeps_route` | `formal_root_exited` | `root_exit` | `conform.drift` | `port_reserved -> launch_ok -> probe_ok -> root_exit` |
| 68 | `mutant_root_exit_orphans_child` | `formal_root_exited` | `root_exit` | `conform.drift` | `port_reserved -> launch_ok -> probe_ok -> root_exit` |
| 69 | `mutant_old_root_exit_signals_new_launch` | `formal_root_exited` | `stale_root_exit` | `conform.drift` | `port_reserved -> launch_ok -> check_unreadable -> remove_worktree -> stale_root_exit` |
| 70 | `mutant_root_exit_signals_twice` | `formal_root_exited` | `root_exit` | `conform.output` | `port_reserved -> launch_ok -> startup_deadline -> root_exit` |
| 71 | `mutant_removal_waits_for_ended_root` | `formal_root_exited` | `root_exit` | `conform.drift` | `port_reserved -> launch_ok -> check_unreadable -> remove_worktree -> root_exit` |
| 72 | `mutant_unsent_child_signal_not_retried` | `formal_root_exited` | `root_exit_again` | `conform.drift` | `port_reserved -> launch_ok -> startup_deadline -> root_exit -> signal_unsent -> root_exit_again` |
| 73 | `mutant_reused_root_pid_orphans_child` | `formal_root_exited` | `root_pid_reused` | `conform.drift` | `port_reserved -> launch_ok -> root_exit -> root_pid_reused` |
| 74 | `mutant_timed_out_launch_dropped_at_root_exit` | `formal_root_exited` | `late_root_exit` | `conform.drift` | `port_reserved -> spawn_timeout -> late_spawned -> late_root_exit` |
| 75 | `mutant_root_exited_kept_for_next_run` | `formal_root_exited` | `all_exited` | `conform.drift` | `port_reserved -> launch_ok -> root_exit -> all_exited` |
| 76 | `mutant_surviving_child_memory_not_counted` | `formal_root_exited` | `budget_tick` | `conform.output` | `port_reserved -> launch_ok -> root_exit -> budget_tick` |
| 77 | `mutant_root_exit_signals_app` | `formal_root_exited` | `root_exit` | `conform.drift` | `port_reserved -> launch_ok -> probe_ok -> root_exit` |
| 78 | `mutant_app_without_root_becomes_ready` | `formal_root_exited` | `late_probe` | `conform.drift` | `port_reserved -> launch_ok -> root_exit -> late_probe` |
| 79 | `mutant_stop_without_root_refused` | `formal_root_exited` | `stop` | `conform.refused` | `port_reserved -> launch_ok -> root_exit -> stop` |

### Shared decision breaks

Each shared function was broken once in a scratch copy of `src/kernel/decisions.blood`. These model tests failed (mutant tests that failed along with them are left out):

| Break | Model tests that fail |
| --- | --- |
| `decide_admission`: reject a request during startup | Every model that starts a service, including `formal_shared_decisions` |
| `decide_admission`: a request restarts a failed service | `formal_shared_decisions`, `formal_shared_decisions_not_restartable`, `formal_wake`, `formal_composed_lifecycle` |
| `decide_admission`: treat hot-reload traffic as a page request | `formal_shared_decisions`, `formal_shared_decisions_not_restartable`, `formal_wake` |
| `keep_running_reasons`: accept an expired job report | `formal_shared_decisions` |
| `keep_running_reasons`: accept a job report marked as untrusted | `formal_shared_decisions` |
| `decide_eviction_blockers`: drop `NotReady` | `formal_eviction` |
| `decide_drain_expiry`: ignore work that arrived during the drain | `formal_shared_decisions` |
| `counts_as_activity`: ignore finished work | `formal_shared_decisions`, `formal_shared_decisions_not_restartable` |
| `counts_as_activity`: count hot-reload traffic | `formal_shared_decisions`, `formal_shared_decisions_not_restartable`, `formal_eviction` |
| `marks_as_worker`: ignore the job count, or ignore an untrusted report | `formal_shared_decisions_first_job_report` |
| `marks_as_worker`: mark on every report | `formal_shared_decisions_first_job_report`, `formal_memory_budget` |

No model reaches these cases, so unit tests in `src/kernel/kernel_tests.blood` cover them. Each break made exactly one unit test fail:

- `decide_admission`: a non-restartable service that is stopping for sleep lets a page request wait
- `decide_admission`: hot-reload traffic to a running service with a closed route gets the page answer
- `decide_drain_expiry`: drop the removed service check, or drop the incarnation check
- `step`: keep the RSS reading of a removed service that becomes an orphan

### Breaks of the running and not ready rules

Each rule was broken once in a scratch copy of `src/kernel/`, and each break made at least one test fail. `formal_not_ready` catches every break except the ones below.

`formal_process_identity` catches a stop that is called off during a port collision retry and does not take its old port back. Unit tests in `src/kernel/kernel_tests.blood` catch these, which no model reaches:

- keep the last memory reading while the process is unreadable
- count getting the listener back as activity
- treat a foreign listener after the first `Ready` as a startup port collision
- never repeat the unsent signal of a superseded spawn, or repeat one that was sent
- refuse metrics while the listener is lost
- accept an abort timer of another launch, or answer one for a removed service with the wrong reason
- keep a request that waits for the next launch when the stop for sleep is called off
- treat a limit of 0 unreadable checks as no limit

### Breaks of the memory budget rules

Each rule was broken once in a scratch copy of `src/kernel/`:

| Break | Model tests that fail |
| --- | --- |
| Do not count a superseded launch as unmeasured memory | `formal_memory_budget` |
| Report on every check, even with nothing to say | `formal_memory_budget` |
| Say nothing while memory is unmeasured | `formal_eviction`, `formal_memory_budget`, `formal_reachability` |
| Say nothing while memory is still being freed | `formal_eviction` |
| Evict when use is exactly the budget | `formal_memory_budget` |
| Evict more while enough memory is already being freed | `formal_eviction` |
| Choose the newest service | `formal_eviction`, `formal_linearizability` |
| Break a tie with the larger id | `formal_eviction` |
| Choose a service whose own memory was not measured | `formal_eviction` |
| Do not say which services were skipped for that reason | `formal_eviction` |
| Choose a service that has blockers | `formal_eviction`, `formal_memory_budget` |
| Let a later report clear the worker mark | `formal_eviction`, `formal_shared_decisions` and its two variants |
| Forget a superseded launch once it is out of our control, or do not report it | `formal_memory_budget` |
| Keep reporting an orphaned service after its own exit was confirmed, or do not report it before | `formal_memory_budget` |
| Do not count given-up launches toward the limit on a start, or let one too many in | `formal_composed_lifecycle` |
| Count only given-up launches toward the limit | `formal_composed_lifecycle` |
| Refuse to remove a service at the limit | `formal_composed_lifecycle` |
| Forget orphaned launches on removal, or when a new launch starts | `formal_memory_budget` |
| Keep an orphaned launch after its exit was confirmed | `formal_memory_budget` |

No model reaches these cases, so unit tests in `src/kernel/kernel_tests.blood` cover them:

- forget the current launch when its spawn was answered with another nonce
- let an exit end an orphaned launch although it names another nonce or incarnation, or is not newer than the last inspection of that launch
- let any other inspection, or an answer to a check the kernel never asked for, end an orphaned launch
- let one confirmed exit end two orphaned launches
- count memory, blockers, or a stop under way for a service that holds no memory
- drop the check of the limit just before the spawn, leave given-up launches out of it, or let one too many in
- count quarantined ports toward the limit instead of given-up launches
- count the process of the current run toward the limit
- count a page request that the limit refused as activity
- forget a spawn that is in flight when the service is stopped by hand
- accept the launch nonce of an earlier launch that may still be running
- choose a service that holds no memory, or one measured at 0 bytes
- ignore an unmeasured launch when the caller says the service holds no memory
- let an old job report, or one about another incarnation, mark a worker or take away trust

No model puts a service with measured memory and an unmeasured superseded launch up for eviction. A unit test in `src/kernel/kernel_tests.blood` checks that it can still be chosen.

### Breaks of the rules for an ended root

Each rule was broken once in a scratch copy of `src/kernel/reducer.blood`, and each break made at least one test fail. `formal_root_exited` catches every break except these, which unit tests in `src/kernel/kernel_tests.blood` catch:

- a drain that is called off after the root ended makes the app ready again
- a listener observation still counts after the root ended
- a port collision retry probes a launch whose root ended
- hold a launch as ours although control over it was already lost
- ignore the watch number of the report, for the current launch or for one that timed out
- ignore the incarnation of the report
- keep the mark when a port collision retry starts the next launch

## Bounds, fairness assumptions, and what is not covered

- **Finite bounds:**
  - `formal_routing`: 2 active previews, 1 pre-removed preview, 1 unknown host, up to 1 relocation per active preview.
  - `formal_wake`: 1 service, 3 callers, 2 monotonic incarnations (`inc 1 < inc 2`, no counter saturation or wrap aliasing), up to 1 drain cancellation per run.
  - `formal_write_safety`: 1 service, 2 requests, 2 incarnations, at most 1 pre-commit retry per request.
  - `formal_process_identity`: 1 service, 2 incarnations, up to 2 post-spawn collision-retry attempts (`max_port_retries: 2`), up to 2 recurring unsuccessful probes per incarnation using emitted effect tokens, Option A `VerifiedDescendant` acceptance and rejection (mismatched root identity, wrong incarnation/port, pre-root start time), delayed `ConfirmedExited`/`UpdateMetrics`/`ListenerOwnershipObserved` rejection from collided launches via active process `launch_nonce` correlation, startup timeout during `ReservePort`, late `PortReserved` disposal across `UnexpectedState`, `IncarnationMismatch`, and `OperationKindMismatch`, replayed `PortReserved` protection across live `Reserved`, `BoundByIncarnation`, and `Quarantined` ports, and exact live-orphan output checks.
  - `formal_eviction`: 3 services (two tied at `last_active_at = 10`, one newer worker at `last_active_at = 20`), fixed budget `80` with `60` RSS per known service, optional unknown RSS on the worker, up to 1 drain cancellation and 1 repeated budget tick per run.
  - `formal_worker_incarnation_metrics`: 1 worker across 2 full single-step startup and replacement incarnations, testing pre-reservation and pending-spawn metric rejection, zero-job observation, confirmed exit metric reset, stale-incarnation rejection, stale-sequence rejection, orphaning after live loss of control, and `Orphaned` metric rejection.
  - `formal_composed_lifecycle`: 2 services, 2 callers, 2 incarnations on service 0, `max_superseded_spawns: 2`, covering live `Unavailable` with recovery, and `control_capable: false` authorization revocation, across `Starting`, `Ready`, and `Draining` followed by `RemoveWorktree` and stale `DrainTimerExpired`, `Orphaned` and `Stopping` removal, late `PortReserved` disposal after `RemoveWorktree`, held-port protection for active `SupersededSpawn` records and sibling service ports, persistent `quarantined_ports` protection after superseded-spawn quarantine removes the superseded record and across later incarnations, exact full `SendSignal` `ProcessEvidence` and `effect_id` checks, capacity saturation by launches we wait for, launches we gave up, or one of each (`503 SpawnBackpressure`), a confirmed exit of a given-up launch (no fairness is assumed for it), `SpawnFailed`, verified late-spawn termination and port release, and unverified late-spawn orphaning with `QuarantinePort`.
  - `formal_shared_decisions` and `formal_shared_decisions_not_restartable`: 1 worker service, 1 page caller, 2 incarnations, and 2 clock readings further apart than `max_job_sample_age`. A launch is one action that covers port, spawn, and readiness. Effect and lease counters reset while nothing issued from them is outstanding. `revision` and `last_metrics_seq` reset after every action. Stale ids therefore stay with the other models. Inspections after orphaning also stay with `formal_process_identity`.
  - `formal_not_ready`: 1 service, 1 launch from its spawn result on, spawned under our control or out of it, at most 1 request that sent nothing yet and 1 open stream, and a limit of 2 unreadable checks instead of the product's 8. The host owns the 10 second timer, so the model only sees it expire. Effect, lease, revision, and watch numbers restart after every action, so stale ids stay with the other models. No other model sends `UnreadableTimerExpired`: this one covers an old timer id while the process is unreadable, and a unit test covers a timer of another launch and of a removed service.
  - `formal_shared_decisions_first_job_report`: the same bounds, with a service that was not registered as a worker.
  - `formal_memory_budget`: 1 pinned service, 2 launches, at most 1 earlier launch that is superseded or out of our control, a current run that can get out of our control once it is ready, removal only while no run is under our control, 60 bytes per measured run, and budgets of 60 and 59 bytes. The service is pinned, so checks only report and never evict. Choosing victims belongs to `formal_eviction`.
  - `formal_root_exited`: 1 service and 2 launches, the second only after nothing of the first is left, at most 1 request that sent nothing yet and 1 open stream. The first start can time out before its process is reported. The model assumes that the host reports truthfully whether processes of the launch still live. The timer that gives up open streams never fires, losing a listener or control belongs to `formal_not_ready`, and what follows after a launch was given up belongs to `formal_memory_budget`. Unit tests cover the port collision retry. The model also leaves out a second launch beside one that timed out. A unit test covers that start and its limit when the root of the older launch has ended, and `formal_composed_lifecycle` and `formal_memory_budget` cover it when the root has not ended.
- **Fairness assumptions (temporal liveness):**
  - Enabled startup steps eventually produce a terminal outcome (`ReadinessOk` or `StartupTimeout`; both success and failure remain permitted).
  - Enabled drain expirations, signal completions, and confirmed process exits eventually fire.
  - Memory budget ticks and reclamation steps eventually fire when enabled.
  - Optional user commands (`S0RemoveWorktree`) are separated from environmental progress laws so liveness never depends on a user deleting a worktree.
- **Not covered by this formal suite:**
  - Whether the host reports the end of a root process correctly. It must send `RootExitedObserved` while a verified process of the launch still lives, `ConfirmedExited` or `AlreadyExited` only when none does, and `Unavailable` when it cannot tell. The result of a check of the root's PID alone must never be passed on as the exit of the launch. A signal then goes to the living verified processes, never to the PID of the ended root.
  - Open points about an ended root whose remaining processes then cannot be read. They must be decided before the daemon calls the reducer, because the kernel treats such an app like any other unreadable process and the planned daemon behavior differs:
    - Stop: the kernel refuses it. The daemon is to accept it, try for a while, and then answer `SERVICE_STOP_UNCONFIRMED`.
    - Start: the kernel refuses it. The daemon is to answer that the service is already running.
    - A start that lost its root and is also unreadable at its deadline waits without a signal until somebody stops it.
  - An orphaned launch whose exit nobody reports. Its service is then listed as unmeasured for good, also after removal, because the kernel has no other proof that the process is gone. The host should keep watching such a process and report its exit with the launch nonce the kernel issued. Such a launch also keeps its place under `max_superseded_spawns`, so enough of them block every start until the service is removed.
  - The limit on `quarantined_ports`. There is none: a port stays quarantined after the exit is confirmed.
  - A start allowed again after a confirmed exit. The composed model has only 2 launches, so unit tests cover it. They also cover the second check of the limit just before the spawn, which no event sequence can make fail.
  - A new process that cannot be identified right after it is spawned. `ProcessSpawned` needs a full identity, and `SpawnFailed` releases the port, so neither fits. The rule is the same as for any other unreadable process: keep the launch and the port, and send no signal.
  - Retrying an explicit stop. The kernel refuses a stop while the process is unreadable and calls it off when its signal could not be sent. It does not remember the stop, so the host has to send it again.
  - How the host reports a root process it verified while the scan of its descendants was incomplete. The kernel has no input of its own for this. The model covers the two parts separately: an identified process, and a listener that is `Unavailable`.
  - How often the host probes and checks, and that the abort timer really lasts at least 10 seconds.
  - The live daemon (`src/daemon/`). It does not call `bdev.kernel.step`. Apart from `decide_admission` and `keep_running_reasons` for sleeping apps it makes its own lifecycle decisions, which integration tests cover instead.
  - Real OS process spawning, `proc_pidinfo` and `/proc` start-time extraction, `lsof` and socket inode listener inspection, POSIX signal delivery, TCP loopback binding, and disk persistence. Phase 3 host runtime integration tests and `.cursor/skills/verify-blood-localhost/SKILL.md` cover those layers.
  - Unbounded `N`-service scaling beyond the finite domains listed above (Blood runtime checks and unit tests still enforce checked arithmetic overflow and slice bounds).

## Diagnosing failures: real bug vs modeling error

When `BLOOD_NO_VERDICT_CACHE=1 ./scripts/ci/verify-formal-inventory.sh` fails, read the `FailureId` (`suite op kind`) and witness trace:

- **`conform.drift` or `conform.output` on a production `refine_out` test:**
  1. Replay the shortest witness action sequence step by step against `src/kernel/reducer.blood`, `src/kernel/decisions.blood`, and `src/kernel/eviction.blood`.
  2. Check `docs/contract.md` and the eleven properties above. If the production reducer broke a contract promise (for example publishing `Ready` without `VerifiedOwned`, retrying after `Committed`, miscounting `pending_reclaim_bytes`, accepting pre-spawn or stale worker metrics, signaling after `Unavailable`, leaving signal authorization active after `control_capable: false`, emitting stale effect tokens, or falling back on `Removed`), fix `src/kernel/`. Never weaken the model or `check_out` to make a real bug pass.
  3. If an intentional contract or effect-ordering change was made (for example adding a new `Effect` variant or changing an intentional error code), update the reference model, `check_out`, and `docs/contract.md` together, confirm all 79 mutants still trip their pinned `(op, FailureKind)`, and only then advance `Sync commit`.
- **`conform.accepted` or `conform.refused`:**
  - `conform.accepted` means the production reducer accepted an action the model marks illegal (`Model.step == .None`). Check missing `RevisionMismatch`, `ServiceRemoved`, `OperationKindMismatch`, or state-precondition guards in `src/kernel/reducer.blood`.
  - `conform.refused` means the production reducer rejected a legal transition. Check whether an over-strict precondition or test SUT mapping drifted.
- **`liveness` failure (`Witness.Lasso`):**
  - Inspect the lasso stem and cycle. If a real waiter can starve or an over-budget state with eligible victims can livelock, fix the transition logic in `src/kernel/`. Only adjust fairness laws if an external completion event was genuinely missing from `Temporal.law`.
- **`SURVIVED` or `WRONG_FAILURE` on a mutant test:**
  - A mutant surviving means the specification or `check_out` was weakened and no longer catches that bug class. Restore the missing invariant or output assertion before merging.
- **`verify-formal-inventory.sh` failure:**
  - If it says a mutant test no longer runs its mutant, restore the test body. When a mutant is added on purpose, add its row to `MUTANTS` in `scripts/ci/check-formal-mutants.py`.
  - Check whether a required `@tag("formal")` test was renamed, skipped, deleted, or run from verdict cache, or whether `verify` leaked into runtime `deps` in `package.blood` or gained capabilities or FFI access.
