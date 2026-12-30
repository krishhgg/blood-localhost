#!/usr/bin/env python3
"""Checks that every formal mutant test still runs its own mutant.

A test can keep its name and pass while its body does nothing. This reads the source and requires
each `formal_mutant_NN` body, and the aggregate test, to be exactly: build the reference space,
run the pinned mutant against it, and assert that the pinned operation fails with the pinned kind.
Any other statement fails the check, also in the helpers those tests call. Every run also makes edits that must be refused and checks that
they are. Last, it compares the numbers in the documentation with the tests. The comments in the source must
state the right number of mutants too.
"""
import re
import sys
from pathlib import Path

# Position is the mutant number: name, SUT mutant, operation that must fail, failure kind.
MUTANTS = [
    ("mutant_drop_incarnation_check", "WakeMutant.DropIncarnationCheck", "stale_readiness_inc1", "ConformDrift"),
    ("mutant_wrong_lru_victim", "EvictMutant.WrongLruVictim", "budget_tick", "ConformDrift"),
    ("mutant_retry_post_after_commit", "WriteMutant.RetryPostAfterCommit", "upstream_fail_r0", "ConformDrift"),
    ("mutant_publish_before_listener_ownership", "ProcIdMutant.PublishBeforeListenerOwnership", "readiness_not_listening", "ConformDrift"),
    ("mutant_cancelled_leader_kills_flight", "WakeMutant.CancelledLeaderKillsFlight", "cancel_c0", "ConformDrift"),
    ("mutant_signal_pid_only", "ProcIdMutant.SignalPidOnly", "readiness_pid_reused_diff_start_unix", "ConformDrift"),
    ("mutant_deleted_worktree_fallback_to_main", "RoutingMutant.DeletedWorktreeFallbackToMain", "route_s2_removed", "ConformOutput"),
    ("mutant_unknown_ws_classified_as_hmr", "EvictMutant.UnknownWsClassifiedAsHmr", "attach_stateful_ws_s1", "ConformDrift"),
    ("mutant_double_lease_release", "WriteMutant.DoubleLeaseRelease", "release_dup_r0", "ConformDrift"),
    ("mutant_stale_readiness_after_removal_or_replacement", "ComposedMutant.StaleReadinessAfterRemovalOrReplacement", "s0_stale_readiness_after_remove_or_replace", "ConformDrift"),
    ("mutant_mark_sleeping_before_confirmed_exit", "WakeMutant.MarkSleepingBeforeConfirmedExit", "drain_expire", "ConformDrift"),
    ("mutant_count_pending_reclaim_as_freed", "EvictMutant.CountPendingReclaimAsFreed", "budget_tick", "ConformOutput"),
    ("mutant_duplicate_forward_on_readiness", "WakeMutant.DuplicateForwardOnReadiness", "readiness_ok", "ConformOutput"),
    ("mutant_swapped_crash_outcomes", "WriteMutant.SwappedCrashOutcomes", "crash_inc1", "ConformOutput"),
    ("mutant_omitted_release_effect", "EvictMutant.OmittedReleaseEffect", "drain_cancel_s0", "ConformOutput"),
    ("mutant_wrong_blocked_service_identity", "EvictMutant.WrongBlockedServiceIdentity", "budget_tick", "ConformOutput"),
    ("mutant_signal_orphaned_on_remove", "ComposedMutant.SignalOrphanedOnRemove", "s0_remove_worktree", "ConformOutput"),
    ("mutant_stale_worker_zero_survives_replacement", "WorkerMetricsMutant.StaleWorkerZeroSurvivesReplacement", "confirm_exit", "ConformDrift"),
    ("mutant_wrong_kind_completion_accepted", "ProcIdMutant.WrongKindCompletionAccepted", "wrong_kind_port_reserved_during_probe", "ConformDrift"),
    ("mutant_reprobe_invalidates_startup_deadline", "ProcIdMutant.ReprobeInvalidatesStartupDeadline", "startup_timed_out", "ConformDrift"),
    ("mutant_prespawn_worker_metric_accepted", "WorkerMetricsMutant.PreSpawnWorkerMetricAccepted", "premature_pending_spawn_metrics", "ConformDrift"),
    ("mutant_reprobe_emits_stale_effect_token", "ProcIdMutant.ReprobeEmitsStaleEffectToken", "readiness_not_listening", "ConformOutput"),
    ("mutant_wrong_signal_expected_process", "ComposedMutant.WrongSignalExpectedProcess", "s0_remove_worktree", "ConformOutput"),
    ("mutant_extra_intervening_effect_on_orphan", "ProcIdMutant.ExtraInterveningEffectOnOrphan", "live_inspect_mismatch", "ConformOutput"),
    ("mutant_wrong_eviction_signal_target", "EvictMutant.WrongEvictionSignalTarget", "drain_expire_s0", "ConformOutput"),
    ("mutant_extra_replacement_effect", "WriteMutant.ExtraReplacementEffect", "replace_inc2", "ConformOutput"),
    ("mutant_wrong_retry_port", "WriteMutant.WrongRetryPort", "upstream_fail_r0", "ConformOutput"),
    ("mutant_omit_late_port_reserved_release", "ProcIdMutant.OmitLatePortReservedRelease", "late_port_reserved_after_timeout", "ConformOutput"),
    ("mutant_release_already_held_port_on_stale_reserved", "ProcIdMutant.ReleaseAlreadyHeldPortOnStaleReserved", "replay_port_reserved_while_held", "ConformOutput"),
    ("mutant_drop_quarantined_port_retention", "ComposedMutant.DropQuarantinedPortRetention", "s0_replay_port_reserved_quarantined", "ConformOutput"),
    ("mutant_descendant_bad_root_identity", "ProcIdMutant.DescendantBadRootAccepted", "readiness_descendant_bad_root", "ConformDrift"),
    ("mutant_descendant_wrong_inc_or_port", "ProcIdMutant.DescendantWrongIncOrPortAccepted", "readiness_descendant_wrong_inc_or_port", "ConformDrift"),
    ("mutant_descendant_pre_root_start_time", "ProcIdMutant.DescendantPreRootStartAccepted", "readiness_descendant_pre_root_start", "ConformDrift"),
    ("mutant_signal_foreign_listener_on_collision", "ProcIdMutant.SignalForeignListenerOnCollision", "readiness_foreign_owner", "ConformDrift"),
    ("mutant_collision_retry_drops_waiters", "ProcIdMutant.CollisionRetryDropsWaiters", "readiness_foreign_owner", "ConformDrift"),
    ("mutant_collision_retry_ignores_retry_bound", "ProcIdMutant.CollisionRetryIgnoresRetryBound", "readiness_foreign_owner", "ConformDrift"),
    ("mutant_stale_collided_exit_finalizes_retry", "ProcIdMutant.StaleCollidedExitFinalizesRetry", "stale_collided_exit_after_retry", "ConformDrift"),
    ("mutant_stale_collided_metrics_accepted", "ProcIdMutant.StaleCollidedMetricsAccepted", "stale_collided_metrics_after_retry", "ConformOutput"),
    ("mutant_stale_collided_listener_kills_retry", "ProcIdMutant.StaleCollidedListenerKillsRetry", "stale_collided_listener_after_retry", "ConformDrift"),
    ("mutant_suppress_unknown_rss_budget_uncertainty", "EvictMutant.SuppressUnknownRssBudgetUncertainty", "budget_tick", "ConformOutput"),
    ("mutant_hmr_socket_cancels_drain", "DecMutant.HmrSocketCancelsDrain", "hmr_socket", "ConformDrift"),
    ("mutant_request_during_startup_rejected", "DecMutant.RequestDuringStartupRejected", "page_request", "ConformDrift"),
    ("mutant_request_restarts_stopped_service", "DecMutant.RequestRestartsStoppedService", "page_request", "ConformDrift"),
    ("mutant_hmr_probe_wakes_sleeping_service", "DecMutant.HmrProbeWakesSleepingService", "hmr_probe", "ConformDrift"),
    ("mutant_stale_job_sample_allows_eviction", "DecMutant.StaleJobSampleAllowsEviction", "drain_expire", "ConformDrift"),
    ("mutant_lost_job_trust_restored_on_restart", "DecMutant.LostJobTrustRestoredOnRestart", "launch_ok", "ConformDrift"),
    ("mutant_finished_work_not_activity", "DecMutant.FinishedWorkNotActivity", "finish_page", "ConformDrift"),
    ("mutant_orphan_keeps_rss", "DecMutant.OrphanKeepsRss", "lose_control", "ConformDrift"),
    ("mutant_unreadable_check_orphans", "NrMutant.UnreadableCheckOrphans", "check_unreadable", "ConformDrift"),
    ("mutant_unreadable_start_times_out", "NrMutant.UnreadableStartTimesOut", "startup_deadline", "ConformDrift"),
    ("mutant_streams_aborted_by_count_alone", "NrMutant.StreamsAbortedByCountAlone", "check_unreadable", "ConformDrift"),
    ("mutant_unreadable_count_not_reset", "NrMutant.UnreadableCountNotReset", "check_verified", "ConformDrift"),
    ("mutant_lost_listener_stops_app", "NrMutant.LostListenerStopsApp", "lose_listener", "ConformDrift"),
    ("mutant_recovery_skips_listener_proof", "NrMutant.RecoverySkipsListenerProof", "check_verified", "ConformDrift"),
    ("mutant_removal_signals_unreadable_process", "NrMutant.RemovalSignalsUnreadableProcess", "remove_worktree", "ConformDrift"),
    ("mutant_unsent_removal_signal_not_retried", "NrMutant.UnsentRemovalSignalNotRetried", "signal_unverifiable", "ConformDrift"),
    ("mutant_unsent_signal_orphans", "NrMutant.UnsentSignalOrphans", "signal_unverifiable", "ConformDrift"),
    ("mutant_job_report_does_not_mark_worker", "DecMutant.JobReportDoesNotMarkWorker", "report_jobs", "ConformDrift"),
    ("mutant_worker_mark_lost_on_exit", "DecMutant.WorkerMarkLostOnExit", "process_exit", "ConformDrift"),
    ("mutant_leftover_launch_not_reported", "MemMutant.LeftoverLaunchNotReported", "check_roomy_budget", "ConformOutput"),
    ("mutant_budget_report_with_nothing_to_say", "MemMutant.ReportWithNothingToSay", "check_roomy_budget", "ConformOutput"),
    ("mutant_budget_evicts_unmeasured_service", "EvictMutant.EvictsUnmeasuredService", "budget_tick", "ConformDrift"),
    ("mutant_orphan_reported_after_exit", "MemMutant.OrphanReportedAfterExit", "check_roomy_budget", "ConformOutput"),
    ("mutant_given_up_launch_takes_no_place", "ComposedMutant.GivenUpLaunchTakesNoPlace", "s0_arrive_under_saturation", "ConformRefused"),
    ("mutant_root_exit_releases_port", "RexMutant.RootExitReleasesPort", "root_exit", "ConformDrift"),
    ("mutant_root_exit_starts_next_run", "RexMutant.RootExitStartsNextRun", "root_exit", "ConformDrift"),
    ("mutant_root_exit_keeps_route", "RexMutant.RootExitKeepsRoute", "root_exit", "ConformDrift"),
    ("mutant_root_exit_orphans_child", "RexMutant.RootExitOrphansChild", "root_exit", "ConformDrift"),
    ("mutant_old_root_exit_signals_new_launch", "RexMutant.OldRootExitSignalsNewLaunch", "stale_root_exit", "ConformDrift"),
    ("mutant_root_exit_signals_twice", "RexMutant.RootExitSignalsTwice", "root_exit", "ConformOutput"),
    ("mutant_removal_waits_for_ended_root", "RexMutant.RemovalWaitsForEndedRoot", "root_exit", "ConformDrift"),
    ("mutant_unsent_child_signal_not_retried", "RexMutant.UnsentChildSignalNotRetried", "root_exit_again", "ConformDrift"),
    ("mutant_reused_root_pid_orphans_child", "RexMutant.ReusedRootPidOrphansChild", "root_pid_reused", "ConformDrift"),
    ("mutant_timed_out_launch_dropped_at_root_exit", "RexMutant.TimedOutLaunchDroppedAtRootExit", "late_root_exit", "ConformDrift"),
    ("mutant_root_exited_kept_for_next_run", "RexMutant.RootExitedKeptForNextRun", "all_exited", "ConformDrift"),
    ("mutant_surviving_child_memory_not_counted", "RexMutant.SurvivingChildMemoryNotCounted", "budget_tick", "ConformOutput"),
    ("mutant_root_exit_signals_app", "RexMutant.RootExitSignalsApp", "root_exit", "ConformDrift"),
    ("mutant_app_without_root_becomes_ready", "RexMutant.AppWithoutRootBecomesReady", "late_probe", "ConformDrift"),
    ("mutant_stop_without_root_refused", "RexMutant.StopWithoutRootRefused", "stop", "ConformRefused"),
]

