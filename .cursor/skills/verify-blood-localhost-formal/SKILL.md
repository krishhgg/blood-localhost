---
name: verify-blood-localhost-formal
description: Formal verification skill for the Blood Localhost pure lifecycle kernel (src/kernel/). Use whenever reading, editing, or reviewing src/kernel/types.blood, src/kernel/effects.blood, src/kernel/eviction.blood, src/kernel/reducer.blood, docs/contract.md lifecycle states, or any code touching host routing, single-flight wake, Draining vs Stopping transitions, upstream write-commit safety, process and listener identity checks, worker metric resets, memory-budget LRU eviction, superseded spawn backpressure, or worktree removal tombstones.
---

# Verify Blood Localhost formal properties

This skill runs exhaustive native Blood `pkg/verify` checks against the production lifecycle reducer in `src/kernel/`. Every reference `Model<S, A>` and signal-authorization check in `src/kernel/formal_tests.blood` is written without calling production helpers and checked against `bdev.kernel.step` using `try_explore`, `try_liveness`, `try_refine_out` (`max_stutter: 0`, verifying full exact ordered `Vec<Effect>` outputs across all seven models with zero partial wildcards on semantic fields), `try_linearizable`, `ReachTracker`, and `verify.breaks`.

## Tool choice

This suite uses Blood's first-party `pkg/verify` package (`test_deps` only, `Blood 0.0.23`, `caps: []`, `allow_ffi: false`). Every developer and CI runner already installs `blood 0.0.23`, so checks need no external model checker, run in under one second, and verify the real production reducer state and exact ordered `Vec<Effect>` output stream instead of a hand-translated model.

## Coverage record and sync commit

- Covered production files:
  - `src/kernel/types.blood` (`ServiceId`, `Revision`, `Incarnation`, `RequestId`, `LeaseId`, `EffectId`, `PendingOpKind`, `PendingOp`, `InternalState`, `InternalState.public_state`, `ServiceRecord.public_projection`, `WritePhase`, `ActiveLease`, `WakeWaiter`, `SupersededSpawn`, `ServiceMetrics`, `State`)
  - `src/kernel/effects.blood` (`ProcessEvidence`, `InspectionOutcome`, `ObservationSource`, `LoopbackFamily`, `EndpointAddress`, `LoopbackEndpoint`, `ListenerRelationship`, `ListenerOwnership`, `SignalKind`, `SignalOutcome`, `SpawnFailureReason`, `PortReservation`, `RejectCode`, `OrphanReason`, `StaleReason`, `Effect`, `Event`, `StepError`)
  - `src/kernel/eviction.blood` (`eviction_blockers`, `is_eviction_eligible`, `occupies_physical_memory`, `compute_memory_accounting`, `select_lru_victim_index`, `build_budget_unmet_report`, `checked_add_u64`, `checked_sub_u64`)
  - `src/kernel/reducer.blood` (`step`)
- Formal suite and gate files:
  - `src/kernel/formal_tests.blood` (`@tag("formal")`)
  - `scripts/ci/verify-formal-inventory.sh`
- Sync commit (`src/kernel/` last verified true to the formal models): `818c03390eb375320bafaeb9e80cf568794745c6`

Before trusting a change to `src/kernel/`, check whether production kernel code moved past the sync commit:

```sh
git diff 818c03390eb375320bafaeb9e80cf568794745c6..HEAD -- src/kernel/types.blood src/kernel/effects.blood src/kernel/eviction.blood src/kernel/reducer.blood
```

If that diff is non-empty, inspect every changed transition, update the models or production code until they agree, run the full formal gate, and advance `Sync commit` only after confirming model-to-code fidelity. For broader drift recovery across changes that did not recheck this skill, use `/maintain-formal-verification-skill`.

## Properties and harms in plain language

1. **Exact host routing and permanent removal tombstones (`formal_routing`).**
   - Property: Requests route only by exact normalized hostname match, removed worktrees always return `410 WorktreeRemoved`, and unknown hosts always return `404 UnknownHost`.
   - Harm if broken: Traffic for a deleted feature worktree hits `main` or another branch and mutates the wrong database or session.
