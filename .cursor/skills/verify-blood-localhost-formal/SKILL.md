---
name: verify-blood-localhost-formal
description: Formal verification skill for the Blood Localhost pure lifecycle kernel (src/kernel/). Use whenever reading, editing, or reviewing src/kernel/types.blood, src/kernel/effects.blood, src/kernel/eviction.blood, src/kernel/reducer.blood, docs/contract.md lifecycle states, or any code touching host routing, single-flight wake, Draining vs Stopping transitions, upstream write-commit safety, process and listener identity checks, memory-budget LRU eviction, or worktree removal tombstones.
---

# Verify Blood Localhost formal properties

This skill runs exhaustive native Blood `pkg/verify` checks against the real production lifecycle reducer in `src/kernel/`. Every reference `Model<S, A>` in `src/kernel/formal_tests.blood` is written independently of production helpers and checked against `bdev.kernel.step` using `try_explore`, `try_liveness`, `try_refine_out` (`max_stutter: 0`), `try_linearizable`, `ReachTracker`, and `verify.breaks`.

## Tool choice

This suite uses Blood's first-party `pkg/verify` package (`test_deps` only, `Blood 0.0.23`, `caps: []`). Every developer and CI runner already has `blood 0.0.23`, so checks require no external model checker, run in under one second, and verify the real production reducer state and exact ordered `Vec<Effect>` output stream rather than a disconnected hand model.

## Coverage record and sync commit

- Covered production files:
  - `src/kernel/types.blood` (`ServiceId`, `Revision`, `Incarnation`, `RequestId`, `LeaseId`, `EffectId`, `InternalState`, `InternalState.public_state`, `ServiceRecord.public_projection`, `WritePhase`, `ActiveLease`, `WakeWaiter`, `SupersededSpawn`, `ServiceMetrics`, `State`)
  - `src/kernel/effects.blood` (`ProcessEvidence`, `InspectionOutcome`, `ListenerOwnership`, `SignalKind`, `SignalOutcome`, `PortReservation`, `Effect`, `Event`, `StepError`)
  - `src/kernel/eviction.blood` (`eviction_blockers`, `is_eviction_eligible`, `occupies_physical_memory`, `compute_memory_accounting`, `select_lru_victim_index`, `build_budget_unmet_report`, `checked_add_u64`, `checked_sub_u64`)
  - `src/kernel/reducer.blood` (`step`)
- Formal suite and gate files:
  - `src/kernel/formal_tests.blood` (`@tag("formal")`)
  - `scripts/ci/verify-formal-inventory.sh`
- Sync commit (`src/kernel/` last verified true to the formal models): `b7048a8902ee302ff3e0be64baf2edaa36468d25`

Before trusting a change to `src/kernel/`, check whether production kernel code moved past the sync commit:

```sh
git diff b7048a8902ee302ff3e0be64baf2edaa36468d25..HEAD -- src/kernel/types.blood src/kernel/effects.blood src/kernel/eviction.blood src/kernel/reducer.blood
```

If that diff is non-empty, inspect every changed transition, update the models or production code until they agree, run the full formal gate, and advance `Sync commit` only after confirming model-to-code fidelity. For broader drift recovery across changes that did not recheck this skill, use `/maintain-formal-verification-skill`.

## Properties and harms in plain language

1. **Exact host routing and permanent removal tombstones (`formal_routing`).**
   - Property: Requests route only by exact normalized hostname match, removed worktrees always return `410 WorktreeRemoved`, and unknown hosts always return `404 UnknownHost`.
   - Harm if broken: Traffic for a deleted feature worktree silently hits `main` or another branch and mutates the wrong database or session.
2. **Single-flight wake, leader cancellation, and `Draining` vs `Stopping` non-confusion (`formal_wake`).**
   - Property: Concurrent cold requests share one startup flight, cancelling the wake leader never cancels startup for other waiters, stale incarnation completions are ignored, allowlisted HMR upgrades never cancel drains or trigger wake loops, reversible `Draining` cancels back to `Ready` on the same incarnation, and irreversible `Stopping` queues callers for the next incarnation even though both project to public `"draining"`.
   - Harm if broken: Cold starts spawn duplicate servers on colliding ports, one cancelled tab kills startup for other callers, stale events corrupt a newer process, or a request gets forwarded to a dying process.
3. **Upstream write-commit safety and exactly-once lease accounting (`formal_write_safety`).**
   - Property: Requests may retry at most once before the first upstream byte (`PreCommit`), never auto-retry after `Committed` or `ResponseStarted` (failing as `Ambiguous` instead), and duplicate lease releases never decrement active connection counts a second time.
   - Harm if broken: Non-idempotent `POST` mutations run twice on a server restart, or a duplicate release undercounts active HTTP traffic and lets eviction kill a busy server.