AGGREGATE = f"formal_mutants_all_{len(MUTANTS)}: verify.assert_all_break catches all {len(MUTANTS)} pinned mutants"

SPACE = (
    r"let sp = verify\.spec<(?P<model>\w+), (?P<abs>\w+), (?P<act>\w+)>\((?P=model) \{\}\) "
    r'let explored = sp\.try_explore\(\.\{ name: "\w+", deadlock: true \}\) '
    r"let _ = assert_exact_graph_proved\(explored\.verdict\) "
)
REFINE_ARGS = (
    r'\.\{ name: "\w+", max_stutter: 0u64 \}, '
    r"\|(?P<o>\w+): \w+\| -> \w+ \{ project_\w+\((?P=o)\) \}, "
    r"\|(?P<s>\w+): \w+, (?P<a>\w+): \w+, (?P<c>\w+): \w+\| -> bool \{ check_\w+_out\((?P=s), (?P=a), (?P=c)\) \}"
)


# These models have one helper that builds the space and refines it, so their tests only call it.
# A row for one mutant wins over the row for its enum: that mutant needs another starting case.
SHORT_FORMS = {
    "DecMutant": r'dec_refine\("\w+", {}, true\)',
    "DecMutant.JobReportDoesNotMarkWorker": r'dec_refine_not_registered\("\w+", {}\)',
    "DecMutant.WorkerMarkLostOnExit": r'dec_refine_not_registered\("\w+", {}\)',
    "NrMutant": r'nr_refine\("\w+", {}\)',
    "MemMutant": r'mem_refine\("\w+", {}\)',
    "RexMutant": r'rex_refine\("\w+", {}\)',
}