2. **Single-flight wake, leader cancellation, and `Draining` vs `Stopping` non-confusion (`formal_wake`).**
   - Property: Concurrent cold requests share one startup flight, cancelling the wake leader never cancels startup for other waiters, readiness forwards every waiter in exact FIFO `(request_id, incarnation, lease_id, endpoint)` order without duplicates or omissions, stale incarnation completions are ignored even when `effect_id` and process fields match, allowlisted HMR upgrades never cancel drains or trigger wake loops, reversible `Draining` cancels back to `Ready` on the same incarnation, and irreversible `Stopping` queues callers for the next incarnation even though both project to public `"draining"`.
   - Harm if broken: Cold starts spawn duplicate servers on colliding ports, one cancelled tab kills startup for other callers, stale events corrupt a newer process, readiness duplicates or drops queued requests, or a request gets forwarded to a dying process.
3. **Upstream write-commit safety and exactly-once lease accounting (`formal_write_safety`).**
   - Property: Requests may retry at most once before the first upstream byte (`PreCommit`), never auto-retry after `Committed` or `ResponseStarted` (failing as `Ambiguous` instead), crashes assign exact per-`request_id` `FailRequestAmbiguous` versus `RejectRequest` outcomes without swapping callers, and duplicate lease releases never decrement active connection counts a second time.
   - Harm if broken: Non-idempotent `POST` mutations run twice on a server restart, the wrong caller receives an ambiguous error instead of a safe retryable failure, or a duplicate release undercounts active HTTP traffic and lets eviction kill a busy server.
4. **Process ownership, Option A descendant listener ownership, post-spawn collision retry, tentative port disposal, host-supplied nonces, endpoint preservation, typed operation correlation, and startup deadlines (`formal_process_identity`).**
   - Property: Publishing `Ready` requires verified 5-tuple root process identity `(pid, pgid, start_unix, start_usec, launch_nonce)`, `control_capable`, fresh host-supplied non-zero `launch_nonce` via `Event.PortReserved`, structured `ListenerOwnership.VerifiedOwned` bound to `(root_process, incarnation, endpoint)` on exact loopback (`127.0.0.1` or `::1`, rejecting wildcards/non-loopback) for either `ListenerRelationship.Root` (exact PID + start time) or `ListenerRelationship.VerifiedDescendant` (`listener_pid != root_pid` and `(listener_start_unix, listener_start_usec) >= (root_start_unix, root_start_usec)`), and a passing probe. Publishing stores `published_endpoint` on `ServiceRecord`, and `Effect.ForwardRequest` carries that exact verified IPv4 or IPv6 `LoopbackEndpoint` (preserved across reversible `Draining` back to `Ready` and cleared on non-live transitions). Route authorization stays strictly separate from signal authorization (`SendSignal` always targets verified `root_process`, never a descendant or foreign PID). Post-spawn `ListenerOwnership.ForeignOwner` during startup cleanly terminates only our verified owned child while preserving waiters and incarnation `startup_deadline_id`, releases the collided port on exit, resets per-launch watch/sample sequences, and retries up to `max_port_retries` with a fresh port and fresh host launch nonce (failing cleanly once exhausted). `Event.ProcessInspectionObserved`, `Event.UpdateMetrics`, and `Event.ListenerOwnershipObserved` all correlate with active `launch_nonce` before advancing sequence counters so delayed observations or metric samples from a collided launch attempt under the same incarnation are ignored (`StaleReason.LaunchNonceMismatch`) without finalizing, poisoning, or killing the replacement launch. Rejected late/stale `PortReserved` completions explicitly dispose unheld tentative reservations (`ReleasePort`) without ever releasing an accepted live or quarantined reservation. Failed startup cleanup does not require listener ownership. Unverified or mismatched identities transition to `Orphaned` with signal authorization revoked and emit zero `SendSignal` commands. Solicited completions validate both `incarnation` and `(PendingOpKind, effect_id)` using exact emitted effect tokens, unsolicited observations enforce monotonic `watch_seq`, pre-spawn `ConfirmedExited` cannot finalize startup, re-probes emit fresh full `ProbeReadiness` tokens while preserving `startup_deadline_id`, and live orphan transitions emit exact ordered `Vec<Effect>` lists with no extra intervening effects.
   - Harm if broken: `bdev` routes user traffic to a foreign, wildcard, or wrong-address-family server, accepts an unverified/pre-root/wrong-incarnation descendant listener, kills a foreign listener on port collision, lets delayed metrics or listener observations from a collided launch poison or kill its live replacement, drops waiters or livelocks past `max_port_retries`, releases an active live port reservation on a duplicate completion, leaks tentative port reservations, kills an unrelated OS process whose PID was recycled, accepts a probe completion as a port reservation, emits stale probe tokens, or loses the startup timeout after transient readiness retries.