4. **Process and listener ownership before publishing or signaling (`formal_process_identity`).**
   - Property: Publishing `Ready` requires verified 5-tuple process identity `(pid, pgid, start_unix, start_usec, launch_nonce)`, `control_capable`, verified loopback listener ownership on the reserved port, and a passing probe; failed startup cleanup does not require listener ownership; unverified or mismatched identities transition to `Orphaned` and never receive a signal.
   - Harm if broken: `bdev` routes user traffic to a foreign server bound on a reused port, or kills an unrelated OS process whose PID was recycled.
5. **Deterministic LRU eviction, blockers, unknown RSS, and pending-reclamation accounting (`formal_eviction`).**
   - Property: Eviction selects strictly eligible `Ready` services by oldest `last_active_at` with smallest `service_id` tie-breaking, blocks on pins, non-restartable flags, active HTTP/SSE, stateful WebSockets, running jobs, or missing worker job visibility (newly registered workers start with `running_jobs: .None` and stay blocked with `JobVisibilityUnavailable` until a trusted `UpdateMetrics` sample reports zero jobs), ignores allowlisted HMR sockets, keeps `Draining` and `Stopping` services in physical RSS until `ConfirmedExited`, and tracks pending reclamation separately so repeated budget ticks do not over-evict or double-signal.
   - Harm if broken: Memory pressure kills pinned services, drops live stateful WebSockets or unobserved background jobs, kills newly used previews before idle ones, or kills extra servers while earlier victims are still shutting down.
6. **Cross-service composed lifecycle under removal and superseded spawns (`formal_composed_lifecycle`).**
   - Property: Removing one worktree during startup, active requests, drain, or stop isolates sibling services, turns active committed leases into `Ambiguous` without retry, rejects pre-commit requests and waiters with `410 WorktreeRemoved`, permanently ignores late readiness completions for the removed or replaced incarnation, and preserves bounded ownership records when `StartupTimedOut` or `RemoveWorktree` supersedes an in-flight `SpawnProcess` before `ProcessSpawned` arrives so a late verified child receives `SendSignal(Terminate)` and `ReleasePort` on exit while an unverified child emits `RecordOrphaned` without any signal.
   - Harm if broken: Deleting a worktree resurrects a dead route when a late health probe finishes, disrupts an unrelated preview in the same daemon, or leaks an unsupervised child process when a spawn completes late.

## How to run

Run the mandatory uncached formal and inventory gate from the repository root:

```sh
BLOOD_NO_VERDICT_CACHE=1 ./scripts/ci/verify-formal-inventory.sh
```

This script verifies `package.blood` keeps `verify` strictly in `test_deps`, runs `BLOOD_NO_VERDICT_CACHE=1 blood test --json --tag formal`, checks that all 21 required tests executed without verdict caching, and rejects any missing, skipped, refused, or failed test.

Run the tagged suite directly during local iteration:

```sh
BLOOD_NO_VERDICT_CACHE=1 blood test --tag formal
```

Run a single model or mutant by test name filter:

```sh
BLOOD_NO_VERDICT_CACHE=1 blood test --tag formal -k formal_eviction
BLOOD_NO_VERDICT_CACHE=1 blood test --tag formal -k formal_mutant_02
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
| `ProcessIdentityModel` (`ProcIdSut`) | `ProcessEvidence.matches_identity`, `ListenerOwnership.authorizes_route_publish`, `PortReservation.reserved_port_for`, `step` arms `PortReserved`, `ProcessSpawned`, `ReadinessObserved`, `StartupTimedOut`, `ListenerOwnershipObserved`, `ProcessInspectionObserved`, `SignalResultObserved` |
| `EvictionModel` (`EvictSut`) | `eviction_blockers`, `is_eviction_eligible`, `occupies_physical_memory`, `compute_memory_accounting`, `select_lru_victim_index`, `build_budget_unmet_report`, `step` arms `SetEvictionPolicy`, `UpdateMetrics`, `IncomingRequest`, `ReleaseLease`, `MemoryBudgetTick`, `InitiateDrain`, `DrainTimerExpired`, `ProcessInspectionObserved` |
| `ComposedLifecycleModel` (`ComposedSut`) | Composed `step` interactions across two services for `IncomingRequest`, `ProcessSpawned`, `ReadinessObserved`, `StartupTimedOut`, `RequestWriteCommitted`, `ReleaseLease`, `InitiateDrain`, `DrainTimerExpired`, `SignalResultObserved`, `ProcessInspectionObserved`, `RemoveWorktree`, `RelocateWorktree` (including superseded in-flight spawn cleanup) |

## Measured exact verification coverage

Measured with `BLOOD_NO_VERDICT_CACHE=1` on Apple Silicon macOS (`blood 0.0.23`, native engine, exact unfolded state spaces, `max_stutter: 0`):

| Model | Abstract states | Abstract edges | Depth | Tarjan SCCs | Concrete `refine_out` states | Concrete `refine_out` edges | Concrete depth | Runtime |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `formal_routing` | 120 | 668 | 8 | 24 | 232 | 1272 | 7 | 9.3 ms |
| `formal_wake` | 664 | 1310 | 22 | 152 | 951 | 1824 | 21 | 29.5 ms |
| `formal_write_safety` | 187 | 611 | 9 | 112 | 1101 | 3003 | 11 | 31.2 ms |
| `formal_process_identity` | 30 | 90 | 11 | 10 | 145 | 338 | 13 | 4.4 ms |
| `formal_eviction` | 2244 | 5088 | 14 | 460 | 4210 | 9285 | 13 | 220.7 ms |
| `formal_composed_lifecycle` | 252 | 634 | 15 | 138 | 675 | 1394 | 14 | 39.1 ms |

Additional formal checks in the same `@tag("formal")` run:
- `formal_linearizability`: Wing-Gong linearizability with Lowe memoization over production-driven `bdev.kernel.step` histories for concurrent wake, leader cancel, indeterminate `:info`, cross-service budget LRU with indeterminate touches, and 2-key coupled per-client program order, plus two production-driven negative controls (`prod_mutant_non_linearizable_wrong_lru_victim`, `prod_mutant_non_linearizable_leader_cancel_drops_follower`) and a synthetic verifier self-test (`verifier_selftest_non_linearizable_stale_read`).
- `formal_reachability`: `verify.ReachTracker` asserting 28 predeclared positive, negative, and `Always` guard sites across all six models plus an unreached-site vacuity negative control.
- `formal_mutants_all_12`: `verify.assert_all_break` asserting `Result.Ok(12)` across all 12 pinned mutants.

## Pinned fail-first mutant catalog

Every mutant is pinned by exact `op` and typed `FailureKind` via `verify.breaks`. Unrelated errors, timeouts, or `Bounded`/`Sampled`/`Unknown` verdicts count as `Survived` and fail CI.

| # | Mutant | Model | Pinned `op` | Pinned `FailureKind` | Shortest reproducible witness |
| ---: | --- | --- | --- | --- | --- |
| 1 | `mutant_drop_incarnation_check` | `formal_wake` | `stale_readiness_inc1` | `conform.drift` | `arrive_c0 -> port_reserved -> process_spawned -> startup_timeout -> arrive_c1 -> signal_signaled -> confirmed_exited -> port_reserved -> process_spawned -> stale_readiness_inc1` |
| 2 | `mutant_wrong_lru_victim` | `formal_eviction` | `budget_tick` | `conform.drift` | `set_s2_jobs_zero -> budget_tick` |
| 3 | `mutant_retry_post_after_commit` | `formal_write_safety` | `upstream_fail_r0` | `conform.drift` | `admit_r0 -> commit_r0 -> upstream_fail_r0` |
| 4 | `mutant_publish_before_listener_ownership` | `formal_process_identity` | `readiness_not_listening` | `conform.drift` | `port_reserved -> spawn_capable -> readiness_not_listening` |
| 5 | `mutant_cancelled_leader_kills_flight` | `formal_wake` | `cancel_c0` | `conform.drift` | `arrive_c0 -> arrive_c1 -> cancel_c0` |
| 6 | `mutant_signal_pid_only` | `formal_process_identity` | `readiness_pid_reused_diff_start_unix` | `conform.output` | `port_reserved -> spawn_capable -> readiness_pid_reused_diff_start_unix` |
| 7 | `mutant_deleted_worktree_fallback_to_main` | `formal_routing` | `route_s2_removed` | `conform.output` | `route_s2_removed` |
| 8 | `mutant_unknown_ws_classified_as_hmr` | `formal_eviction` | `attach_stateful_ws_s1` | `conform.drift` | `attach_stateful_ws_s1` |
| 9 | `mutant_double_lease_release` | `formal_write_safety` | `release_dup_r0` | `conform.drift` | `admit_r0 -> admit_r1 -> release_clean_r0 -> release_dup_r0` |
| 10 | `mutant_stale_readiness_after_removal_or_replacement` | `formal_composed_lifecycle` | `s0_stale_readiness_after_remove_or_replace` | `conform.drift` | `c0_arrive_s0 -> s0_remove_worktree -> s0_stale_readiness_after_remove_or_replace` |
| 11 | `mutant_mark_sleeping_before_confirmed_exit` | `formal_wake` | `drain_expire` | `conform.drift` | `arrive_c0 -> cancel_c0 -> port_reserved -> process_spawned -> readiness_ok -> initiate_drain -> drain_expire` |
| 12 | `mutant_count_pending_reclaim_as_freed` | `formal_eviction` | `budget_tick` | `conform.output` | `budget_tick` |

## Bounds, fairness assumptions, and what is not covered

- **Finite bounds:**
  - `formal_routing`: 2 active previews, 1 pre-removed preview, 1 unknown host, up to 1 relocation per active preview.
  - `formal_wake`: 1 service, 3 callers, 2 strictly monotonic incarnations (`inc 1 < inc 2`, no counter saturation or wrap aliasing), up to 1 drain cancellation per run.
  - `formal_write_safety`: 1 service, 2 requests, 2 incarnations, at most 1 pre-commit retry per request.
  - `formal_process_identity`: 1 service, 2 incarnations, up to 1 transient re-probe per incarnation.
  - `formal_eviction`: 3 services (two tied at `last_active_at = 10`, one newer worker at `last_active_at = 20`), fixed budget `80` with `60` RSS per known service, optional unknown RSS on the worker, up to 1 drain cancellation and 1 repeated budget tick per run.
  - `formal_composed_lifecycle`: 2 services, 2 callers, 2 incarnations on service 0, plus superseded in-flight spawn timeouts, removals during spawn, verified late-spawn termination and port release, and unverified late-spawn orphaning.
- **Fairness assumptions (temporal liveness):**
  - Enabled startup steps eventually produce a terminal outcome (`ReadinessOk` or `StartupTimeout`; both success and failure remain permitted).
  - Enabled drain expirations, signal completions, and confirmed process exits eventually fire.
  - Memory budget ticks and reclamation steps eventually fire when enabled.
- **Not covered by this formal suite:**
  - Real OS process spawning, `proc_pidinfo`/`/proc` start-time extraction, `lsof`/socket inode listener inspection, POSIX signal delivery, TCP loopback binding, and disk persistence. Those layers are verified in Phase 3 host runtime integration tests and `.cursor/skills/verify-blood-localhost/SKILL.md`.
  - Unbounded `N`-service scaling beyond the finite domains listed above (checked arithmetic overflow and slice bounds remain enforced by Blood runtime checks and unit tests).

## Diagnosing failures: real bug vs modeling error

When `BLOOD_NO_VERDICT_CACHE=1 ./scripts/ci/verify-formal-inventory.sh` fails, read the `FailureId` (`suite op kind`) and witness trace:

- **`conform.drift` or `conform.output` on a production `refine_out` test:**
  1. Replay the shortest witness action sequence step by step against `src/kernel/reducer.blood` and `src/kernel/eviction.blood`.
  2. Check `docs/contract.md` and the six properties above. If the production reducer broke a contract promise (for example publishing `Ready` without `VerifiedOwned`, retrying after `Committed`, miscounting `pending_reclaim_bytes`, or falling back on `Removed`), fix `src/kernel/`. Never weaken the model or `check_out` to make a real bug pass.
  3. If an intentional contract or effect-ordering change was made (for example adding a new `Effect` variant or changing an intentional error code), update the independent reference model, `check_out`, and `docs/contract.md` together, re-verify all 12 mutants still trip their pinned `(op, FailureKind)`, and only then advance `Sync commit`.
- **`conform.accepted` or `conform.refused`:**
  - `conform.accepted` means the production reducer accepted an action the model marks illegal (`Model.step == .None`). Check missing `RevisionMismatch`, `ServiceRemoved`, or state-precondition guards in `src/kernel/reducer.blood`.
  - `conform.refused` means the production reducer rejected a legal transition. Check whether an over-strict precondition or test SUT mapping drifted.
- **`liveness` failure (`Witness.Lasso`):**
  - Inspect the lasso stem and cycle. If a real waiter can starve or an over-budget state with eligible victims can livelock, fix the transition logic in `src/kernel/`. Only adjust fairness laws if an external completion event was genuinely missing from `Temporal.law`.
- **`SURVIVED` or `WRONG_FAILURE` on a mutant test:**
  - A mutant surviving means the specification or `check_out` was weakened and no longer catches that bug class. Restore the missing invariant or output assertion before merging.
- **`verify-formal-inventory.sh` failure:**
  - Check whether a required `@tag("formal")` test was renamed, skipped, deleted, or accidentally run from verdict cache, or whether `verify` leaked into runtime `deps` in `package.blood`.