def refine_helper(name: str, params: str, returns: str, model: str, built: str, state: str, tag: str, sut: str) -> str:
    """The exact text of a helper that builds a model's space and refines the kernel against it."""
    prefix, act = tag.capitalize(), returns
    return (
        f"priv fn {name}({params}) -> verify.Proof<{act}> needs {{ std.test.Asserts }} {{ "
        f"let sp = verify.spec<{model}, {prefix}Abs, {act}>({built}) "
        f'let graph = sp.explore(.{{ name: "{SPACE_NAMES[tag]}", deadlock: true }}) '
        f"let sut = {prefix}Sut.new({sut}) "
        "sp.try_refine_out( graph, mut sut, .{ name: name.clone(), max_stutter: 0u64 }, "
        f"|o: {state}| -> {prefix}Abs {{ project_{tag}(o) }}, "
        f"|s: {prefix}Abs, a: {act}, c: {prefix}Sut| -> bool {{ check_{tag}_out(s, a, c) }}, )"
    )


def dec_wrapper(head: str, restartable: str, as_worker: str) -> str:
    """The exact text of a helper that only chooses the starting case for `dec_refine_case`."""
    return (
        f"priv fn {head}) -> verify.Proof<DecAct> needs {{ std.test.Asserts }} {{ "
        f"dec_refine_case(name, mutant, DecisionModel {{ {restartable}, registered_as_worker: {as_worker} }})"
    )