5. **Deterministic LRU eviction, blockers, unknown RSS, and pending-reclamation accounting (`formal_eviction`).**
   - Property: Eviction selects eligible `Ready` services by oldest `last_active_at` with smallest `service_id` tie-breaking, blocks on pins, non-restartable flags, active HTTP or SSE, stateful WebSockets, running jobs, or missing worker job visibility, ignores allowlisted HMR sockets, keeps `Draining` and `Stopping` services in physical RSS until `ConfirmedExited`, tracks pending reclamation separately so repeated budget ticks neither over-evict nor double-signal, emits `Effect.BudgetUnmet` whenever `physical_rss_bytes > budget_bytes` or `unknown_rss_services` is non-empty (with `remaining_deficit_bytes == 0` when known physical RSS is within budget so unknown-RSS compliance uncertainty is never silently suppressed), and emits exact `ArmDrainTimer`, `ReleaseLease`, and `BudgetUnmetReport` service identities.
   - Harm if broken: Memory pressure kills pinned services, drops live stateful WebSockets or unobserved background jobs, kills newly used previews before idle ones, silently reports budget compliance while live services have unmeasured RSS, misreports blocked services, or kills extra servers while earlier victims are still shutting down.
6. **Worker metric resets, pre-spawn rejection, and correlated sample monotonicity (`formal_worker_incarnation_metrics`).**
   - Property: `Event.UpdateMetrics` requires `process != .None` and an eligible live state (`Starting`, `Ready`, `Draining`, or `Stopping`), rejecting pre-reservation, pending-spawn, `Stopped`, `Sleeping`, `Failed`, `Orphaned`, and `Removed` samples with `IgnoreStaleEvent` without advancing `last_metrics_seq`. Confirmed exit and incarnation replacement clear `rss_bytes`, reset worker `running_jobs` to `.None`, and clear sample sequence tracking so every new worker incarnation starts blocked with `JobVisibilityUnavailable`. Obsolete incarnations and non-increasing `sample_seq` values are rejected with `IgnoreStaleEvent`, and every intermediate startup and replacement step emits exact ordered `Vec<Effect>` commands.
   - Harm if broken: A pre-spawn or restarted worker inherits `running_jobs: Some(0)` before a real process is observed, or accepts a delayed metric sample and gets evicted while running an unobserved background job.
