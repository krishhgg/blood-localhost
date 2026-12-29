#!/usr/bin/env python3
"""Validate contracts/localhost-v1.schema.json, vendored DevTools schema, examples, and CLI parity.

Runs two explicitly separated validation stages:
1. Draft 2020-12 JSON Schema validation via `jsonschema.Draft202012Validator` (mandatory when
   `--require-jsonschema` is passed, automatic whenever `jsonschema` is installed):
   - Validates `blood-localhost/v1` payloads against `contracts/localhost-v1.schema.json`.
   - Validates `bdev.run-trace-linkage/1.0.0-rc1` companion fixtures against
     `contracts/vendor/devtools-run-trace-linkage-1.0.0-rc1.schema.json`.
2. Python stdlib semantic invariant checks (host/URL authority matching, port 1..65535,
   u64::MAX bounds, strict no-trailing-newline anchors, disjoint isolation sets, forbidden
   `launch_nonce`, cross-fixture parity between `service-snapshot-ready.json` and
   `devtools-localhost-event.json`, and live `bdev contract --json` parity).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

SCHEMA_VERSION = "blood-localhost/v1"
DEVTOOLS_LINKAGE_SCHEMA = "bdev.run-trace-linkage/1.0.0-rc1"
DEVTOOLS_SCHEMA_VERSION = "1.0.0-rc1"
VENDORED_DEVTOOLS_SCHEMA_REL = Path("contracts/vendor/devtools-run-trace-linkage-1.0.0-rc1.schema.json")
EXPECTED_SCHEMA_DRAFT = "https://json-schema.org/draft/2020-12/schema"
FORBIDDEN_KEY_NAMES = {"launch_nonce"}
U32_MAX = 4294967295
I64_MAX = 9223372036854775807
U64_MAX = 18446744073709551615

PORT_PATTERN = r"(?:6553[0-5]|655[0-2][0-9]|65[0-4][0-9]{2}|6[0-4][0-9]{3}|[1-5][0-9]{4}|[1-9][0-9]{0,3})"

DECIMAL_U64_RE = re.compile(r"\A(0|[1-9][0-9]{0,19})\Z")
RFC3339_RE = re.compile(
    r"\A[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?(Z|[+-][0-9]{2}:[0-9]{2})\Z"
)
OPAQUE_TOKEN_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._~-]{0,127}\Z")
SHA_RE = re.compile(r"\A[0-9a-f]{40}([0-9a-f]{24})?\Z")
HOST_RE = re.compile(r"\A[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.bdev\.localhost\Z")
HTTP_URL_RE = re.compile(
    r"\Ahttp://[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.bdev\.localhost(:" + PORT_PATTERN + r")?\Z"
)
HTTPS_URL_RE = re.compile(
    r"\Ahttps://[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.bdev\.localhost(:" + PORT_PATTERN + r")?\Z"
)
UI_URL_RE = re.compile(r"\Ahttps?://bdev\.localhost(:" + PORT_PATTERN + r")?(/[^\r\n]*)?\Z")
TARGET_HOST_RE = re.compile(
    r"\A[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.bdev\.localhost(:" + PORT_PATTERN + r")?\Z"
)
W3C_TRACE_ID_RE = re.compile(r"\A[0-9a-f]{32}\Z")
W3C_SPAN_ID_RE = re.compile(r"\A[0-9a-f]{16}\Z")
W3C_TRACE_FLAGS_RE = re.compile(r"\A[0-9a-f]{2}\Z")

LIFECYCLE_STATES = {
    "stopped",
    "starting",
    "ready",
    "draining",
    "sleeping",
    "failed",
    "orphaned",
    "removed",
}
WAIT_STATUSES = {"ready", "failed", "timed_out"}
ISOLATION_MODES = {"standard", "strict"}
HTTP_METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"}
COMPLETENESS_VALUES = {"complete", "truncated", "partial", "unknown"}

REQUIRED_UPSTREAM_HEADERS = {
    "x-bdev-contract",
    "x-bdev-project-id",
    "x-bdev-worktree-id",
    "x-bdev-preview-id",
    "x-bdev-group-id",
    "x-bdev-service-id",
    "x-bdev-run-id",
    "x-bdev-process-run-id",
    "x-bdev-generation",
    "x-bdev-request-id",
}
REQUIRED_COMPANION_HEADERS = {
    "x-bdev-scenario-id",
    "x-bdev-checkpoint-id",
    "x-bdev-fork-id",
    "x-bdev-verification-id",
}
REQUIRED_TRACE_HEADERS = {"traceparent", "tracestate"}
REQUIRED_JOIN_KEYS = {
    "project_id",
    "worktree_id",
    "preview_id",
    "group_id",
    "service_id",
    "run_id",
    "process_run_id",
    "scenario_id",
    "checkpoint_id",
    "fork_id",
    "verification_id",
}

DEVTOOLS_ENVELOPE_ALLOWED_KEYS = {
    "contract_id",
    "schema_version",
    "event_id",
    "producer_id",
    "producer_seq",
    "kind",
    "evidence_source",
    "completeness",
    "time_unix_ns",
    "end_unix_ns",
    "duration_ns",
    "mono_ns",
    "trace_id",
    "span_id",
    "parent_span_id",
    "trace_flags",
    "tracestate",
    "project_id",
    "worktree_id",
    "preview_id",
    "group_id",
    "service_id",
    "scenario_id",
    "checkpoint_id",
    "fork_id",
    "verification_id",
    "run_id",
    "process_run_id",
    "action_id",
    "request_id",
    "connection_id",
    "tx_id",
    "statement_id",
    "job_id",
    "model_call_id",
    "attempt_id",
    "replay_id",
    "replay_of_run_id",
    "replay_of_trace_id",
    "replay_of_request_id",
    "replay_of_event_id",
    "links",
    "carrier_conflicts",
    "payload",
}
DEVTOOLS_ENVELOPE_REQUIRED_KEYS = {
    "contract_id",
    "schema_version",
    "event_id",
    "producer_id",
    "producer_seq",
    "kind",
    "evidence_source",
    "completeness",
    "time_unix_ns",
    "payload",
}


def load_draft202012_validator(schema_path: Path, require_jsonschema: bool) -> Any | None:
    try:
        from jsonschema import Draft202012Validator  # type: ignore[import-not-found]
    except ImportError as exc:
        if require_jsonschema:
            raise RuntimeError(
                "jsonschema package is required (--require-jsonschema) for independent Draft 2020-12 evaluation"
            ) from exc
        return None
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def run_draft202012_validation(validator: Any | None, doc: Any, label: str) -> list[str]:
    if validator is None:
        return []
    errors: list[str] = []
    for err in validator.iter_errors(doc):
        path = ".".join(str(part) for part in err.absolute_path)
        loc = f"{label}.{path}" if path else label
        errors.append(f"[draft-2020-12] {loc}: {err.message}")
    return errors


def is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def is_u64_int(value: Any) -> bool:
    return is_int(value) and 0 <= value <= U64_MAX


def is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def is_decimal_u64(value: Any) -> bool:
    if not isinstance(value, str) or not DECIMAL_U64_RE.match(value):
        return False
    return int(value) <= U64_MAX


def is_devtools_interop_doc(doc: Any) -> bool:
    return isinstance(doc, dict) and (
        doc.get("contract_id") == DEVTOOLS_LINKAGE_SCHEMA
        or doc.get("schema") == DEVTOOLS_LINKAGE_SCHEMA
    )


def find_forbidden_keys(value: Any, path: str = "$") -> list[str]:
    hits: list[str] = []
    if isinstance(value, dict):
        for key, child in value.items():
            child_path = f"{path}.{key}"
            if key in FORBIDDEN_KEY_NAMES:
                hits.append(f"forbidden field '{key}' at {child_path}")
            hits.extend(find_forbidden_keys(child, child_path))
    elif isinstance(value, list):
        for idx, child in enumerate(value):
            hits.extend(find_forbidden_keys(child, f"{path}[{idx}]"))
    return hits


def check_exact_keys(obj: Any, required: set[str], label: str) -> list[str]:
    if not isinstance(obj, dict):
        return [f"{label}: expected object, got {type(obj).__name__}"]
    errors: list[str] = []
    actual = set(obj.keys())
    missing = sorted(required - actual)
    extra = sorted(actual - required)
    if missing:
        errors.append(f"{label}: missing required keys: {', '.join(missing)}")
    if extra:
        errors.append(f"{label}: unexpected extra keys: {', '.join(extra)}")
    return errors


def check_opaque_token(value: Any, label: str, nullable: bool = False) -> list[str]:
    if value is None and nullable:
        return []
    if not isinstance(value, str) or not OPAQUE_TOKEN_RE.match(value):
        return [f"{label}: invalid opaque token {value!r}"]
    return []


def check_preview_host(value: Any, label: str) -> list[str]:
    if not isinstance(value, str) or len(value) > 253 or not HOST_RE.match(value):
        return [f"{label}: invalid preview host {value!r}"]
    first_label = value.split(".", 1)[0]
    if len(first_label) >= 4 and first_label[2:4] == "--":
        return [f"{label}: label '{first_label}' must not contain '--' at positions 3-4"]
    return []


def check_string_list(value: Any, label: str, unique: bool = True, allow_empty_str: bool = False) -> list[str]:
    if not isinstance(value, list):
        return [f"{label}: expected array"]
    errors: list[str] = []
    seen: set[str] = set()
    for idx, item in enumerate(value):
        if not isinstance(item, str) or (not allow_empty_str and len(item) == 0):
            errors.append(f"{label}[{idx}]: expected non-empty string")
            continue
        if unique:
            if item in seen:
                errors.append(f"{label}[{idx}]: duplicate value {item!r}")
            seen.add(item)
    return errors


def validate_discovery(doc: Any, label: str = "$") -> list[str]:
    errors = find_forbidden_keys(doc, label)
    req = {"schema", "daemon_id", "version", "control_socket", "ui_url", "capabilities"}
    errors.extend(check_exact_keys(doc, req, label))
    if not isinstance(doc, dict):
        return errors
    if doc.get("schema") != SCHEMA_VERSION:
        errors.append(f"{label}.schema: expected {SCHEMA_VERSION!r}, got {doc.get('schema')!r}")
    errors.extend(check_opaque_token(doc.get("daemon_id"), f"{label}.daemon_id"))
    if not isinstance(doc.get("version"), str) or not doc["version"]:
        errors.append(f"{label}.version: expected non-empty string")
    if not isinstance(doc.get("control_socket"), str) or not doc["control_socket"]:
        errors.append(f"{label}.control_socket: expected non-empty string")
    if not isinstance(doc.get("ui_url"), str) or not UI_URL_RE.match(doc["ui_url"]):
        errors.append(f"{label}.ui_url: invalid control UI url {doc.get('ui_url')!r}")
    errors.extend(check_string_list(doc.get("capabilities"), f"{label}.capabilities", unique=True))
    return errors


def validate_process(proc: Any, label: str) -> list[str]:
    req = {"pid", "pgid", "start_unix", "start_usec"}
    errors = check_exact_keys(proc, req, label)
    if not isinstance(proc, dict):
        return errors
    if not is_int(proc.get("pid")) or not (1 <= proc["pid"] <= U32_MAX):
        errors.append(f"{label}.pid: expected integer in 1..{U32_MAX}")
    if not is_int(proc.get("pgid")) or not (1 <= proc["pgid"] <= U32_MAX):
        errors.append(f"{label}.pgid: expected integer in 1..{U32_MAX}")
    if not is_int(proc.get("start_unix")) or not (0 <= proc["start_unix"] <= I64_MAX):
        errors.append(f"{label}.start_unix: expected integer in 0..{I64_MAX}")
    if not is_int(proc.get("start_usec")) or not (0 <= proc["start_usec"] <= 999999):
        errors.append(f"{label}.start_usec: expected integer in 0..999999")
    return errors


def validate_readiness(rd: Any, label: str) -> list[str]:
    req = {"process_verified", "listener_verified", "probe_passed", "checked_at", "probe"}
    errors = check_exact_keys(rd, req, label)
    if not isinstance(rd, dict):
        return errors
    for k in ("process_verified", "listener_verified", "probe_passed"):
        if not isinstance(rd.get(k), bool):
            errors.append(f"{label}.{k}: expected boolean")
    if not isinstance(rd.get("checked_at"), str) or not RFC3339_RE.match(rd["checked_at"]):
        errors.append(f"{label}.checked_at: expected RFC3339 timestamp")
    if not isinstance(rd.get("probe"), str) or not rd["probe"]:
        errors.append(f"{label}.probe: expected non-empty string")
    return errors


def validate_failure(fail: Any, label: str) -> list[str]:
    req = {
        "code",
        "stage",
        "message",
        "redacted_command",
        "exit_code",
        "signal",
        "log_cursor",
        "log_tail",
    }
    errors = check_exact_keys(fail, req, label)
    if not isinstance(fail, dict):
        return errors
    for k in ("code", "stage", "message"):
        if not isinstance(fail.get(k), str) or not fail[k]:
            errors.append(f"{label}.{k}: expected non-empty string")
    if fail.get("redacted_command") is not None and not isinstance(fail.get("redacted_command"), str):
        errors.append(f"{label}.redacted_command: expected string or null")
    if fail.get("exit_code") is not None and not is_int(fail.get("exit_code")):
        errors.append(f"{label}.exit_code: expected integer or null")
    if fail.get("signal") is not None and not is_int(fail.get("signal")):
        errors.append(f"{label}.signal: expected integer or null")
    if not is_decimal_u64(fail.get("log_cursor")):
        errors.append(f"{label}.log_cursor: expected canonical DecimalU64 string")
    errors.extend(
        check_string_list(fail.get("log_tail"), f"{label}.log_tail", unique=False, allow_empty_str=True)
    )
    return errors


def validate_revision(rev: Any, label: str) -> list[str]:
    req = {"branch", "head_sha", "detached", "unborn", "dirty", "observed_at"}
    errors = check_exact_keys(rev, req, label)
    if not isinstance(rev, dict):
        return errors
    branch = rev.get("branch")
    if branch is not None and (not isinstance(branch, str) or len(branch) == 0):
        errors.append(f"{label}.branch: expected non-empty string or null")
    head_sha = rev.get("head_sha")
    if head_sha is not None and (not isinstance(head_sha, str) or not SHA_RE.match(head_sha)):
        errors.append(f"{label}.head_sha: expected 40- or 64-char lowercase hex sha or null")
    for k in ("detached", "unborn", "dirty"):
        if not isinstance(rev.get(k), bool):
            errors.append(f"{label}.{k}: expected boolean")
    if not isinstance(rev.get("observed_at"), str) or not RFC3339_RE.match(rev["observed_at"]):
        errors.append(f"{label}.observed_at: expected RFC3339 timestamp")
    if rev.get("detached") is True:
        if branch is not None:
            errors.append(f"{label}: detached HEAD must have branch == null")
        if rev.get("unborn") is True:
            errors.append(f"{label}: detached and unborn cannot both be true")
    if rev.get("unborn") is True and head_sha is not None:
        errors.append(f"{label}: unborn branch must have head_sha == null")
    return errors


def validate_metrics(metrics: Any, label: str) -> list[str]:
    req = {
        "memory_bytes",
        "cpu_ns",
        "cpu_percent",
        "active_http",
        "active_sse",
        "hmr_ws",
        "stateful_ws",
        "running_jobs",
    }
    errors = check_exact_keys(metrics, req, label)
    if not isinstance(metrics, dict):
        return errors
    for k in ("memory_bytes", "cpu_ns", "active_http", "active_sse", "hmr_ws", "stateful_ws", "running_jobs"):
        v = metrics.get(k)
        if v is not None and not is_u64_int(v):
            errors.append(f"{label}.{k}: expected integer in 0..{U64_MAX} or null")
    cp = metrics.get("cpu_percent")
    if cp is not None and (not is_number(cp) or cp < 0):
        errors.append(f"{label}.cpu_percent: expected non-negative number or null")
    return errors


def validate_eviction(ev: Any, label: str) -> list[str]:
    req = {"pinned", "restartable", "eligible", "blockers"}
    errors = check_exact_keys(ev, req, label)
    if not isinstance(ev, dict):
        return errors
    for k in ("pinned", "restartable", "eligible"):
        if not isinstance(ev.get(k), bool):
            errors.append(f"{label}.{k}: expected boolean")
    errors.extend(check_string_list(ev.get("blockers"), f"{label}.blockers", unique=True))
    if ev.get("pinned") is True and ev.get("eligible") is True:
        errors.append(f"{label}: pinned service cannot be eligible")
    if ev.get("restartable") is False and ev.get("eligible") is True:
        errors.append(f"{label}: non-restartable service cannot be eligible")
    if ev.get("eligible") is True and isinstance(ev.get("blockers"), list) and len(ev["blockers"]) > 0:
        errors.append(f"{label}: eligible service must have empty blockers")
    return errors


def validate_isolation(iso: Any, label: str) -> list[str]:
    req = {
        "mode",
        "verified",
        "browser_context_id",
        "database_id",
        "redis_namespace_id",
        "queue_destination_id",
        "verified_resources",
        "shared",
        "unknown",
    }
    errors = check_exact_keys(iso, req, label)
    if not isinstance(iso, dict):
        return errors
    mode = iso.get("mode")
    if mode not in ISOLATION_MODES:
        errors.append(f"{label}.mode: expected one of {sorted(ISOLATION_MODES)}")
    if not isinstance(iso.get("verified"), bool):
        errors.append(f"{label}.verified: expected boolean")
    for k in ("browser_context_id", "database_id", "redis_namespace_id", "queue_destination_id"):
        v = iso.get(k)
        if v is not None and (not isinstance(v, str) or not v):
            errors.append(f"{label}.{k}: expected non-empty string or null")
    for k in ("verified_resources", "shared", "unknown"):
        errors.extend(check_string_list(iso.get(k), f"{label}.{k}", unique=True))
    if all(isinstance(iso.get(k), list) for k in ("verified_resources", "shared", "unknown")):
        vset = set(iso["verified_resources"])
        sset = set(iso["shared"])
        uset = set(iso["unknown"])
        if vset & sset or vset & uset or sset & uset:
            errors.append(f"{label}: verified_resources, shared, and unknown must be pairwise disjoint")
        if mode == "strict" and iso.get("verified") is True and (sset or uset):
            errors.append(f"{label}: strict verified isolation requires empty shared and unknown lists")
    return errors


def validate_service_snapshot(snap: Any, label: str = "$") -> list[str]:
    errors = find_forbidden_keys(snap, label)
    req = {
        "schema",
        "daemon_id",
        "event_cursor",
        "project_id",
        "worktree_id",
        "worktree_path",
        "preview_id",
        "group_id",
        "service_id",
        "service_name",
        "run_id",
        "process_run_id",
        "generation",
        "scenario_id",
        "checkpoint_id",
        "fork_id",
        "verification_id",
        "revision",
        "host",
        "url",
        "https_url",
        "state",
        "ready",
        "readiness",
        "process",
        "metrics",
        "eviction",
        "isolation",
        "last_capture_at",
        "last_wake_ms",
        "log_cursor",
        "failure",
    }
    errors.extend(check_exact_keys(snap, req, label))
    if not isinstance(snap, dict):
        return errors

    if snap.get("schema") != SCHEMA_VERSION:
        errors.append(f"{label}.schema: expected {SCHEMA_VERSION!r}")
    for k in ("daemon_id", "project_id", "worktree_id", "preview_id", "group_id", "service_id", "run_id"):
        errors.extend(check_opaque_token(snap.get(k), f"{label}.{k}"))
    for k in ("process_run_id", "scenario_id", "checkpoint_id", "fork_id", "verification_id"):
        errors.extend(check_opaque_token(snap.get(k), f"{label}.{k}", nullable=True))
    if not isinstance(snap.get("worktree_path"), str) or not snap["worktree_path"]:
        errors.append(f"{label}.worktree_path: expected non-empty string")
    if not isinstance(snap.get("service_name"), str) or not snap["service_name"]:
        errors.append(f"{label}.service_name: expected non-empty string")
    if not is_decimal_u64(snap.get("event_cursor")):
        errors.append(f"{label}.event_cursor: expected canonical DecimalU64 string")
    if not is_decimal_u64(snap.get("log_cursor")):
        errors.append(f"{label}.log_cursor: expected canonical DecimalU64 string")
    if not is_u64_int(snap.get("generation")):
        errors.append(f"{label}.generation: expected integer in 0..{U64_MAX}")

    errors.extend(validate_revision(snap.get("revision"), f"{label}.revision"))
    errors.extend(check_preview_host(snap.get("host"), f"{label}.host"))
    url = snap.get("url")
    if not isinstance(url, str) or not HTTP_URL_RE.match(url):
        errors.append(f"{label}.url: invalid preview http url {url!r}")
    elif isinstance(snap.get("host"), str) and not (
        url == f"http://{snap['host']}" or url.startswith(f"http://{snap['host']}:")
    ):
        errors.append(f"{label}.url: url authority must match host field")
    https_url = snap.get("https_url")
    if https_url is not None:
        if not isinstance(https_url, str) or not HTTPS_URL_RE.match(https_url):
            errors.append(f"{label}.https_url: invalid preview https url {https_url!r}")
        elif isinstance(snap.get("host"), str) and not (
            https_url == f"https://{snap['host']}" or https_url.startswith(f"https://{snap['host']}:")
        ):
            errors.append(f"{label}.https_url: https_url authority must match host field")

    state = snap.get("state")
    if state not in LIFECYCLE_STATES:
        errors.append(f"{label}.state: invalid state {state!r}")
    ready = snap.get("ready")
    if not isinstance(ready, bool):
        errors.append(f"{label}.ready: expected boolean")

    rd = snap.get("readiness")
    if rd is not None:
        errors.extend(validate_readiness(rd, f"{label}.readiness"))
    proc = snap.get("process")
    if proc is not None:
        errors.extend(validate_process(proc, f"{label}.process"))
    errors.extend(validate_metrics(snap.get("metrics"), f"{label}.metrics"))
    errors.extend(validate_eviction(snap.get("eviction"), f"{label}.eviction"))
    errors.extend(validate_isolation(snap.get("isolation"), f"{label}.isolation"))

    lca = snap.get("last_capture_at")
    if lca is not None and (not isinstance(lca, str) or not RFC3339_RE.match(lca)):
        errors.append(f"{label}.last_capture_at: expected RFC3339 timestamp or null")
    lwm = snap.get("last_wake_ms")
    if lwm is not None and not is_u64_int(lwm):
        errors.append(f"{label}.last_wake_ms: expected integer in 0..{U64_MAX} or null")
    fail = snap.get("failure")
    if fail is not None:
        errors.extend(validate_failure(fail, f"{label}.failure"))

    # Cross-field lifecycle invariants
    if state != "ready" and ready is True:
        errors.append(f"{label}: state '{state}' must have ready == false")
    if state in {"stopped", "sleeping", "removed"}:
        if proc is not None:
            errors.append(f"{label}: state '{state}' must have process == null")
        if snap.get("process_run_id") is not None:
            errors.append(f"{label}: state '{state}' must have process_run_id == null")
        if rd is not None:
            errors.append(f"{label}: state '{state}' must have readiness == null")
    if state == "ready":
        if ready is not True:
            errors.append(f"{label}: state 'ready' must have ready == true")
        if snap.get("process_run_id") is None:
            errors.append(f"{label}: state 'ready' must have non-null process_run_id")
        if proc is None:
            errors.append(f"{label}: state 'ready' must have non-null process")
        if not isinstance(rd, dict) or not (
            rd.get("process_verified") is True
            and rd.get("listener_verified") is True
            and rd.get("probe_passed") is True
        ):
            errors.append(f"{label}: state 'ready' requires all readiness checks true")
    if state == "failed" and fail is None:
        errors.append(f"{label}: state 'failed' must have non-null failure")
    return errors


def validate_wait_result(doc: Any, label: str = "$") -> list[str]:
    errors = find_forbidden_keys(doc, label)
    req = {"schema", "status", "waited_ms", "event_cursor", "service", "failure"}
    errors.extend(check_exact_keys(doc, req, label))
    if not isinstance(doc, dict):
        return errors
    if doc.get("schema") != SCHEMA_VERSION:
        errors.append(f"{label}.schema: expected {SCHEMA_VERSION!r}")
    status = doc.get("status")
    if status not in WAIT_STATUSES:
        errors.append(f"{label}.status: invalid wait status {status!r}")
    if not is_u64_int(doc.get("waited_ms")):
        errors.append(f"{label}.waited_ms: expected integer in 0..{U64_MAX}")
    if not is_decimal_u64(doc.get("event_cursor")):
        errors.append(f"{label}.event_cursor: expected canonical DecimalU64 string")
    errors.extend(validate_service_snapshot(doc.get("service"), f"{label}.service"))
    fail = doc.get("failure")
    if fail is not None:
        errors.extend(validate_failure(fail, f"{label}.failure"))
    svc_ready = isinstance(doc.get("service"), dict) and doc["service"].get("ready") is True
    if status == "ready" and (fail is not None or not svc_ready):
        errors.append(f"{label}: wait status 'ready' requires failure == null and service.ready == true")
    if status == "failed" and (fail is None or svc_ready):
        errors.append(f"{label}: wait status 'failed' requires non-null failure and service.ready == false")
    if status == "timed_out" and svc_ready:
        errors.append(f"{label}: wait status 'timed_out' requires service.ready == false")
    return errors


def validate_mutation_guard(doc: Any, label: str = "$") -> list[str]:
    errors = find_forbidden_keys(doc, label)
    req = {"expected_generation", "expected_process_identity"}
    errors.extend(check_exact_keys(doc, req, label))
    if not isinstance(doc, dict):
        return errors
    if not is_u64_int(doc.get("expected_generation")):
        errors.append(f"{label}.expected_generation: expected integer in 0..{U64_MAX}")
    epi = doc.get("expected_process_identity")
    if epi is not None:
        errors.extend(validate_process(epi, f"{label}.expected_process_identity"))
    return errors


def validate_contract_descriptor(doc: Any, label: str = "$") -> list[str]:
    errors = find_forbidden_keys(doc, label)
    req = {
        "schema",
        "version",
        "schema_file",
        "supported_schema_versions",
        "discovery_path_default",
        "home_env_var",
        "control_host",
        "preview_host_template",
        "service_host_template",
        "states",
        "wait_statuses",
        "isolation_modes",
        "headers",
        "interop",
    }
    errors.extend(check_exact_keys(doc, req, label))
    if not isinstance(doc, dict):
        return errors
    if doc.get("schema") != SCHEMA_VERSION:
        errors.append(f"{label}.schema: expected {SCHEMA_VERSION!r}")
    if doc.get("schema_file") != "contracts/localhost-v1.schema.json":
        errors.append(f"{label}.schema_file: unexpected path {doc.get('schema_file')!r}")
    if doc.get("discovery_path_default") != "~/.local/state/blood-localhost/discovery.json":
        errors.append(f"{label}.discovery_path_default: unexpected default path")
    if doc.get("home_env_var") != "BLOOD_LOCALHOST_HOME":
        errors.append(f"{label}.home_env_var: expected BLOOD_LOCALHOST_HOME")
    if doc.get("control_host") != "bdev.localhost":
        errors.append(f"{label}.control_host: expected bdev.localhost")
    if doc.get("preview_host_template") != "p-<preview_token>.bdev.localhost":
        errors.append(f"{label}.preview_host_template: unexpected template")
    if doc.get("service_host_template") != "<service_slug>-<preview_token>.bdev.localhost":
        errors.append(f"{label}.service_host_template: unexpected template")
    if set(doc.get("states", [])) != LIFECYCLE_STATES or len(doc.get("states", [])) != len(LIFECYCLE_STATES):
        errors.append(f"{label}.states: mismatch against canonical lifecycle states")
    if set(doc.get("wait_statuses", [])) != WAIT_STATUSES or len(doc.get("wait_statuses", [])) != len(WAIT_STATUSES):
        errors.append(f"{label}.wait_statuses: mismatch against canonical wait statuses")
    if set(doc.get("isolation_modes", [])) != ISOLATION_MODES or len(doc.get("isolation_modes", [])) != len(ISOLATION_MODES):
        errors.append(f"{label}.isolation_modes: mismatch against canonical isolation modes")
    supported = doc.get("supported_schema_versions")
    errors.extend(check_string_list(supported, f"{label}.supported_schema_versions", unique=True))
    if isinstance(supported, list) and SCHEMA_VERSION not in supported:
        errors.append(f"{label}.supported_schema_versions: must include {SCHEMA_VERSION!r}")

    headers = doc.get("headers")
    errors.extend(
        check_exact_keys(
            headers,
            {"upstream", "optional_companion", "trace", "strip_inbound_prefix", "forbidden_public_fields"},
            f"{label}.headers",
        )
    )
    if isinstance(headers, dict):
        if set(headers.get("upstream", [])) != REQUIRED_UPSTREAM_HEADERS:
            errors.append(f"{label}.headers.upstream: mismatch against required x-bdev-* upstream headers")
        if set(headers.get("optional_companion", [])) != REQUIRED_COMPANION_HEADERS:
            errors.append(f"{label}.headers.optional_companion: mismatch against required x-bdev-* companion headers")
        if set(headers.get("trace", [])) != REQUIRED_TRACE_HEADERS:
            errors.append(f"{label}.headers.trace: expected ['traceparent', 'tracestate']")
        if headers.get("strip_inbound_prefix") != "x-bdev-":
            errors.append(f"{label}.headers.strip_inbound_prefix: expected 'x-bdev-'")
        if "launch_nonce" not in headers.get("forbidden_public_fields", []):
            errors.append(f"{label}.headers.forbidden_public_fields: must list 'launch_nonce'")

    interop = doc.get("interop")
    errors.extend(
        check_exact_keys(
            interop,
            {
                "blood_localhost_schema",
                "devtools_contract_version",
                "run_trace_linkage_schema",
                "evidence_source",
                "localhost_binary",
                "devtools_binary",
                "state_namespace",
                "join_keys",
            },
            f"{label}.interop",
        )
    )
    if isinstance(interop, dict):
        if interop.get("blood_localhost_schema") != SCHEMA_VERSION:
            errors.append(f"{label}.interop.blood_localhost_schema: expected {SCHEMA_VERSION!r}")
        if interop.get("devtools_contract_version") != "1.0.0":
            errors.append(f"{label}.interop.devtools_contract_version: expected '1.0.0'")
        if interop.get("run_trace_linkage_schema") != DEVTOOLS_LINKAGE_SCHEMA:
            errors.append(f"{label}.interop.run_trace_linkage_schema: expected {DEVTOOLS_LINKAGE_SCHEMA!r}")
        if interop.get("evidence_source") != "localhost_request":
            errors.append(f"{label}.interop.evidence_source: expected 'localhost_request'")
        if interop.get("localhost_binary") != "bdev":
            errors.append(f"{label}.interop.localhost_binary: expected 'bdev'")
        if interop.get("devtools_binary") != "bdev-devtools":
            errors.append(f"{label}.interop.devtools_binary: expected 'bdev-devtools'")
        if interop.get("state_namespace") != "blood-localhost":
            errors.append(f"{label}.interop.state_namespace: expected 'blood-localhost'")
        if set(interop.get("join_keys", [])) != REQUIRED_JOIN_KEYS:
            errors.append(f"{label}.interop.join_keys: mismatch against canonical join keys")
    return errors


def validate_devtools_interop_event(doc: Any, label: str = "$") -> list[str]:
    """Semantic validation for a Blood DevTools 1.0.0-rc1 IngestEventEnvelope (`http.request`)."""
    errors = find_forbidden_keys(doc, label)
    if not isinstance(doc, dict):
        return [f"{label}: expected object, got {type(doc).__name__}"]

    actual = set(doc.keys())
    missing = sorted(DEVTOOLS_ENVELOPE_REQUIRED_KEYS - actual)
    extra = sorted(actual - DEVTOOLS_ENVELOPE_ALLOWED_KEYS)
    if missing:
        errors.append(f"{label}: missing required keys: {', '.join(missing)}")
    if extra:
        errors.append(f"{label}: unexpected extra keys: {', '.join(extra)}")

    if doc.get("contract_id") != DEVTOOLS_LINKAGE_SCHEMA:
        errors.append(f"{label}.contract_id: expected {DEVTOOLS_LINKAGE_SCHEMA!r}")
    if doc.get("schema_version") != DEVTOOLS_SCHEMA_VERSION:
        errors.append(f"{label}.schema_version: expected {DEVTOOLS_SCHEMA_VERSION!r}")
    if doc.get("kind") != "http.request":
        errors.append(f"{label}.kind: expected 'http.request'")
    if doc.get("evidence_source") != "localhost_request":
        errors.append(f"{label}.evidence_source: expected 'localhost_request'")
    if doc.get("completeness") not in COMPLETENESS_VALUES:
        errors.append(f"{label}.completeness: invalid completeness {doc.get('completeness')!r}")

    for k in ("event_id", "producer_id", "project_id", "worktree_id", "preview_id", "group_id", "service_id", "run_id", "process_run_id", "request_id"):
        errors.extend(check_opaque_token(doc.get(k), f"{label}.{k}"))
    for k in ("scenario_id", "checkpoint_id", "fork_id", "verification_id"):
        if k in doc:
            errors.extend(check_opaque_token(doc.get(k), f"{label}.{k}", nullable=True))

    if not is_decimal_u64(doc.get("producer_seq")):
        errors.append(f"{label}.producer_seq: expected canonical DecimalU64 string")
    if not is_decimal_u64(doc.get("time_unix_ns")):
        errors.append(f"{label}.time_unix_ns: expected canonical DecimalU64 string")
    end_ns = doc.get("end_unix_ns")
    dur_ns = doc.get("duration_ns")
    if end_ns is not None and not is_decimal_u64(end_ns):
        errors.append(f"{label}.end_unix_ns: expected canonical DecimalU64 string or null")
    if dur_ns is not None and not is_decimal_u64(dur_ns):
        errors.append(f"{label}.duration_ns: expected canonical DecimalU64 string or null")
    if is_decimal_u64(doc.get("time_unix_ns")) and is_decimal_u64(end_ns) and is_decimal_u64(dur_ns):
        if int(end_ns) - int(doc["time_unix_ns"]) != int(dur_ns):
            errors.append(f"{label}.duration_ns: must equal end_unix_ns - time_unix_ns")

    trace_id = doc.get("trace_id")
    if not isinstance(trace_id, str) or not W3C_TRACE_ID_RE.match(trace_id) or trace_id == "0" * 32:
        errors.append(f"{label}.trace_id: expected non-zero 32-char lowercase hex W3C trace_id")
    span_id = doc.get("span_id")
    if not isinstance(span_id, str) or not W3C_SPAN_ID_RE.match(span_id) or span_id == "0" * 16:
        errors.append(f"{label}.span_id: expected non-zero 16-char lowercase hex W3C span_id")
    trace_flags = doc.get("trace_flags")
    if trace_flags is not None and (not isinstance(trace_flags, str) or not W3C_TRACE_FLAGS_RE.match(trace_flags)):
        errors.append(f"{label}.trace_flags: expected 2-char lowercase hex or null")
    tracestate = doc.get("tracestate")
    if tracestate is not None and (not isinstance(tracestate, str) or not tracestate or "\n" in tracestate or "\r" in tracestate):
        errors.append(f"{label}.tracestate: expected non-empty single-line string or null")

    payload = doc.get("payload")
    if not isinstance(payload, dict):
        errors.append(f"{label}.payload: expected object")
        return errors
    payload_allowed = {
        "method",
        "route",
        "status_code",
        "body_omitted",
        "target_host",
        "redacted_header_names",
        "synthetic_payload_allowed",
    }
    payload_required = {"method", "route", "status_code", "body_omitted"}
    p_actual = set(payload.keys())
    p_missing = sorted(payload_required - p_actual)
    p_extra = sorted(p_actual - payload_allowed)
    if p_missing:
        errors.append(f"{label}.payload: missing required keys: {', '.join(p_missing)}")
    if p_extra:
        errors.append(f"{label}.payload: unexpected extra keys: {', '.join(p_extra)}")
    if payload.get("method") not in HTTP_METHODS:
        errors.append(f"{label}.payload.method: invalid HTTP method {payload.get('method')!r}")
    if not isinstance(payload.get("route"), str) or not payload["route"].startswith("/"):
        errors.append(f"{label}.payload.route: expected route starting with '/'")
    if not is_int(payload.get("status_code")) or not (100 <= payload["status_code"] <= 599):
        errors.append(f"{label}.payload.status_code: expected integer in 100..599")
    if not isinstance(payload.get("body_omitted"), bool):
        errors.append(f"{label}.payload.body_omitted: expected boolean")
    target_host = payload.get("target_host")
    if not isinstance(target_host, str) or not TARGET_HOST_RE.match(target_host):
        errors.append(f"{label}.payload.target_host: invalid .bdev.localhost authority {target_host!r}")
    return errors


def validate_devtools_ready_snapshot_parity(
    ready_snap: dict[str, Any],
    devtools_event: dict[str, Any],
    label: str = "service-snapshot-ready.json -> devtools-localhost-event.json",
) -> list[str]:
    """Assert exact cross-fixture identity and authority mapping between Localhost and DevTools."""
    errors: list[str] = []
    if devtools_event.get("producer_id") != ready_snap.get("daemon_id"):
        errors.append(
            f"{label}: producer_id ({devtools_event.get('producer_id')!r}) must match ready snapshot daemon_id ({ready_snap.get('daemon_id')!r})"
        )
    shared_fields = (
        "project_id",
        "worktree_id",
        "preview_id",
        "group_id",
        "service_id",
        "run_id",
        "process_run_id",
        "scenario_id",
        "checkpoint_id",
        "fork_id",
        "verification_id",
    )
    for fld in shared_fields:
        if devtools_event.get(fld) != ready_snap.get(fld):
            errors.append(
                f"{label}: field '{fld}' drifted: devtools={devtools_event.get(fld)!r}, localhost={ready_snap.get(fld)!r}"
            )

    expected_authority = urlsplit(str(ready_snap.get("url", ""))).netloc
    actual_target_host = devtools_event.get("payload", {}).get("target_host")
    if not expected_authority or actual_target_host != expected_authority:
        errors.append(
            f"{label}: payload.target_host ({actual_target_host!r}) must match authority derived from ready snapshot url ({expected_authority!r})"
        )
    if devtools_event.get("payload", {}).get("body_omitted") is not True:
        errors.append(f"{label}: payload.body_omitted must be true")
    return errors


def validate_service_list(doc: Any, label: str = "$") -> list[str]:
    errors = find_forbidden_keys(doc, label)
    req = {"schema", "daemon_id", "event_cursor", "services"}
    errors.extend(check_exact_keys(doc, req, label))
    if not isinstance(doc, dict):
        return errors
    if doc.get("schema") != SCHEMA_VERSION:
        errors.append(f"{label}.schema: expected {SCHEMA_VERSION!r}")
    errors.extend(check_opaque_token(doc.get("daemon_id"), f"{label}.daemon_id"))
    if not is_decimal_u64(doc.get("event_cursor")):
        errors.append(f"{label}.event_cursor: expected canonical DecimalU64 string")
    services = doc.get("services")
    if not isinstance(services, list):
        errors.append(f"{label}.services: expected array")
    else:
        for idx, item in enumerate(services):
            errors.extend(validate_service_snapshot(item, f"{label}.services[{idx}]"))
    return errors


def validate_error_response(doc: Any, label: str = "$") -> list[str]:
    errors = find_forbidden_keys(doc, label)
    req = {"schema", "error"}
    errors.extend(check_exact_keys(doc, req, label))
    if not isinstance(doc, dict):
        return errors
    if doc.get("schema") != SCHEMA_VERSION:
        errors.append(f"{label}.schema: expected {SCHEMA_VERSION!r}")
    err = doc.get("error")
    errors.extend(check_exact_keys(err, {"code", "message", "http_status", "hint", "candidates"}, f"{label}.error"))
    if isinstance(err, dict):
        for k in ("code", "message"):
            if not isinstance(err.get(k), str) or not err[k]:
                errors.append(f"{label}.error.{k}: expected non-empty string")
        hs = err.get("http_status")
        if hs is not None and (not is_int(hs) or not (400 <= hs <= 599)):
            errors.append(f"{label}.error.http_status: expected 400..599 or null")
        if err.get("hint") is not None and not isinstance(err.get("hint"), str):
            errors.append(f"{label}.error.hint: expected string or null")
        cands = err.get("candidates")
        if not isinstance(cands, list):
            errors.append(f"{label}.error.candidates: expected array")
    return errors


def classify_and_validate_semantics(doc: Any, filename: str) -> list[str]:
    if not isinstance(doc, dict):
        return [f"{filename}: top-level document must be a JSON object"]
    if is_devtools_interop_doc(doc):
        return validate_devtools_interop_event(doc, filename)
    if "control_socket" in doc:
        return validate_discovery(doc, filename)
    if "expected_generation" in doc:
        return validate_mutation_guard(doc, filename)
    if "waited_ms" in doc and "service" in doc:
        return validate_wait_result(doc, filename)
    if "headers" in doc and "interop" in doc:
        return validate_contract_descriptor(doc, filename)
    if "services" in doc and "project_id" not in doc:
        return validate_service_list(doc, filename)
    if "error" in doc and "project_id" not in doc:
        return validate_error_response(doc, filename)
    return validate_service_snapshot(doc, filename)


def validate_schema_file(schema_path: Path) -> list[str]:
    errors: list[str] = []
    raw = schema_path.read_text(encoding="utf-8")
    schema = json.loads(raw)
    if schema.get("$schema") != EXPECTED_SCHEMA_DRAFT:
        errors.append(f"schema $schema must be {EXPECTED_SCHEMA_DRAFT!r}")
    defs = schema.get("$defs")
    if not isinstance(defs, dict):
        return ["schema missing $defs object"]
    required_defs = {
        "DecimalU64",
        "OpaqueToken",
        "ContractDescriptor",
        "DiscoveryDocument",
        "ServiceSnapshot",
        "ServiceList",
        "WaitResult",
        "MutationGuard",
        "ErrorResponse",
        "RevisionSnapshot",
        "ReadinessStatus",
        "ProcessIdentity",
        "ServiceMetrics",
        "EvictionStatus",
        "IsolationStatus",
        "FailureDetail",
    }
    missing = sorted(required_defs - set(defs.keys()))
    if missing:
        errors.append(f"schema missing required $defs: {', '.join(missing)}")
    for name, definition in defs.items():
        props = definition.get("properties", {}) if isinstance(definition, dict) else {}
        if isinstance(props, dict) and "launch_nonce" in props:
            errors.append(f"schema $defs.{name} must not define public property 'launch_nonce'")
    return errors


def validate_devtools_schema_file(schema_path: Path) -> list[str]:
    errors: list[str] = []
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    if schema.get("$schema") != EXPECTED_SCHEMA_DRAFT:
        errors.append(f"vendored DevTools schema $schema must be {EXPECTED_SCHEMA_DRAFT!r}")
    defs = schema.get("$defs")
    if not isinstance(defs, dict):
        return ["vendored DevTools schema missing $defs object"]
    for required_def in ("IngestEventEnvelope", "HttpRequestPayload", "OpaqueId", "DecimalU64"):
        if required_def not in defs:
            errors.append(f"vendored DevTools schema missing $defs.{required_def}")
    return errors


def validate_document(
    localhost_validator: Any | None,
    devtools_validator: Any | None,
    doc: Any,
    label: str,
) -> tuple[list[str], list[str]]:
    active_validator = devtools_validator if is_devtools_interop_doc(doc) else localhost_validator
    schema_errs = run_draft202012_validation(active_validator, doc, label)
    semantic_errs = classify_and_validate_semantics(doc, label)
    return schema_errs, semantic_errs


def validate_group_examples(repo: Path, require_jsonschema: bool) -> int:
    """Check contracts/bdev-group-v1.schema.json and its examples. Returns the failure count.

    `invalid-config` examples pass the schema on purpose: only `bdev.groups.parse_group` can refuse
    them, and `blood test src/groups` checks that it does.
    """
    validator = load_draft202012_validator(repo / "contracts" / "bdev-group-v1.schema.json", require_jsonschema)
    failures = 0
    for folder, want_valid in (("valid", True), ("invalid-schema", False), ("invalid-config", True)):
        paths = sorted((repo / "contracts" / "examples" / "groups" / folder).glob("*.json"))
        if not paths:
            failures += 1
            print(f"error: no group examples found under {folder}", file=sys.stderr)
        for path in paths:
            doc = json.loads(path.read_text(encoding="utf-8"))
            if validator is not None and validator.is_valid(doc) != want_valid:
                failures += 1
                print(f"error: group example {folder}/{path.name}: expected schema valid={want_valid}", file=sys.stderr)
        mode = "draft-2020-12" if validator is not None else "JSON syntax only, jsonschema is not installed"
        print(f"ok: checked {len(paths)} group examples in {folder} ({mode})")
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate blood-localhost/v1 schema, vendored DevTools schema, examples, and CLI parity.")
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--bdev", type=Path, default=None, help="Optional compiled bdev binary to verify contract parity.")
    parser.add_argument("--payload", type=Path, action="append", default=[], help="Validate an additional JSON payload file.")
    parser.add_argument("--payload-only", action="store_true", help="Skip re-validating schema/examples and only validate --payload files.")
    parser.add_argument(
        "--require-jsonschema",
        action="store_true",
        help="Fail if python3 `jsonschema` (Draft 2020-12) is not installed.",
    )
    args = parser.parse_args()

    repo = args.repo_root
    failures = 0
    schema_path = repo / "contracts" / "localhost-v1.schema.json"
    devtools_schema_path = repo / VENDORED_DEVTOOLS_SCHEMA_REL
    valid_dir = repo / "contracts" / "examples" / "valid"

    if not schema_path.is_file():
        print(f"error: schema file missing: {schema_path}", file=sys.stderr)
        return 1
    if not devtools_schema_path.is_file():
        print(f"error: vendored DevTools schema file missing: {devtools_schema_path}", file=sys.stderr)
        return 1

    try:
        localhost_validator = load_draft202012_validator(schema_path, args.require_jsonschema)
        devtools_validator = load_draft202012_validator(devtools_schema_path, args.require_jsonschema)
    except Exception as exc:  # noqa: BLE001
        print(f"error: Draft 2020-12 schema evaluation failed: {exc}", file=sys.stderr)
        return 1

    mode_label = "draft-2020-12+semantic" if localhost_validator is not None else "semantic-stdlib"

    if not args.payload_only:
        schema_errors = validate_schema_file(schema_path) + validate_devtools_schema_file(devtools_schema_path)
        if schema_errors:
            for err in schema_errors:
                print(f"error: {err}", file=sys.stderr)
            return 1
        print(f"ok: validated schema {schema_path.relative_to(repo)} ({mode_label})")
        print(f"ok: validated vendored schema {devtools_schema_path.relative_to(repo)} ({mode_label})")

        invalid_dir = repo / "contracts" / "examples" / "invalid"
        valid_files = sorted(valid_dir.glob("*.json"))
        invalid_files = sorted(invalid_dir.glob("*.json"))
        if not valid_files:
            print(f"error: no valid examples found under {valid_dir}", file=sys.stderr)
            return 1
        if not invalid_files:
            print(f"error: no invalid examples found under {invalid_dir}", file=sys.stderr)
            return 1

        ready_fixture = valid_dir / "service-snapshot-ready.json"
        interop_fixture = valid_dir / "devtools-localhost-event.json"
        bad_interop_fixture = invalid_dir / "devtools-localhost-event-bad-envelope.json"
        for req_path in (ready_fixture, interop_fixture, bad_interop_fixture):
            if not req_path.is_file():
                print(f"error: missing required companion fixture: {req_path}", file=sys.stderr)
                return 1

        for path in valid_files:
            doc = json.loads(path.read_text(encoding="utf-8"))
            schema_errs, semantic_errs = validate_document(localhost_validator, devtools_validator, doc, path.name)
            all_errs = schema_errs + semantic_errs
            if all_errs:
                failures += 1
                print(f"error: valid example failed validation: {path.name}", file=sys.stderr)
                for err in all_errs:
                    print(f"  - {err}", file=sys.stderr)
            else:
                tag = f"devtools-{mode_label}" if is_devtools_interop_doc(doc) else mode_label
                print(f"ok: valid example passed ({tag}): {path.name}")

        ready_doc = json.loads(ready_fixture.read_text(encoding="utf-8"))
        interop_doc = json.loads(interop_fixture.read_text(encoding="utf-8"))
        parity_errs = validate_devtools_ready_snapshot_parity(ready_doc, interop_doc)
        if parity_errs:
            failures += 1
            print("error: Localhost -> DevTools companion fixture parity check failed:", file=sys.stderr)
            for err in parity_errs:
                print(f"  - {err}", file=sys.stderr)
        else:
            print("ok: verified exact field parity between service-snapshot-ready.json and devtools-localhost-event.json")

        for path in invalid_files:
            doc = json.loads(path.read_text(encoding="utf-8"))
            schema_errs, semantic_errs = validate_document(localhost_validator, devtools_validator, doc, path.name)
            if not semantic_errs:
                failures += 1
                print(f"error: invalid example unexpectedly passed semantic validation: {path.name}", file=sys.stderr)
            elif localhost_validator is not None and not schema_errs:
                failures += 1
                print(
                    f"error: invalid example bypassed Draft 2020-12 JSON Schema validation: {path.name}",
                    file=sys.stderr,
                )
            else:
                schema_kind = "devtools-schema" if is_devtools_interop_doc(doc) else "schema"
                print(
                    f"ok: invalid example rejected ({len(schema_errs)} {schema_kind}, {len(semantic_errs)} semantic): {path.name}"
                )

        failures += validate_group_examples(repo, args.require_jsonschema)

    for extra_path in args.payload:
        doc = json.loads(extra_path.read_text(encoding="utf-8"))
        schema_errs, semantic_errs = validate_document(localhost_validator, devtools_validator, doc, str(extra_path))
        all_errs = schema_errs + semantic_errs
        if all_errs:
            failures += 1
            print(f"error: payload failed validation: {extra_path}", file=sys.stderr)
            for err in all_errs:
                print(f"  - {err}", file=sys.stderr)
        else:
            print(f"ok: payload passed ({mode_label}): {extra_path}")

    if args.bdev is not None:
        bdev_bin = args.bdev.resolve()
        if not bdev_bin.is_file():
            print(f"error: bdev binary not found: {bdev_bin}", file=sys.stderr)
            return 1
        proc = subprocess.run(
            [str(bdev_bin), "contract", "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            print(f"error: '{bdev_bin} contract --json' exited {proc.returncode}: {proc.stderr}", file=sys.stderr)
            return 1
        if proc.stderr.strip():
            print(f"error: '{bdev_bin} contract --json' wrote unexpected stderr: {proc.stderr}", file=sys.stderr)
            return 1
        cli_doc = json.loads(proc.stdout)
        schema_errs, semantic_errs = validate_document(
            localhost_validator, devtools_validator, cli_doc, "bdev contract --json"
        )
        all_errs = schema_errs + semantic_errs
        if all_errs:
            failures += 1
            print("error: bdev contract --json failed validation:", file=sys.stderr)
            for err in all_errs:
                print(f"  - {err}", file=sys.stderr)
        else:
            ref_doc = json.loads((valid_dir / "contract-descriptor-valid.json").read_text(encoding="utf-8"))
            if cli_doc != ref_doc:
                failures += 1
                print("error: bdev contract --json drifted from contracts/examples/valid/contract-descriptor-valid.json", file=sys.stderr)
            else:
                print(f"ok: bdev contract --json matches contract-descriptor-valid.json ({mode_label})")

        bad_proc = subprocess.run(
            [str(bdev_bin), "contract", "--schema-version", "blood-localhost/v99", "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        if bad_proc.returncode == 0:
            failures += 1
            print("error: unknown --schema-version unexpectedly exited 0", file=sys.stderr)
        elif bad_proc.stdout.strip():
            failures += 1
            print(f"error: unknown --schema-version polluted stdout: {bad_proc.stdout!r}", file=sys.stderr)
        else:
            err_doc = json.loads(bad_proc.stderr)
            err_schema_errs, err_semantic_errs = validate_document(
                localhost_validator, devtools_validator, err_doc, "bdev contract --schema-version error"
            )
            if err_schema_errs or err_semantic_errs or err_doc.get("error", {}).get("code") != "UNSUPPORTED_SCHEMA_VERSION":
                failures += 1
                print(f"error: unexpected unknown schema version error payload: {bad_proc.stderr}", file=sys.stderr)
            else:
                print(f"ok: unknown --schema-version rejected with UNSUPPORTED_SCHEMA_VERSION ({mode_label})")

    if failures > 0:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