SPACE_NAMES = {"dec": "formal_decisions", "nr": "formal_not_ready", "mem": "formal_memory_budget", "rex": "formal_root_exited"}
# A looser stutter bound or output check in a helper would weaken every test that calls it.
REFINE_HELPERS = {
    "dec_refine_case": refine_helper(
        "dec_refine_case", "name: str, mutant: DecMutant, case: DecisionModel", "DecAct", "DecisionModel", "case", "DecSnap", "dec", "mutant, case"
    ),
    "nr_refine": refine_helper("nr_refine", "name: str, mutant: NrMutant", "NrAct", "NotReadyModel", "NotReadyModel {}", "State", "nr", "mutant"),
    "mem_refine": refine_helper("mem_refine", "name: str, mutant: MemMutant", "MemAct", "MemoryModel", "MemoryModel {}", "State", "mem", "mutant"),
    "rex_refine": refine_helper(
        "rex_refine", "name: str, mutant: RexMutant", "RexAct", "RootExitedModel", "RootExitedModel {}", "State", "rex", "mutant"
    ),
}


def output_check(tag: str, extra: str = "") -> str:
    """The exact text of a model's output check: all effects, in order. Only the clean proof needs
    it where the mutants pin drift, so a check that accepts everything would go unnoticed."""
    prefix = tag.capitalize()
    return (
        f"priv fn check_{tag}_out(s: {prefix}Abs, a: {prefix}Act, sut: {prefix}Sut) -> bool {{ "
        f"sut.last_effects == {tag}_want_effects(s, a, sut.before{extra})"
    )