7. **Cross-service composed lifecycle under removal, live authorization revocation, late reservation disposal, and bounded superseded spawns (`formal_composed_lifecycle`).**
   - Property: Fresh `InspectionOutcome.Unavailable`, `InspectionOutcome.Observed { control_capable: false }`, or `InspectionOutcome.IdentityMismatch` during post-spawn `Starting`, `Ready`, `Draining`, or `Stopping` revokes `signal_authorized`, unpublishes the route, quarantines the port, and transitions to `Orphaned` (or preserves `Removed` tombstone if already removed) without signaling; subsequent `RemoveWorktree` and stale `DrainTimerExpired` emit zero `SendSignal` commands. Removing one worktree isolates sibling services, rejects every waiter and pre-commit lease by exact `request_id` with `410 WorktreeRemoved`, fails every committed lease by exact `request_id` with `FailRequestAmbiguous`, emits `SendSignal` only when authorized (with exact full root `ProcessEvidence` and `effect_id`, even after a `VerifiedDescendant`-published `Ready`), never duplicates termination signaling during `Stopping`, disposes late post-removal `PortReserved` tentative reservations with `ReleasePort`, and emits `PersistTombstone`. Spawning reserves superseded-spawn capacity up front (`503 SpawnBackpressure` when saturated), `SpawnFailed` closes launches cleanly, verified late children receive exact `SendSignal(Terminate)` and `ReleasePort` on exit, and unverified late children emit `QuarantinePort` and `RecordOrphaned` without any signal.
   - Harm if broken: Deleting a worktree resurrects a dead route, disrupts sibling previews, signals an unrelated PID after authorization loss or orphaning, double-signals a stopping process, leaks post-removal port reservations, or leaks an untracked child process under capacity saturation.

## How to run

Run the mandatory uncached formal and inventory gate from the repository root:

```sh
BLOOD_NO_VERDICT_CACHE=1 ./scripts/ci/verify-formal-inventory.sh
```

This script verifies `blood pkg info verify --json` (`test_only: true`, `caps: []`, `allow_ffi: false`) and parses `package.blood` with a balanced-bracket scan to keep `verify` out of runtime `deps`. It then runs `BLOOD_NO_VERDICT_CACHE=1 blood test --json --tag formal`, checks that all 49 required tests executed without verdict caching, and rejects any missing, skipped, refused, or failed test.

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
| `ProcessIdentityModel` (`ProcIdSut`) | `ProcessEvidence.matches_identity`, `ListenerOwnership.authorizes_route_publish`, `PortReservation.reserved_port_for`, `PendingOpKind` and `ObservationSource` validation, `startup_deadline_id` tracking, `step` arms `PortReserved`, `ProcessSpawned`, `SpawnFailed`, `ReadinessObserved`, `StartupTimedOut`, `ListenerOwnershipObserved`, `ProcessInspectionObserved`, `SignalResultObserved` |
| `EvictionModel` (`EvictSut`) | `eviction_blockers`, `is_eviction_eligible`, `occupies_physical_memory`, `compute_memory_accounting`, `select_lru_victim_index`, `build_budget_unmet_report`, `step` arms `SetEvictionPolicy`, `UpdateMetrics`, `IncomingRequest`, `ReleaseLease`, `MemoryBudgetTick`, `InitiateDrain`, `DrainTimerExpired`, `ProcessInspectionObserved` |
| `WorkerMetricsModel` (`WorkerMetricsSut`) | `reset_process_metrics`, `eviction_blockers`, `revoke_or_orphan_on_inspection`, `step` arms `IncomingRequest`, `PortReserved`, `ProcessSpawned`, `ReadinessObserved`, `ReleaseLease`, `UpdateMetrics`, `InitiateDrain`, `DrainTimerExpired`, `ProcessInspectionObserved` |
| `ComposedLifecycleModel` (`ComposedSut`) | Composed `step` interactions across two services for `IncomingRequest`, `PortReserved`, `ProcessSpawned`, `SpawnFailed`, `ReadinessObserved`, `StartupTimedOut`, `RequestWriteCommitted`, `ReleaseLease`, `InitiateDrain`, `DrainTimerExpired`, `SignalResultObserved`, `ProcessInspectionObserved` (including live `Unavailable` and `control_capable: false` authorization revocation), `RemoveWorktree`, `RelocateWorktree`, and 2-slot superseded-spawn backpressure |

## Measured exact verification coverage

Measured with `BLOOD_NO_VERDICT_CACHE=1` on Apple Silicon macOS (`blood 0.0.23`, native engine, exact unfolded state spaces, `max_stutter: 0`):

