#!/usr/bin/env python3
"""Strict per-record and per-meta validators for clean-crawl-map runs.

Preserves all ledger/token/stage accounting checks of ci/validate_track_a_run.py,
and additionally enforces the clean-map protocol:
  - ME_MAP_GATE == "off" and map_sha256 equals the clean crawl map SHA-256
  - map stage gate_used is False and terminal_arrival is False on every task
  - zero early stopping: ours/a3_map_raw/a5_map_prompt always run map + text stages
"""
TOKEN_FIELDS = ("prompt_tokens", "uncached_tokens", "completion_tokens")

EXPECTED_RUNNER = {
    "ours": "hybrid",
    "a3_map_raw": "hybrid",
    "a4_no_fallback": "map_runner.py",
    "a5_map_prompt": "hybrid",
}


def expected_stage_shapes(method: str):
    if method in ("ours", "a3_map_raw", "a5_map_prompt"):
        return {("map_runner.py", "agent_text.py")}
    return {(EXPECTED_RUNNER[method],)}


def method_env(method: str):
    common = {
        "ME_CACHE": "1", "ME_THINKING": "off",
        "ME_MAP_GATE": "off", "ME_MAP_FINALIZE": "on",
        "ME_MAP_EDGE_PREFIX": "auto",
        "ME_NO_PROGRESS": "1", "ME_FALLBACK_RESET": "0", "ME_STEP_CAP": "20",
    }
    if method == "a3_map_raw":
        return {**common, "ME_TEXT_COMPACT": "0", "ME_ACTION_GROUND": "on",
                "ME_MAP_HANDOFF": "off", "ME_MAP_PROMPT_ONLY": "0"}
    if method == "a5_map_prompt":
        return {**common, "ME_TEXT_COMPACT": "1", "ME_ACTION_GROUND": "off",
                "ME_MAP_HANDOFF": "on", "ME_MAP_PROMPT_ONLY": "1"}
    if method == "a4_no_fallback":
        return {**common, "ME_TEXT_COMPACT": "1", "ME_ACTION_GROUND": "on",
                "ME_MAP_HANDOFF": "off", "ME_MAP_PROMPT_ONLY": "0"}
    return {**common, "ME_TEXT_COMPACT": "1", "ME_ACTION_GROUND": "on",
            "ME_MAP_HANDOFF": "off", "ME_MAP_PROMPT_ONLY": "0"}


def nonnegative_int(value) -> bool:
    return type(value) is int and value >= 0


def validate_meta(meta, app, model, method, task_set, expected_manifest_sha,
                  clean_map_sha, bench_sha, expected_task_order):
    errors = []
    env = meta.get("env", {})
    if meta.get("app") != app:
        errors.append(f"run metadata app mismatch: {app}")
    if meta.get("bench_commit") != bench_sha:
        errors.append(f"benchmark SHA mismatch: {app}: {meta.get('bench_commit')}")
    if env.get("ME_MODEL") != model:
        errors.append(f"model mismatch: {app}")
    if env.get("ME_TASK_SET") != task_set or meta.get("task_set") != task_set:
        errors.append(f"task-set mismatch: {app}")
    if meta.get("task_set_sha256") != expected_manifest_sha:
        errors.append(f"task-set manifest SHA mismatch: {app}")
    if meta.get("task_order") != expected_task_order:
        errors.append(f"task-order mismatch: {app}")
    if env.get("RUNNER") != EXPECTED_RUNNER[method]:
        errors.append(f"runner mismatch: {app}")
    expected_env = method_env(method)
    if env.get("ME_T3A_MODE") and env.get("ME_T3A_MODE") != "official":
        errors.append("ME_T3A_MODE mismatch")
    for key, value in expected_env.items():
        if env.get(key) != value:
            errors.append(f"{key} mismatch: {app}: expected {value}, got {env.get(key)}")
    if not env.get("ME_MAP", "").endswith("clean_crawl_map.json"):
        errors.append(f"unexpected ME_MAP path: {app}: {env.get('ME_MAP')}")
    if meta.get("map_sha256") != clean_map_sha:
        errors.append(f"clean map SHA mismatch: {app}: {meta.get('map_sha256')}")
    return errors