OUTPUT_CHECKS = {
    "check_dec_out": output_check("dec", ", sut.case.restartable"),
    "check_nr_out": output_check("nr"),
    "check_mem_out": output_check("mem"),
    "check_rex_out": output_check("rex"),
}
HELPERS = {
    **REFINE_HELPERS,
    **OUTPUT_CHECKS,
    "dec_refine": dec_wrapper("dec_refine(name: str, mutant: DecMutant, restartable: bool", "restartable", "true"),
    "dec_refine_not_registered": dec_wrapper("dec_refine_not_registered(name: str, mutant: DecMutant", "restartable: true", "false"),
}


# A string can hold a copy of a test that never runs, while an escaped title names the real one.
# The tests need neither escapes nor such strings. Without them, a line that starts a test is a test.
FORBIDDEN = {
    "a backslash": re.compile(r"\\"),
    "a raw string": re.compile(r'(?<!\w)r#*"'),
    "a triple-quoted string": re.compile(r'"""'),
}

GUARD_TEST = "formal_reachability: predeclared positive and negative guard sites all reached"


class Drift(Exception):
    pass


def pin(op: str, kind: str) -> str:
    return rf'\.\{{ op: \.Some\("{op}"\), kind: \.Some\(verify\.FailureKind\.{kind}\) \}}'


def short_call(mutant: str) -> "str | None":
    form = SHORT_FORMS.get(mutant) or SHORT_FORMS.get(mutant.split(".")[0])
    return form and form.replace("{}", re.escape(mutant))


def single_body(name: str, mutant: str, op: str, kind: str) -> str:
    call = short_call(mutant)
    sut = re.escape(mutant.split(".")[0].removesuffix("Mutant") + "Sut")
    mutant = re.escape(mutant)
    judged = rf'verify\.breaks\( "{name}", (?P=proof), {pin(op, kind)}, \)\.assert_caught\(\)'
    long_form = SPACE + (
        rf"let sut = {sut}\.new\({mutant}\) "
        rf"let (?P<proof>\w+) = sp\.try_refine_out\( explored\.space, mut sut, {REFINE_ARGS}, \) "
    )
    short_form = rf"let (?P<proof>\w+) = {call} "
    return (short_form if call else long_form) + judged


def aggregate_statement(number: int, name: str, mutant: str, op: str, kind: str) -> str:
    call = short_call(mutant)
    if call:
        return rf'let v{number} = verify\.breaks\("{name}", {call}, {pin(op, kind)}\) '
    sut = re.escape(mutant.split(".")[0].removesuffix("Mutant") + "Sut")
    mutant = re.escape(mutant)
    return (
        rf"let s{number} = {sut}\.new\({mutant}\) "
        rf'let v{number} = verify\.breaks\("{name}", sp_(?P<g>\w+)\.try_refine_out\(g_(?P=g), mut s{number}, {REFINE_ARGS}\), '
        rf"{pin(op, kind)}\) "
    )


def body_of(source: str, title: str) -> str:
    # The quoted title may appear only here, so an unusual header cannot hide behind a copy.
    head = f'\ntest "{title}" {{\n'
    if source.count(f'"{title}"') != 1 or source.count(head) != 1:
        raise Drift(f'expected "{title}" exactly once, as the header: test "{title}" {{')
    start = source.index(head) + len(head)
    end = source.find("\n}\n", start)
    if end < 0:
        raise Drift(f'found no closing brace on its own line, followed by a newline, for test "{title}"')
    return flat(source[start:end])