| Model | Abstract states | Abstract edges | Depth | Tarjan SCCs | Concrete `refine_out` states | Concrete `refine_out` edges | Concrete depth | Runtime |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `formal_routing` | 120 | 668 | 8 | 24 | 232 | 1272 | 7 | 10.0 ms |
| `formal_wake` | 664 | 1310 | 22 | 152 | 951 | 1824 | 21 | 33.5 ms |
| `formal_write_safety` | 187 | 611 | 9 | 112 | 1101 | 3003 | 11 | 35.8 ms |
| `formal_process_identity` | 170 | 458 | 18 | 44 | 669 | 1326 | 19 | ~65 ms |
| `formal_eviction` | 2172 | 4968 | 14 | 448 | 6360 | 14052 | 14 | 375.8 ms |
| `formal_worker_incarnation_metrics` | 290 | 405 | 22 | N/A | 290 | 405 | 21 | 7.7 ms |
| `formal_composed_lifecycle` | 586 | 1913 | 17 | 317 | 2196 | 6179 | 16 | ~195 ms |

Additional formal checks in the same `@tag("formal")` run:
- `formal_linearizability`: Wing-Gong linearizability with Lowe memoization over five production-driven `bdev.kernel.step` histories (concurrent wake, leader cancel, indeterminate `:info`, cross-service budget LRU with indeterminate touches, and 2-key coupled per-client program order), plus two production-driven negative controls (`prod_mutant_non_linearizable_wrong_lru_victim`, `prod_mutant_non_linearizable_leader_cancel_drops_follower`) and a synthetic verifier self-test (`verifier_selftest_non_linearizable_stale_read`).
- `formal_liveness_negative_control`: Temporal liveness negative control proving a deliberately stranded waiter fails liveness with a concrete `Witness.Lasso` counterexample.
- `formal_reachability`: `verify.ReachTracker` asserting 55 predeclared positive, negative, `Always`, and production-output guard sites across all seven models plus an unreached-site vacuity negative control.
- `formal_mutants_all_38`: `verify.assert_all_break` asserting `Result.Ok(38)` across all 38 pinned mutants.

## Pinned fail-first mutant catalog

Every mutant is pinned by exact `op` and typed `FailureKind` via `verify.breaks`. Unrelated errors, timeouts, or `Bounded`, `Sampled`, or `Unknown` verdicts count as `Survived` and fail CI. Behavioral guard mutants (such as M1, M6, M19, and M21) exercise real reducer transitions via controlled input or pending-operation substitutions in the test SUT, whereas cold scratch-break validation tests literal source edits in `src/kernel/`.