def validate_record(record, task_id, method):
    """Validate one raw or packaged per-task record. Returns list of error strings."""
    errors = []
    if record.get("task") != task_id:
        errors.append(f"task field mismatch: {task_id}")
    if record.get("status") not in ("ok", "failed"):
        errors.append(f"non-terminal or invalid record status: {task_id}: {record.get('status')}")
    if record.get("missing_ledger") or record.get("infrastructure_error") or record.get("infrastructure_errors"):
        errors.append(f"missing ledger or infrastructure error: {task_id}")
    if type(record.get("success")) is not bool or type(record.get("reached")) is not bool:
        errors.append(f"success/reached must be explicit booleans: {task_id}")
    else:
        if (record["success"] is True) != (record.get("status") == "ok"):
            errors.append(f"status/success mismatch: {task_id}")
        expected_reached = (record.get("activity_ok") is True and record.get("anchor_ok") is True)
        expected_success = (expected_reached and record.get("verify_ok") is True)
        if record["reached"] is not expected_reached or record["success"] is not expected_success:
            errors.append(f"strict-success evidence mismatch: {task_id}")

    tokens = record.get("tokens")
    record_tokens_valid = isinstance(tokens, dict) and all(nonnegative_int(tokens.get(k)) for k in TOKEN_FIELDS)
    if not record_tokens_valid:
        errors.append(f"missing or invalid record token fields: {task_id}")
    elif tokens["prompt_tokens"] <= 0 or tokens["uncached_tokens"] > tokens["prompt_tokens"]:
        errors.append(f"invalid record prompt/uncached relationship: {task_id}")

    stages = record.get("stage_ledgers")
    if not isinstance(stages, list):
        errors.append(f"missing stage ledger list: {task_id}")
        return errors
    runners = tuple(stage.get("runner") for stage in stages if isinstance(stage, dict))
    if runners not in expected_stage_shapes(method):
        errors.append(f"unexpected stage structure for {method}: {task_id}: {runners}")

    stage_totals = {field: 0 for field in TOKEN_FIELDS}
    stage_tokens_valid = bool(stages)
    for stage in stages:
        if not isinstance(stage, dict) or stage.get("missing") or stage.get("timeout"):
            errors.append(f"missing/timed-out stage: {task_id}")
            stage_tokens_valid = False
            continue
        ledger = stage.get("ledger")
        if not isinstance(ledger, dict):
            errors.append(f"missing stage ledger payload: {task_id}")
            stage_tokens_valid = False
            continue
        if ledger.get("usage_missing"):
            errors.append(f"stage usage_missing: {task_id}: {stage.get('runner')}")
            stage_tokens_valid = False
        if not nonnegative_int(ledger.get("api_calls")) or ledger["api_calls"] < 1:
            errors.append(f"model stage has no valid recorded API call: {task_id}: {stage.get('runner')}")
            stage_tokens_valid = False
        for field in TOKEN_FIELDS:
            value = ledger.get(field)
            if not nonnegative_int(value):
                errors.append(f"missing/invalid stage token field {field}: {task_id}")
                stage_tokens_valid = False
            else:
                stage_totals[field] += value
        if "calls" in ledger:
            call_records = ledger.get("calls")
            if not isinstance(call_records, list) or len(call_records) != ledger.get("api_calls"):
                errors.append(f"call count does not match per-call records: {task_id}")
                stage_tokens_valid = False
            else:
                call_totals = {field: 0 for field in TOKEN_FIELDS}
                for call in call_records:
                    if not isinstance(call, dict) or call.get("usage_missing"):
                        errors.append(f"missing per-call usage: {task_id}")
                        stage_tokens_valid = False
                        continue
                    for field in TOKEN_FIELDS:
                        value = call.get(field)
                        if not nonnegative_int(value) or (field == "prompt_tokens" and value <= 0):
                            errors.append(f"invalid per-call {field}: {task_id}")
                            stage_tokens_valid = False
                        else:
                            call_totals[field] += value
                    if isinstance(call.get("uncached_tokens"), int) and isinstance(call.get("prompt_tokens"), int):
                        if call["uncached_tokens"] > call["prompt_tokens"]:
                            errors.append(f"per-call uncached exceeds prompt: {task_id}")
                            stage_tokens_valid = False
                if stage_tokens_valid and any(ledger.get(f) != call_totals[f] for f in TOKEN_FIELDS):
                    errors.append(f"per-call tokens do not equal stage totals: {task_id}")
                    stage_tokens_valid = False
        if isinstance(ledger.get("prompt_tokens"), int) and isinstance(ledger.get("uncached_tokens"), int):
            if ledger["prompt_tokens"] <= 0 or ledger["uncached_tokens"] > ledger["prompt_tokens"]:
                errors.append(f"invalid stage prompt/uncached relationship: {task_id}")
                stage_tokens_valid = False

        # Clean-map invariants on the map stage ledger itself
        if stage.get("runner") == "map_runner.py" and isinstance(ledger, dict):
            if ledger.get("map_gate") != "off":
                errors.append(f"map_gate not off: {task_id}: {ledger.get('map_gate')}")
            if ledger.get("gate_used") is not False:
                errors.append(f"map gate_used not false: {task_id}")
            if ledger.get("terminal_arrival") is not False:
                errors.append(f"map terminal_arrival not false: {task_id}")

    if not stage_tokens_valid:
        errors.append(f"stage token accounting invalid: {task_id}")
    elif record_tokens_valid and any(tokens[f] != stage_totals[f] for f in TOKEN_FIELDS):
        errors.append(f"record tokens do not equal stage-token sums: {task_id}")

    if method == "a5_map_prompt" and stages and isinstance(stages[0], dict):
        map_ledger = stages[0].get("ledger") or {}
        if type(map_ledger.get("steps")) is not int or map_ledger.get("steps") != 0:
            errors.append(f"A5 map steps are not zero: {task_id}")
        if map_ledger.get("executed_path") not in (None, []) or map_ledger.get("action_executed"):
            errors.append(f"A5 deterministic map action or executed path: {task_id}")
        if map_ledger.get("gate_used") is True:
            errors.append(f"A5 unexpectedly used map gate: {task_id}")
        early_no_plan = any(str(map_ledger.get("reason", "")).startswith(prefix)
                            for prefix in ("ground-failed", "no-bfs-path"))
        if map_ledger.get("prompt_only") is not True and not early_no_plan:
            errors.append(f"A5 missing prompt-only marker: {task_id}")
        if len(stages) > 1 and isinstance(stages[1], dict):
            text_ledger = stages[1].get("ledger") or {}
            handoff = text_ledger.get("map_handoff")
            if not isinstance(handoff, dict) or not handoff:
                errors.append(f"A5 text stage lacks public map handoff: {task_id}")
            elif map_ledger.get("prompt_only") is True:
                if handoff.get("prompt_only") is not True:
                    errors.append(f"A5 text handoff lacks prompt-only marker: {task_id}")
                expected_route = map_ledger.get("map_path")
                if handoff.get("route_truncated") is True and isinstance(expected_route, list):
                    expected_route = expected_route[:32]
                if handoff.get("map_path") != expected_route:
                    errors.append(f"A5 text handoff route mismatch: {task_id}")
    return errors


def package_record(raw, model, arm):
    t = raw["tokens"]
    tokens = {
        "prompt_tokens": t["prompt_tokens"],
        "cached_tokens": t["prompt_tokens"] - t["uncached_tokens"],
        "uncached_tokens": t["uncached_tokens"],
        "completion_tokens": t["completion_tokens"],
    }
    api_calls = sum(s["ledger"]["api_calls"] for s in raw["stage_ledgers"])
    usage = {"api_calls": api_calls, **tokens}
    stage_ledgers = []
    for s in raw["stage_ledgers"]:
        entry = {"runner": s["runner"]}
        if "ledger" in s:
            entry["ledger"] = s["ledger"]
        stage_ledgers.append(entry)
    return {
        "task_id": raw["task"], "task": raw["task"], "app": raw["app"],
        "model": model, "arm": arm, "instruction": "canonical",
        "status": "ok" if raw["success"] else "failed",
        "reached": raw["reached"], "activity_ok": raw["activity_ok"],
        "anchor_ok": raw["anchor_ok"], "verify_ok": raw["verify_ok"],
        "success": raw["success"], "runner_verdict": raw.get("verdict"),
        "missing_ledger": False, "tokens": tokens, "usage": usage,
        "stage_ledgers": stage_ledgers,
    }