def flat(text: str) -> str:
    """The code on one line, without comment lines."""
    lines = (line.strip() for line in text.split("\n"))
    return " ".join(" ".join(line for line in lines if line and not line.startswith("//")).split())


def helper_text(source: str, name: str) -> str:
    if len(re.findall(rf"\bfn\s+{name}\b", source)) != 1 or source.count(f"\npriv fn {name}(") != 1:
        raise Drift(f'expected helper "{name}" exactly once, as: priv fn {name}(')
    start = source.index(f"\npriv fn {name}(")
    end = source.find("\n}\n", start)
    if end < 0:
        raise Drift(f'found no closing brace on its own line for helper "{name}"')
    return flat(source[start:end])


def wrong_counts(text: str, unit: str, total: int) -> "list[str]":
    """Every "9 mutants", "all 9 pinned mutants" or "9-MUTANT" whose number is not the total."""
    stated = re.finditer(rf"\b(\d+)[ -](?:[\w-]+ )?{unit}s?\b", text, re.IGNORECASE)
    return [found[0] for found in stated if int(found[1]) != total]


def check(source: str) -> None:
    for what, pattern in FORBIDDEN.items():
        if found := pattern.search(source):
            raise Drift(f"line {source.count(chr(10), 0, found.start()) + 1} contains {what}, which could hide a test")
    if wrong := wrong_counts(source, "mutant", len(MUTANTS)):
        raise Drift(f"the source must count {len(MUTANTS)} mutants, found: {wrong}")

    for name, expected in HELPERS.items():
        if helper_text(source, name) != expected:
            if name in OUTPUT_CHECKS:
                raise Drift(f'"{name}" no longer compares all effects of an action in order')
            raise Drift(f'helper "{name}" no longer refines the pinned case with exact steps and the exact output check')

    for number, row in enumerate(MUTANTS, 1):
        title = f"formal_mutant_{number:02d}: {row[0]}"
        if not re.fullmatch(single_body(*row), body_of(source, title)):
            raise Drift(f'test "{title}" no longer runs exactly {row[1]} pinned to {row[2]} / {row[3]}')

    rest = body_of(source, AGGREGATE)
    spaces = re.match(
        r'(let sp_(\w+) = verify\.spec<(\w+), \w+, \w+>\(\3 \{\}\) let g_\2 = sp_\2\.explore\(\.\{ name: "\w+", deadlock: true \}\) )+',
        rest,
    )
    if not spaces:
        raise Drift("the aggregate test no longer explores its reference spaces first")
    rest = rest[spaces.end():]
    for number, row in enumerate(MUTANTS, 1):
        found = re.match(aggregate_statement(number, *row), rest)
        if not found:
            raise Drift(f"the aggregate test no longer runs mutant {number:02d} ({row[1]}) pinned to {row[2]} / {row[3]}")
        rest = rest[found.end():]
    listed = ", ".join(f"v{number}" for number in range(1, len(MUTANTS) + 1))
    tail = (
        f"let verdicts: Vec<verify.BreakVerdict> = [ {listed}, ] "
        f"assert verify.all_break(verdicts.clone()) == Result.Ok({len(MUTANTS)}u64) verify.assert_all_break(verdicts)"
    )
    if rest != tail:
        raise Drift(f"the aggregate test no longer asserts exactly verdicts v1 to v{len(MUTANTS)}")