| # | Mutant | Model | Pinned `op` | Pinned `FailureKind` | Shortest reproducible witness |
| ---: | --- | --- | --- | --- | --- |
| 1 | `mutant_drop_incarnation_check` | `formal_wake` | `stale_readiness_inc1` | `conform.drift` | `arrive_c0 -> port_reserved -> process_spawned -> startup_timeout -> arrive_c1 -> signal_signaled -> confirmed_exited -> port_reserved -> process_spawned -> stale_readiness_inc1` |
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
| 28 | `mutant_descendant_bad_root_identity` | `formal_process_identity` | `readiness_descendant_bad_root` | `conform.drift` | `port_reserved -> spawn_capable -> wrong_kind_port_reserved_during_probe -> duplicate_port_reserved_live_port -> readiness_descendant_bad_root` |
| 29 | `mutant_descendant_wrong_inc_or_port` | `formal_process_identity` | `readiness_descendant_wrong_inc_or_port` | `conform.drift` | `port_reserved -> spawn_capable -> wrong_kind_port_reserved_during_probe -> duplicate_port_reserved_live_port -> readiness_descendant_bad_root -> readiness_descendant_wrong_inc_or_port` |
| 30 | `mutant_descendant_pre_root_start_time` | `formal_process_identity` | `readiness_descendant_pre_root_start` | `conform.drift` | `port_reserved -> spawn_capable -> wrong_kind_port_reserved_during_probe -> duplicate_port_reserved_live_port -> readiness_descendant_bad_root -> readiness_descendant_wrong_inc_or_port -> readiness_descendant_pre_root_start` |
| 31 | `mutant_signal_foreign_listener_on_collision` | `formal_process_identity` | `readiness_foreign_owner` | `conform.drift` | `port_reserved -> spawn_capable -> readiness_foreign_owner` |
| 32 | `mutant_release_live_port_on_stale_port_reserved` | `formal_process_identity` | `duplicate_port_reserved_live_port` | `conform.output` | `port_reserved -> spawn_capable -> wrong_kind_port_reserved_during_probe -> duplicate_port_reserved_live_port` |
| 33 | `mutant_collision_retry_drops_waiters` | `formal_process_identity` | `readiness_foreign_owner` | `conform.drift` | `port_reserved -> spawn_capable -> readiness_foreign_owner` |
| 34 | `mutant_collision_retry_ignores_retry_bound` | `formal_process_identity` | `readiness_foreign_owner` | `conform.drift` | `port_reserved -> spawn_capable -> readiness_foreign_owner -> signal_already_exited -> port_reserved -> spawn_capable -> readiness_foreign_owner` |
| 35 | `mutant_stale_collided_exit_finalizes_retry` | `formal_process_identity` | `stale_collided_exit_after_retry` | `conform.drift` | `port_reserved -> spawn_capable -> readiness_foreign_owner -> signal_already_exited -> port_reserved -> spawn_capable -> stale_collided_exit_after_retry` |
| 36 | `mutant_stale_collided_metrics_accepted` | `formal_process_identity` | `stale_collided_metrics_after_retry` | `conform.output` | `port_reserved -> spawn_capable -> readiness_foreign_owner -> signal_already_exited -> port_reserved -> spawn_capable -> stale_collided_exit_after_retry -> stale_collided_metrics_after_retry` |
| 37 | `mutant_stale_collided_listener_kills_retry` | `formal_process_identity` | `stale_collided_listener_after_retry` | `conform.drift` | `port_reserved -> spawn_capable -> readiness_foreign_owner -> signal_already_exited -> port_reserved -> spawn_capable -> stale_collided_exit_after_retry -> stale_collided_metrics_after_retry -> readiness_verified_owned -> stale_collided_listener_after_retry` |
| 38 | `mutant_suppress_unknown_rss_budget_uncertainty` | `formal_eviction` | `budget_tick` | `conform.output` | `budget_tick` (with known `physical_rss_bytes <= budget_bytes` and a live service having `rss_bytes == None`) |

## Bounds, fairness assumptions, and what is not covered

- **Finite bounds:**
  - `formal_routing`: 2 active previews, 1 pre-removed preview, 1 unknown host, up to 1 relocation per active preview.
  - `formal_wake`: 1 service, 3 callers, 2 monotonic incarnations (`inc 1 < inc 2`, no counter saturation or wrap aliasing), up to 1 drain cancellation per run.
  - `formal_write_safety`: 1 service, 2 requests, 2 incarnations, at most 1 pre-commit retry per request.
  - `formal_process_identity`: 1 service, 2 incarnations, `max_port_retries: 2`, up to 2 recurring unsuccessful probes per incarnation using emitted effect tokens, Option A `Root` and `VerifiedDescendant` listener ownership checks (including invalid root identity, wrong incarnation/port, and pre-root descendant start time), bounded post-spawn foreign-listener collision retry (waiter preservation, deadline preservation, foreign-PID non-signaling, retry exhaustion), wrong-kind tentative port disposal vs duplicate live-port non-release, startup-timeout, and exact live-orphan output checks.
  - `formal_eviction`: 3 services (two tied at `last_active_at = 10`, one newer worker at `last_active_at = 20`), fixed budget `80` with `60` RSS per known service, optional unknown RSS on the worker, up to 1 drain cancellation and 1 repeated budget tick per run.
  - `formal_worker_incarnation_metrics`: 1 worker across 2 full single-step startup and replacement incarnations, testing pre-reservation and pending-spawn metric rejection, zero-job observation, confirmed exit metric reset, stale-incarnation rejection, stale-sequence rejection, live `Unavailable` orphaning, and `Orphaned` metric rejection.
  - `formal_composed_lifecycle`: 2 services, 2 callers, 2 incarnations on service 0, `max_superseded_spawns: 2`, covering live `Unavailable` and `control_capable: false` authorization revocation across `Starting`, `Ready`, and `Draining` followed by `RemoveWorktree` and stale `DrainTimerExpired`, `Orphaned` and `Stopping` removal, exact full `SendSignal` `ProcessEvidence` and `effect_id` checks, capacity saturation (`503 SpawnBackpressure`), `SpawnFailed`, verified late-spawn termination and port release, and unverified late-spawn orphaning with `QuarantinePort`.
