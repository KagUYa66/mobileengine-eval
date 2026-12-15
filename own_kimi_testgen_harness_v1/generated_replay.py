#!/usr/bin/env python3
"""Deterministic replay runner for frozen Kimi generated test actions.

Compatible with the Track A GHA runner CLI:

    python generated_replay.py --task <.../task.json> --serial <serial>

The candidate directory is read from ``ME_GENERATED_DIR``.  The runner only
drives UI selectors through ``uilib`` (imported via ``PYTHONPATH``) and has no
model/LLM code path at all.  It never imports ``ref`` or ``oracle``.

Safety/accounting properties:
  * no LLM/chat function is called anywhere (structural zero model calls);
  * every action is a strict tap_text / tap_id / tap_cd selector;
  * selectors are evaluated on a fresh ``U.dump`` and executed with the exact
    ``U.tap_text`` / ``U.tap_id_suffix`` / ``U.tap_content_desc`` helper;
  * a missing selector fails closed, retaining observations collected so far;
  * ``traj.json`` is always written atomically next to ``task.json``;
  * no success/verdict=pass is self-reported.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import math
import os
import pathlib
import re
import sys
import time
from typing import Any

import uilib as U  # noqa: E402  (provided through PYTHONPATH)

CANDIDATE_SCHEMA = "kimi-generated-test-actions-v1"
LEDGER_SCHEMA = "kimi-generated-replay-ledger-v1"
MODEL_ACCOUNTING_STRUCTURAL_ZERO = "no_model_calls_by_construction"
RUNNER_NAME = "generated_replay.py"

ACTION_TYPES = ("tap_text", "tap_id", "tap_cd")
ACTION_TYPE_KEYS = ("type", "action", "op", "kind")
VALUE_KEYS = ("value", "target", "arg", "selector")
TYPE_VALUE_KEYS = {
    "tap_text": ("text", "label", "text_exact"),
    "tap_id": ("id_suffix", "id", "resource_id_suffix", "resource_id", "suffix"),
    "tap_cd": ("content_desc", "content-desc", "content_description", "cd", "desc"),
}
ALLOWED_ACTION_METADATA = {
    "source", "sources", "citation", "citations", "evidence",
    "reason", "note", "notes", "comment", "description", "citation_index",
}
FORBIDDEN_SELECTOR_KEYS = {
    "x", "y", "xy", "coord", "coords", "coordinate", "coordinates",
    "point", "bounds", "rect", "bbox", "screen_x", "screen_y",
}
FORBIDDEN_ASSERTION_KEYS = {
    "assert", "asserts", "assertion", "assertions", "expect", "expects",
    "expected", "verify", "verification", "oracle", "check",
}

SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")

DEFAULT_SETTLE_POLLS = 4
DEFAULT_SETTLE_INTERVAL = 0.4
MAX_SETTLE_POLLS = 8
MAX_SETTLE_INTERVAL = 1.0


class ReplayFailure(Exception):
    """Deterministic, classified failure for the replay ledger."""

    def __init__(self, error_class: str, message: str):
        super().__init__(message)
        self.error_class = error_class
        self.message = message


def utc_now_iso() -> str:
    return (datetime.datetime.now(datetime.timezone.utc)
            .isoformat(timespec="milliseconds").replace("+00:00", "Z"))


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and bool(SHA256_RE.match(value))


def _is_truthy_env(value: Any) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _now(now_fn) -> str:
    return now_fn() if now_fn is not None else utc_now_iso()


def _error_text(exc: BaseException, limit: int = 600) -> str:
    text = "%s: %s" % (type(exc).__name__, exc)
    return text[-limit:]


# --------------------------------------------------------------------------
# Candidate / task validation
# --------------------------------------------------------------------------
def load_task(task_path: pathlib.Path) -> dict:
    if not task_path.is_file():
        raise ReplayFailure("task_invalid", "task.json not found: %s" % task_path)
    try:
        raw = task_path.read_bytes()
        task = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ReplayFailure("task_invalid", "task.json unreadable: %s" % _error_text(exc))
    if not isinstance(task, dict):
        raise ReplayFailure("task_invalid", "task.json must be a JSON object")
    task_id = task.get("id")
    app = task.get("app")
    if not isinstance(task_id, str) or not task_id.strip():
        raise ReplayFailure("task_invalid", "task.json has no non-empty string id")
    if not isinstance(app, str) or not app.strip():
        raise ReplayFailure("task_invalid", "task.json has no non-empty string app")
    return task


def locate_candidate(generated_dir: str | None, task_id: str) -> pathlib.Path:
    if not generated_dir or not str(generated_dir).strip():
        raise ReplayFailure("candidate_missing", "ME_GENERATED_DIR is not set")
    root = pathlib.Path(generated_dir)
    if not root.is_dir():
        raise ReplayFailure("candidate_missing",
                            "ME_GENERATED_DIR is not a directory: %s" % root)
    patterns = [
        root / (task_id + ".json"),
        root / task_id / "candidate.json",
        root / task_id / "actions.json",
        root / task_id / "generated_actions.json",
    ]
    found = [path for path in patterns if path.is_file()]
    if not found:
        raise ReplayFailure("candidate_missing",
                            "no candidate file for %s in %s" % (task_id, root))
    if len(found) > 1:
        raise ReplayFailure(
            "candidate_ambiguous",
            "multiple candidate files for %s: %s" % (
                task_id, ", ".join(str(path) for path in found)))
    return found[0]


HASH_CONTAINER_KEYS = {
    "public_hashes", "public_hash", "hashes", "hash",
    "source_hashes", "public_file_hashes", "public_files",
}


def _hashish_key(key: Any) -> bool:
    text = str(key).strip().lower()
    return any(token in text for token in ("sha", "hash", "digest", "checksum"))


def _push_hash_claim(claims: list, key: Any, value: Any,
                     in_hash_container: bool = False) -> None:
    if isinstance(value, str):
        text_key = str(key).strip().lower()
        if text_key in ("task_id", "app", "schema", "id", "spec_id"):
            return
        if in_hash_container or _hashish_key(key) or _is_sha256(value):
            claims.append((str(key), value))
    elif isinstance(value, dict):
        inner = None
        for hash_key in ("sha256", "hash", "digest", "checksum"):
            if hash_key in value and isinstance(value[hash_key], str):
                inner = value[hash_key]
                break
        if inner is not None:
            # Prefer an embedded path/file name for classification when present.
            label = key
            for path_key in ("path", "file", "name", "relpath", "relative_path"):
                if isinstance(value.get(path_key), str) and value.get(path_key).strip():
                    label = value[path_key]
                    break
            claims.append((str(label), inner))
        else:
            child_container = (in_hash_container
                               or str(key).strip().lower() in HASH_CONTAINER_KEYS)
            for child_key, child_value in value.items():
                _push_hash_claim(claims, child_key, child_value, child_container)
    elif isinstance(value, list):
        child_container = (in_hash_container
                           or str(key).strip().lower() in HASH_CONTAINER_KEYS)
        for entry in value:
            if isinstance(entry, dict):
                label = None
                for path_key in ("path", "file", "name", "relpath", "relative_path", "target"):
                    if isinstance(entry.get(path_key), str) and entry.get(path_key).strip():
                        label = entry[path_key]
                        break
                if label is None:
                    # Single-key mapping entries like {"task.json": "..."}.
                    if len(entry) == 1:
                        child_key, child_value = next(iter(entry.items()))
                        _push_hash_claim(claims, child_key, child_value,
                                         child_container)
                        continue
                    label = ""
                digest = None
                for hash_key in ("sha256", "hash", "digest", "checksum"):
                    if isinstance(entry.get(hash_key), str):
                        digest = entry[hash_key]
                        break
                if digest is not None:
                    claims.append((str(label), digest))
                else:
                    for child_key, child_value in entry.items():
                        _push_hash_claim(claims, child_key, child_value,
                                         child_container)
            elif isinstance(entry, str) and child_container:
                claims.append(("", entry))


def _collect_hash_claims(candidate: dict) -> list[tuple[str, str]]:
    claims: list[tuple[str, str]] = []
    handled: set[str] = set()
    for container_key in (
            "public_hashes", "public_hash", "public", "hashes", "hash",
            "source_hashes", "public_file_hashes", "public_files"):
        if container_key in candidate:
            handled.add(container_key)
            _push_hash_claim(claims, container_key, candidate[container_key],
                             container_key.lower() in HASH_CONTAINER_KEYS)
    # Also accept flat/aliased top-level hash fields (e.g. task_hash,
    # spec_agent_md_sha256) without treating arbitrary metadata as hashes.
    for key, value in candidate.items():
        if key in handled or key in ("schema", "task_id", "app"):
            continue
        if _hashish_key(key) or _classify_hash_key(str(key)) is not None:
            _push_hash_claim(claims, key, value, False)
    return claims


def _classify_hash_key(key: str) -> str | None:
    if not isinstance(key, str):
        return None
    norm = key.strip().lower().replace("\\", "/")
    if norm in ("task_id", "app", "schema", "id", "spec_id"):
        return None
    base = norm.rsplit("/", 1)[-1]
    name = base
    changed = True
    while changed:
        changed = False
        for suffix in ("_sha256", ".sha256", "-sha256", "_hash", ".hash",
                       "-hash", "_hex", ".hex"):
            if name.endswith(suffix):
                name = name[: -len(suffix)]
                changed = True
        for suffix in (".json", ".md"):
            if name.endswith(suffix):
                name = name[: -len(suffix)]
                changed = True
    token = name.replace("-", "_")
    if "spec" in token:
        return "spec_agent.md"
    if "task" in token:
        return "task.json"
    return None


def validate_public_hashes(candidate: dict, task_path: pathlib.Path) -> dict:
    """Verify every recognizable frozen-public hash claim.

    Canonical form is ``public_hashes: {"task_sha256": ..., "spec_sha256": ...}``.
    Relative path keys such as ``task.json`` / ``spec_agent.md`` and common
    flat/nested aliases are accepted, but every claim that maps to a public
    file next to ``task.json`` must match its actual SHA-256.
    """
    claims = _collect_hash_claims(candidate)
    if not claims:
        raise ReplayFailure("candidate_invalid",
                            "candidate has no public hashes")
    known_files = {
        "task.json": task_path,
        "spec_agent.md": task_path.parent / "spec_agent.md",
    }
    actual_cache: dict[str, str | None] = {}
    verified: dict[str, str] = {}
    recognized = 0
    for key, claimed in claims:
        target = _classify_hash_key(key)
        if target is None:
            continue
        if not _is_sha256(claimed):
            raise ReplayFailure(
                "candidate_invalid",
                "public hash for %s is not a SHA-256 hex digest" % target)
        recognized += 1
        actual_path = known_files[target]
        if target not in actual_cache:
            actual_cache[target] = (sha256_file(actual_path)
                                    if actual_path.is_file() else None)
        actual = actual_cache[target]
        if actual is None:
            raise ReplayFailure(
                "candidate_invalid",
                "candidate cites public file %s but it is absent next to task.json"
                % target)
        if claimed.lower() != actual.lower():
            raise ReplayFailure(
                "candidate_invalid",
                "public hash mismatch for %s: candidate=%s actual=%s"
                % (target, claimed.lower(), actual))
        verified[target] = actual
    if recognized == 0 or not verified:
        raise ReplayFailure(
            "candidate_invalid",
            "candidate public hashes do not reference task.json or spec_agent.md")
    return verified


def validate_citations(candidate: dict, raw_actions: list) -> None:
    for key in ("source_citations", "citations", "sources", "evidence",
                "source_citation"):
        if key in candidate and _has_citation_value(candidate[key]):
            return
    # Per-action source citations are also acceptable.
    if raw_actions and all(
            isinstance(item, dict)
            and any(_has_citation_value(item.get(key))
                    for key in ("source", "sources", "citation", "citations",
                                "evidence"))
            for item in raw_actions):
        return
    raise ReplayFailure("candidate_invalid",
                        "candidate has no non-empty source citations")


def _has_citation_value(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list):
        return bool(value) and any(_has_citation_value(entry) for entry in value)
    if isinstance(value, dict):
        return bool(value) and any(_has_citation_value(entry)
                                   for entry in value.values())
    return False


def normalize_action(item: Any, index: int) -> dict:
    where = "action %d" % index
    if not isinstance(item, dict):
        raise ReplayFailure("candidate_invalid", "%s must be a JSON object" % where)

    lower_keys = {str(key).lower() for key in item}
    forbidden = lower_keys & (FORBIDDEN_SELECTOR_KEYS | FORBIDDEN_ASSERTION_KEYS)
    if forbidden:
        raise ReplayFailure(
            "candidate_invalid",
            "%s contains forbidden keys: %s" % (where, sorted(forbidden)))

    type_keys = [key for key in ACTION_TYPE_KEYS if key in item]
    direct_action_keys = [key for key in ACTION_TYPES if key in item]

    if direct_action_keys and not type_keys:
        if len(direct_action_keys) != 1:
            raise ReplayFailure("candidate_invalid",
                                "%s names multiple action types" % where)
        action_type = direct_action_keys[0]
        allowed = {action_type} | ALLOWED_ACTION_METADATA
        unknown = [key for key in item if key not in allowed]
        if unknown:
            raise ReplayFailure("candidate_invalid",
                                "%s has unexpected keys: %s" % (where, sorted(unknown)))
        value = item[action_type]
    else:
        if len(type_keys) != 1:
            raise ReplayFailure(
                "candidate_invalid",
                "%s must have exactly one action type key among %s"
                % (where, list(ACTION_TYPE_KEYS)))
        action_type = item[type_keys[0]]
        if not isinstance(action_type, str) or action_type not in ACTION_TYPES:
            raise ReplayFailure(
                "candidate_invalid",
                "%s has unsupported action type %r (allowed: %s)"
                % (where, action_type, list(ACTION_TYPES)))
        allowed = (set(ACTION_TYPE_KEYS) | set(VALUE_KEYS)
                   | set(TYPE_VALUE_KEYS[action_type])
                   | ALLOWED_ACTION_METADATA)
        unknown = [key for key in item if key not in allowed]
        if unknown:
            raise ReplayFailure("candidate_invalid",
                                "%s has unexpected keys: %s" % (where, sorted(unknown)))
        value_keys = [key for key in VALUE_KEYS if key in item]
        value_keys += [key for key in TYPE_VALUE_KEYS[action_type] if key in item]
        # De-duplicate while preserving order (some aliases overlap only across types).
        value_keys = list(dict.fromkeys(value_keys))
        if len(value_keys) != 1:
            raise ReplayFailure(
                "candidate_invalid",
                "%s must have exactly one selector value field; found %s"
                % (where, value_keys))
        value = item[value_keys[0]]

    if not isinstance(value, str) or not value.strip():
        raise ReplayFailure("candidate_invalid",
                            "%s selector value must be a non-empty string" % where)
    return {"type": action_type, "value": value}


def validate_candidate(candidate: Any, task: dict,
                       task_path: pathlib.Path) -> tuple[list[dict], list, dict]:
    if not isinstance(candidate, dict):
        raise ReplayFailure("candidate_invalid", "candidate must be a JSON object")
    schema = candidate.get("schema")
    if schema != CANDIDATE_SCHEMA:
        raise ReplayFailure(
            "candidate_invalid",
            "candidate schema must be %r, got %r" % (CANDIDATE_SCHEMA, schema))
    task_id = candidate.get("task_id")
    app = candidate.get("app")
    if not isinstance(task_id, str) or not task_id:
        raise ReplayFailure("candidate_invalid", "candidate task_id is missing/invalid")
    if task_id != task.get("id"):
        raise ReplayFailure(
            "candidate_task_mismatch",
            "candidate task_id %r != task id %r" % (task_id, task.get("id")))
    if not isinstance(app, str) or not app:
        raise ReplayFailure("candidate_invalid", "candidate app is missing/invalid")
    if app != task.get("app"):
        raise ReplayFailure(
            "candidate_task_mismatch",
            "candidate app %r != task app %r" % (app, task.get("app")))
    verified_hashes = validate_public_hashes(candidate, task_path)

    action_keys_present = [key for key in
                           ("actions", "tap_actions", "generated_actions",
                            "ordered_actions")
                           if key in candidate]
    if len(action_keys_present) > 1:
        raise ReplayFailure("candidate_invalid",
                            "candidate has multiple action list fields: %s"
                            % action_keys_present)
    if action_keys_present:
        raw_actions = candidate[action_keys_present[0]]
    else:
        raw_actions = None
    if not isinstance(raw_actions, list):
        raise ReplayFailure("candidate_invalid", "candidate actions must be a list")
    if not raw_actions:
        raise ReplayFailure("candidate_invalid", "candidate actions must be non-empty")
    normalized = [normalize_action(item, idx)
                  for idx, item in enumerate(raw_actions, 1)]
    validate_citations(candidate, raw_actions)
    return normalized, raw_actions, verified_hashes


# --------------------------------------------------------------------------
# Observation capture
# --------------------------------------------------------------------------
def extract_ui_lists(root) -> tuple[list[str], list[str], list[str]]:
    """Exact ordered UI lists: texts, resource-ids, content-descs.

    * texts: non-empty stripped exact text values (matches ``U.texts``).
    * resource_ids: non-empty exact resource-id attributes (untrimmed).
    * content_descs: non-empty stripped exact content-desc values (matches
      ``U.find_content_desc`` exact-match semantics).
    Duplicates and document order are preserved; empty values are omitted.
    """
    nodes = U.nodes(root)
    texts: list[str] = []
    resource_ids: list[str] = []
    content_descs: list[str] = []
    for node in nodes:
        text = (node.get("text") or "").strip()
        if text:
            texts.append(text)
        rid = node.get("resource-id") or ""
        if rid:
            resource_ids.append(rid)
        cd = (node.get("content-desc") or "").strip()
        if cd:
            content_descs.append(cd)
    return texts, resource_ids, content_descs


def observation_hash(activity: str, texts: list[str],
                     resource_ids: list[str], content_descs: list[str]) -> str:
    payload = {
        "activity": activity,
        "texts": texts,
        "resource_ids": resource_ids,
        "content_descs": content_descs,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def capture_observation(serial: str, after_action: int, phase: str,
                        now_fn=None) -> tuple[dict, Any]:
    try:
        activity = U.foreground_activity(serial)
        root = U.dump(serial)
        if root is None:
            raise RuntimeError("U.dump returned None")
        texts, resource_ids, content_descs = extract_ui_lists(root)
    except ReplayFailure:
        raise
    except Exception as exc:
        raise ReplayFailure("observation_failed",
                            "failed to capture UI observation: %s" % _error_text(exc))
    if not isinstance(activity, str):
        activity = "" if activity is None else str(activity)
    obs = {
        "after_action": int(after_action),
        "phase": phase,
        "timestamp_utc": _now(now_fn),
        "activity": activity,
        "texts": texts,
        "resource_ids": resource_ids,
        "content_descs": content_descs,
        "observation_sha256": observation_hash(
            activity, texts, resource_ids, content_descs),
    }
    return obs, root


def settle_config(environ: dict) -> tuple[int, float]:
    try:
        polls = int(environ.get("ME_GENERATED_SETTLE_POLLS",
                                DEFAULT_SETTLE_POLLS))
    except (TypeError, ValueError):
        polls = DEFAULT_SETTLE_POLLS
    polls = max(1, min(MAX_SETTLE_POLLS, polls))
    try:
        interval = float(environ.get("ME_GENERATED_SETTLE_INTERVAL",
                                     DEFAULT_SETTLE_INTERVAL))
    except (TypeError, ValueError):
        interval = DEFAULT_SETTLE_INTERVAL
    if not math.isfinite(interval):
        interval = DEFAULT_SETTLE_INTERVAL
    interval = max(0.0, min(MAX_SETTLE_INTERVAL, interval))
    return polls, interval


def capture_settled(serial: str, after_action: int, environ: dict,
                    sleep_fn, now_fn=None) -> tuple[dict, Any]:
    """Bounded deterministic UI settle poll.

    Re-captures the full observation until two consecutive hashes match or the
    fixed poll cap is reached.  Only ``polls - 1`` sleeps of ``interval`` are
    possible; both are clamped (default 4 polls / 0.4 s).
    """
    polls, interval = settle_config(environ)
    previous_hash = None
    last_obs = None
    last_root = None
    attempts = 0
    for attempt in range(polls):
        obs, root = capture_observation(serial, after_action, "post_action",
                                        now_fn=now_fn)
        attempts += 1
        last_obs, last_root = obs, root
        if previous_hash is not None and obs["observation_sha256"] == previous_hash:
            break
        previous_hash = obs["observation_sha256"]
        if attempt + 1 < polls:
            sleep_fn(interval)
    last_obs["settle_polls"] = attempts
    return last_obs, last_root


# --------------------------------------------------------------------------
# Ledger / replay execution
# --------------------------------------------------------------------------
def base_ledger(task_path: pathlib.Path, noop: bool, now_fn=None) -> dict:
    return {
        "schema": LEDGER_SCHEMA,
        "runner": RUNNER_NAME,
        "mode": "noop" if noop else "replay",
        "noop": bool(noop),
        "task_id": None,
        "app": None,
        "task_path": str(task_path),
        "candidate_path": None,
        "candidate_sha256": None,
        "public_hashes_verified": {},
        "started_utc": _now(now_fn),
        "ended_utc": None,
        "actions": [],
        "actions_total": 0,
        "actions_attempted": 0,
        "actions_executed": 0,
        "steps": 0,
        "observations": [],
        "action_outcomes": [],
        "run_complete": False,
        "error_class": None,
        "error_message": None,
        # Structural-zero online model accounting, by construction.
        "api_calls": 0,
        "model_call_count": 0,
        "model_call_seconds": 0.0,
        "duration_missing_count": 0,
        "model_call_accounting": MODEL_ACCOUNTING_STRUCTURAL_ZERO,
        "model_call_timing_version": 1,
        "calls": [],
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "uncached_tokens": 0,
        "usage_missing": False,
        "totals_lower_bound": False,
        "model_call_timing_complete": True,
        "model_call_timing_lower_bound": False,
        "model_call_structural_zero": True,
    }


def _record_failure(ledger: dict, error_class: str, message: str) -> None:
    if ledger.get("error_class") is None:
        ledger["error_class"] = error_class
        ledger["error_message"] = message


def run_replay(task_path: pathlib.Path, serial: str,
               generated_dir: str | None = None,
               noop: bool = False,
               environ: dict | None = None,
               sleep_fn=None,
               now_fn=None) -> tuple[dict, int]:
    """Run one generated replay and return ``(ledger, exit_code)``.

    All failures are captured in the returned ledger; the caller writes the
    ledger to ``traj.json`` regardless of outcome.
    """
    env = os.environ if environ is None else environ
    sleep_fn = time.sleep if sleep_fn is None else sleep_fn
    task_path = pathlib.Path(task_path)
    ledger = base_ledger(task_path, noop, now_fn=now_fn)

    try:
        task = load_task(task_path)
        ledger["task_id"] = task["id"]
        ledger["app"] = task["app"]

        candidate_path = locate_candidate(generated_dir, task["id"])
        ledger["candidate_path"] = str(candidate_path)
        try:
            raw_bytes = candidate_path.read_bytes()
        except Exception as exc:
            raise ReplayFailure("candidate_invalid",
                                "candidate unreadable: %s" % _error_text(exc))
        ledger["candidate_sha256"] = sha256_bytes(raw_bytes)
        try:
            candidate = json.loads(raw_bytes.decode("utf-8"))
        except Exception as exc:
            raise ReplayFailure("candidate_invalid",
                                "candidate is not valid UTF-8 JSON: %s"
                                % _error_text(exc))

        actions, _raw_actions, verified_hashes = validate_candidate(
            candidate, task, task_path)
        ledger["actions"] = actions
        ledger["actions_total"] = len(actions)
        ledger["public_hashes_verified"] = verified_hashes

        initial_obs, _initial_root = capture_observation(
            serial, 0, "initial", now_fn=now_fn)
        initial_obs["index"] = 0
        ledger["observations"].append(initial_obs)

        if noop:
            ledger["run_complete"] = True
            return ledger, 0

        for index, action in enumerate(actions, 1):
            outcome = {
                "action_index": index,
                "action": action,
                "started_utc": _now(now_fn),
                "finished_utc": None,
                "executed": False,
                "status": "error",
                "error": None,
            }
            ledger["actions_attempted"] = index
            ledger["action_outcomes"].append(outcome)

            try:
                selector_root = U.dump(serial)
                if selector_root is None:
                    raise RuntimeError("U.dump returned None")
            except Exception as exc:
                outcome["status"] = "error"
                outcome["error"] = "selector dump failed: " + _error_text(exc)
                outcome["finished_utc"] = _now(now_fn)
                _record_failure(ledger, "dump_failed",
                                "action %d selector dump failed: %s"
                                % (index, _error_text(exc)))
                break

            toggle = {
                "tap_text": U.tap_text,
                "tap_id": U.tap_id_suffix,
                "tap_cd": U.tap_content_desc,
            }[action["type"]]
            try:
                result = toggle(serial, selector_root, action["value"])
            except Exception as exc:
                outcome["status"] = "error"
                outcome["error"] = "tap raised: " + _error_text(exc)
                outcome["finished_utc"] = _now(now_fn)
                _record_failure(ledger, "action_error",
                                "action %d (%s) raised: %s"
                                % (index, action["type"], _error_text(exc)))
                break

            if result is False:
                outcome["status"] = "not_found"
                outcome["error"] = ("%s selector not found exactly in current dump"
                                    % action["type"])
                outcome["finished_utc"] = _now(now_fn)
                _record_failure(
                    ledger, "action_not_found",
                    "action %d (%s) selector not found: %r"
                    % (index, action["type"], action["value"]))
                break
            if result is not True:
                outcome["status"] = "error"
                outcome["error"] = ("unexpected U.%s return value: %r"
                                    % ({"tap_text": "tap_text",
                                        "tap_id": "tap_id_suffix",
                                        "tap_cd": "tap_content_desc"}[action["type"]],
                                       result))
                outcome["finished_utc"] = _now(now_fn)
                _record_failure(ledger, "action_error",
                                "action %d returned non-boolean selector result %r"
                                % (index, result))
                break

            outcome["executed"] = True
            ledger["actions_executed"] = index
            try:
                post_obs, _post_root = capture_settled(
                    serial, index, env, sleep_fn, now_fn=now_fn)
            except ReplayFailure as exc:
                outcome["status"] = "observation_failed"
                outcome["error"] = exc.message
                outcome["finished_utc"] = _now(now_fn)
                _record_failure(ledger, exc.error_class, exc.message)
                break
            except Exception as exc:
                outcome["status"] = "observation_failed"
                outcome["error"] = _error_text(exc)
                outcome["finished_utc"] = _now(now_fn)
                _record_failure(ledger, "observation_failed",
                                "action %d post observation failed: %s"
                                % (index, _error_text(exc)))
                break

            outcome["status"] = "ok"
            outcome["finished_utc"] = _now(now_fn)
            post_obs["index"] = len(ledger["observations"])
            post_obs["action_outcome_status"] = "ok"
            outcome["observation_index"] = post_obs["index"]
            outcome["observation_sha256"] = post_obs["observation_sha256"]
            ledger["observations"].append(post_obs)

        ledger["steps"] = ledger["actions_executed"]
        if (ledger["error_class"] is None
                and ledger["actions_executed"] == ledger["actions_total"]):
            ledger["run_complete"] = True
            return ledger, 0
        return ledger, 1

    except ReplayFailure as exc:
        _record_failure(ledger, exc.error_class, exc.message)
        ledger["steps"] = ledger["actions_executed"]
        return ledger, 1
    except Exception as exc:
        _record_failure(ledger, "internal_error", _error_text(exc))
        ledger["steps"] = ledger["actions_executed"]
        return ledger, 1
    finally:
        ledger["ended_utc"] = _now(now_fn)
        ledger["steps"] = int(ledger["actions_executed"])
        # Structural-zero model accounting is invariant even on failure.
        ledger["api_calls"] = 0
        ledger["model_call_count"] = 0
        ledger["model_call_seconds"] = 0.0
        ledger["duration_missing_count"] = 0
        ledger["model_call_accounting"] = MODEL_ACCOUNTING_STRUCTURAL_ZERO
        ledger["calls"] = []
        ledger["prompt_tokens"] = 0
        ledger["completion_tokens"] = 0
        ledger["uncached_tokens"] = 0
        ledger["usage_missing"] = False
        ledger["totals_lower_bound"] = False


def atomic_write_json(path: pathlib.Path, payload: dict) -> None:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(payload, ensure_ascii=False, indent=2,
                         allow_nan=False) + "\n"
    tmp_path = path.with_name(
        ".%s.%d.%d.tmp" % (path.name, os.getpid(), time.time_ns()))
    try:
        with tmp_path.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Deterministic replay of frozen Kimi generated tap actions.")
    parser.add_argument("--task", required=True,
                        help="path to the task.json supplied by track_a_gha")
    parser.add_argument("--serial",
                        default=os.environ.get("SERIAL", "emulator-5554"),
                        help="adb serial")
    args = parser.parse_args(argv)

    task_path = pathlib.Path(args.task)
    generated_dir = os.environ.get("ME_GENERATED_DIR")
    noop = _is_truthy_env(os.environ.get("ME_GENERATED_NOOP", ""))
    ledger, code = run_replay(
        task_path, args.serial, generated_dir=generated_dir, noop=noop,
        environ=os.environ)
    traj_path = task_path.parent / "traj.json"
    try:
        atomic_write_json(traj_path, ledger)
    except Exception as exc:
        print("GENERATED_REPLAY traj_write_error %s" % _error_text(exc),
              file=sys.stderr, flush=True)
        return 2
    # Deliberately no self-reported verdict/success; the original hidden
    # oracle and offline traversal grader remain the only evaluators.
    print("GENERATED_REPLAY task=%s mode=%s steps=%s run_complete=%s error=%s"
          % (ledger.get("task_id"), ledger.get("mode"), ledger.get("steps"),
             ledger.get("run_complete"), ledger.get("error_class")),
          flush=True)
    return int(code)


if __name__ == "__main__":
    sys.exit(main())