def decoys(source: str) -> "list[tuple[str, str, str]]":
    """Edits that weaken a test or stop mutant 1 from being tested: what each is, the text, and why it is refused."""
    title = f"formal_mutant_01: {MUTANTS[0][0]}"
    start = source.index(f'\ntest "{title}" {{\n')
    end = source.index("\n}\n", start) + 3
    test = source[start:end]

    def replaced(new: str) -> str:
        return source[:start] + new + source[end:]

    def empty(written_title: str) -> str:
        return f"\ntest {written_title} {{\n    assert true\n}}\n"

    def in_helper(name: str, old: str, new: str) -> str:
        at = source.index(f"\npriv fn {name}(")
        stop = source.index("\n}\n", at)
        return source[:at] + re.sub(old, new, source[at:stop], count=1) + source[stop:]

    loosened = [
        (f"{what} in {name}", in_helper(name, old, new), f'helper "{name}" no longer refines')
        for name in REFINE_HELPERS
        for what, old, new in (
            ("a larger stutter bound", r"max_stutter: 0u64", "max_stutter: 9u64"),
            ("no output check", r"check_\w+\([^)]*\)", "true"),
        )
    ]
    loosened += [
        (f"an output check {name} that accepts everything", in_helper(name, r"\{\n.*", "{\n    true"), f'"{name}" no longer compares')
        for name in OUTPUT_CHECKS
    ]
    name = "dec_refine_not_registered"
    loosened.append(("another starting case in " + name, in_helper(name, r"false", "true"), f'helper "{name}" no longer refines'))
    total = len(MUTANTS)
    loosened += [
        (f'the old count in "{stated}"', source.replace(stated, stated.replace(str(total), str(total - 1)), 1), "the source must count")
        for stated in (f"all {total} pinned mutants", f"MASTER {total}-MUTANT", f"over all {total} mutants")
    ]
    raw_copy = f'\npriv const COPY: str = r#"{test}"#\n'
    return loosened + [
        ("an empty test", replaced(empty(f'"{title}"')), "no longer runs exactly"),
        ("a raw copy and a title with \\x66", replaced(empty(f'"\\x66{title[1:]}"') + raw_copy), "a backslash"),
        ("a raw copy and a title with \\u{66}", replaced(empty(f'"\\u{{66}}{title[1:]}"') + raw_copy), "a backslash"),
        ("a raw copy and no test", replaced(raw_copy), "a raw string"),
        ("a triple-quoted copy and no test", replaced(f'\npriv const COPY: str = """{test}"""\n'), "a triple-quoted"),
        ("a commented-out test", replaced(test.replace("\n", "\n// ")), "exactly once"),
    ]


def check_decoys(source: str) -> None:
    for what, edited, reason in decoys(source):
        try:
            check(edited)
        except Drift as drift:
            if reason in str(drift):
                continue
        raise Drift(f"this check no longer refuses {what}")


def check_documents(source: str, root: Path) -> None:
    kinds = re.findall(r"(?<!\w)rt\.expect\(verify\.ReachKind\.(\w+), ", body_of(source, GUARD_TEST))
    sites, invariants = kinds.count("Reachable"), kinds.count("Always")
    guards = f"{sites + invariants} exercised guards ({sites} reachable sites and {invariants} invariants)"
    mutants = f"{len(MUTANTS)} pinned mutants"
    inventory = (root / "scripts/ci/verify-formal-inventory.sh").read_text(encoding="utf-8")
    required = len(re.findall(r'^    "bdev\.kernel\.formal_', inventory, re.MULTILINE))
    for name, expected in (
        ("README.md", (guards, mutants)),
        ("AGENTS.md", (mutants,)),
        (".cursor/skills/verify-blood-localhost-formal/SKILL.md", (guards, mutants)),
    ):
        text = (root / name).read_text(encoding="utf-8")
        for phrase in expected:
            unit = phrase.split("(")[0].strip().split(" ", 1)[1]
            stated = re.findall(rf"\d+ {unit}(?: \([^)]*\))?" if "(" in phrase else rf"\d+ {unit}", text)
            if not stated or any(found != phrase for found in stated):
                raise Drift(f"{name} must say \"{phrase}\", found: {stated or 'nothing'}")
        # Other wordings of the same totals, such as "all 9 mutants".
        for unit, total in (("mutant", len(MUTANTS)), ("required test", required)):
            if wrong := wrong_counts(text, unit, total):
                raise Drift(f"{name} must count {total} {unit}s, found: {wrong}")


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: check-formal-mutants.py FORMAL_TESTS", file=sys.stderr)
        return 2
    with open(sys.argv[1], encoding="utf-8") as f:
        source = f.read()
    try:
        check(source)
        check_decoys(source)
        check_documents(source, Path(__file__).resolve().parents[2])
    except Drift as drift:
        print(f"error: {drift}", file=sys.stderr)
        return 1
    print(f"ok: all {len(MUTANTS)} mutant test bodies run their pinned mutants, alone and in the aggregate")
    return 0


if __name__ == "__main__":
    sys.exit(main())