- **Fairness assumptions (temporal liveness):**
  - Enabled startup steps eventually produce a terminal outcome (`ReadinessOk` or `StartupTimeout`; both success and failure remain permitted).
  - Enabled drain expirations, signal completions, and confirmed process exits eventually fire.
  - Memory budget ticks and reclamation steps eventually fire when enabled.
  - Optional user commands (`S0RemoveWorktree`) are separated from environmental progress laws so liveness never depends on a user deleting a worktree.
- **Not covered by this formal suite:**
  - Real OS process spawning, `proc_pidinfo` and `/proc` start-time extraction, `lsof` and socket inode listener inspection, POSIX signal delivery, TCP loopback binding, and disk persistence. Phase 3 host runtime integration tests and `.cursor/skills/verify-blood-localhost/SKILL.md` cover those layers.
  - Unbounded `N`-service scaling beyond the finite domains listed above (Blood runtime checks and unit tests still enforce checked arithmetic overflow and slice bounds).

## Diagnosing failures: real bug vs modeling error

When `BLOOD_NO_VERDICT_CACHE=1 ./scripts/ci/verify-formal-inventory.sh` fails, read the `FailureId` (`suite op kind`) and witness trace:

- **`conform.drift` or `conform.output` on a production `refine_out` test:**
  1. Replay the shortest witness action sequence step by step against `src/kernel/reducer.blood` and `src/kernel/eviction.blood`.
  2. Check `docs/contract.md` and the seven properties above. If the production reducer broke a contract promise (for example publishing `Ready` without `VerifiedOwned`, retrying after `Committed`, miscounting `pending_reclaim_bytes`, accepting pre-spawn or stale worker metrics, leaving signal authorization active after `Unavailable` or `control_capable: false`, emitting stale effect tokens, or falling back on `Removed`), fix `src/kernel/`. Never weaken the model or `check_out` to make a real bug pass.
  3. If an intentional contract or effect-ordering change was made (for example adding a new `Effect` variant or changing an intentional error code), update the reference model, `check_out`, and `docs/contract.md` together, confirm all 38 mutants still trip their pinned `(op, FailureKind)`, and only then advance `Sync commit`.
- **`conform.accepted` or `conform.refused`:**
  - `conform.accepted` means the production reducer accepted an action the model marks illegal (`Model.step == .None`). Check missing `RevisionMismatch`, `ServiceRemoved`, `OperationKindMismatch`, or state-precondition guards in `src/kernel/reducer.blood`.
  - `conform.refused` means the production reducer rejected a legal transition. Check whether an over-strict precondition or test SUT mapping drifted.
- **`liveness` failure (`Witness.Lasso`):**
  - Inspect the lasso stem and cycle. If a real waiter can starve or an over-budget state with eligible victims can livelock, fix the transition logic in `src/kernel/`. Only adjust fairness laws if an external completion event was genuinely missing from `Temporal.law`.
- **`SURVIVED` or `WRONG_FAILURE` on a mutant test:**
  - A mutant surviving means the specification or `check_out` was weakened and no longer catches that bug class. Restore the missing invariant or output assertion before merging.
- **`verify-formal-inventory.sh` failure:**
  - Check whether a required `@tag("formal")` test was renamed, skipped, deleted, or run from verdict cache, or whether `verify` leaked into runtime `deps` in `package.blood` or gained capabilities or FFI access.
