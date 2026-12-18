#!/usr/bin/env python3
"""Validate a full versioned Navigation120 run without altering task outcomes."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

EXPECTED_RUNNER = {
    "ours": "hybrid",
    "androidlab": "agent_androidlab_react.py",
    "t3a": "agent_t3a.py",
    "a1_text": "agent_text.py",
    "a2_compact": "agent_text.py",
    "a3_map_raw": "hybrid",
    "a4_no_fallback": "map_runner.py",
    "a5_map_prompt": "hybrid",
}
EXPECTED_APPS = {
    "aegis", "antennapod", "calendar", "feeder", "forecastie", "gallery", "markor",
    "newpipe", "nextcloudnews", "notes", "owncloud", "privacynotes", "transistor",
    "tusky", "uhabits", "vinyl",
}
TOKEN_FIELDS = ("prompt_tokens", "uncached_tokens", "completion_tokens")


def stage_shapes(method: str) -> set[tuple[str, ...]]:
    if method in ("ours", "a3_map_raw"):
        return {("map_runner.py",), ("map_runner.py", "agent_text.py")}
    if method == "a5_map_prompt":
        return {("map_runner.py", "agent_text.py")}
    return {(EXPECTED_RUNNER[method],)}


def method_env(method: str) -> dict[str, str]:
    common = {
        "ME_CACHE": "1", "ME_THINKING": "off",
        "ME_MAP_GATE": "strict", "ME_MAP_FINALIZE": "off",
        "ME_ACTION_GROUND": "off", "ME_MAP_EDGE_PREFIX": "off",
        "ME_NO_PROGRESS": "0", "ME_MAP_HANDOFF": "off", "ME_MAP_PROMPT_ONLY": "0",
    }
    if method in ("a1_text", "androidlab", "t3a"):
        return {**common, "ME_TEXT_COMPACT": "0"}
    if method == "a2_compact":
        return {**common, "ME_TEXT_COMPACT": "1"}
    if method == "a3_map_raw":
        return {**common, "ME_TEXT_COMPACT": "0", "ME_MAP_GATE": "cross_activity",
                "ME_MAP_FINALIZE": "on", "ME_ACTION_GROUND": "on",
                "ME_MAP_EDGE_PREFIX": "auto", "ME_NO_PROGRESS": "1"}
    if method == "a4_no_fallback":
        return {**common, "ME_TEXT_COMPACT": "1", "ME_MAP_GATE": "cross_activity",
                "ME_MAP_FINALIZE": "on", "ME_ACTION_GROUND": "on",
                "ME_MAP_EDGE_PREFIX": "auto", "ME_NO_PROGRESS": "1"}
    if method == "a5_map_prompt":
        return {**common, "ME_TEXT_COMPACT": "1", "ME_MAP_GATE": "cross_activity",
                "ME_MAP_FINALIZE": "on", "ME_MAP_EDGE_PREFIX": "auto",
                "ME_NO_PROGRESS": "1", "ME_MAP_HANDOFF": "on", "ME_MAP_PROMPT_ONLY": "1"}
    return {**common, "ME_TEXT_COMPACT": "1", "ME_MAP_GATE": "cross_activity",
            "ME_MAP_FINALIZE": "on", "ME_ACTION_GROUND": "on",
            "ME_MAP_EDGE_PREFIX": "auto", "ME_NO_PROGRESS": "1"}


def nonnegative_int(value) -> bool:
    return type(value) is int and value >= 0


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--selection", type=Path, required=True)
    parser.add_argument("--task-set", default="tasks_nav120", choices=["tasks_nav120", "tasks_nav120_en_v1"])
    parser.add_argument("--method", choices=sorted(EXPECTED_RUNNER), required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--bench-sha", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    errors: list[str] = []
    selection = json.loads(args.selection.read_text(encoding="utf-8"))
    expected = selection["task_ids"]
    expected_set = set(expected)
    if len(expected) != 120 or len(expected_set) != 120:
        errors.append("selection must contain exactly 120 unique task IDs")
    manifest_path = args.selection.parent / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_tasks = [task for tasks in manifest.get("apps", {}).values() for task in tasks]
    manifest_ids = [task.get("id") for task in manifest_tasks]
    manifest_by_id = {task.get("id"): task for task in manifest_tasks}
    if set(manifest.get("apps", {})) != EXPECTED_APPS:
        errors.append("manifest app keys do not match the expected 16-app matrix")
    for app, tasks in manifest.get("apps", {}).items():
        for task in tasks:
            if task.get("app") != app or not str(task.get("id", "")).startswith(app + "-"):
                errors.append(f"manifest task/app mismatch: {task.get('id')}")
    if manifest.get("total") != 120 or manifest_ids != expected:
        errors.append("manifest task IDs/order do not match the 120-task selection")
    apps = sorted({task.split("-", 1)[0] for task in expected})
    if len(apps) != 16 or set(apps) != EXPECTED_APPS:
        errors.append("selection does not cover the expected 16-app matrix")
    expected_manifest_sha256 = sha256(manifest_path)
    map_path = args.selection.parent.parent / "_map" / "source_map.json"
    expected_map_sha256 = sha256(map_path) if map_path.is_file() else None
    uses_map = args.method in ("ours", "a3_map_raw", "a4_no_fallback", "a5_map_prompt")
    if uses_map and expected_map_sha256 is None:
        errors.append("pinned source_map.json is unavailable for map SHA validation")

    expected_artifacts = {f"track_a-{app}" for app in apps}
    actual_artifacts = {path.name for path in args.root.glob("track_a-*") if path.is_dir()}
    for name in sorted(actual_artifacts - expected_artifacts):
        errors.append(f"unexpected artifact directory: {name}")

    records: dict[str, dict] = {}
    record_app: dict[str, str] = {}
    for app in apps:
        artifact = args.root / f"track_a-{app}"
        meta_path = artifact / "run_meta.json"
        if not artifact.is_dir():
            errors.append(f"missing artifact directory: track_a-{app}")
            continue
        if not meta_path.is_file():
            errors.append(f"missing run_meta.json: {app}")
            continue
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        env = meta.get("env", {})
        if meta.get("app") != app:
            errors.append(f"run metadata app mismatch: {app}")
        if meta.get("bench_commit") != args.bench_sha:
            errors.append(f"benchmark SHA mismatch: {app}")
        if env.get("ME_MODEL") != args.model:
            errors.append(f"model mismatch: {app}")
        if env.get("ME_TASK_SET") != args.task_set or meta.get("task_set") != args.task_set:
            errors.append(f"task-set mismatch: {app}")
        if meta.get("task_set_sha256") != expected_manifest_sha256:
            errors.append(f"task-set manifest SHA mismatch: {app}")
        expected_app_tasks = [task for task in expected if task.split("-", 1)[0] == app]
        if meta.get("task_order") != expected_app_tasks:
            errors.append(f"task-order mismatch: {app}")
        if env.get("RUNNER") != EXPECTED_RUNNER[args.method]:
            errors.append(f"runner mismatch: {app}")
        if env.get("ME_STEP_CAP") != "20" or env.get("ME_FALLBACK_RESET") != "0":
            errors.append(f"cap/reset mismatch: {app}")
        expected_env = method_env(args.method)
        if args.method == "t3a":
            expected_env["ME_T3A_MODE"] = "official"
        for key, value in expected_env.items():
            if env.get(key) != value:
                errors.append(f"{key} mismatch: {app}")
        if uses_map:
            if env.get("ME_MAP", ""):
                errors.append(f"unexpected external map path: {app}")
            if meta.get("map_sha256") != expected_map_sha256:
                errors.append(f"map SHA mismatch: {app}")

        for path in artifact.glob("*.json"):
            if path.name == "run_meta.json" or path.name.endswith(".summary.json"):
                continue
            record = json.loads(path.read_text(encoding="utf-8"))
            task = record.get("task")
            if task not in expected_set or task in records:
                errors.append(f"unexpected or duplicate task record: {path.name}")
                continue
            if task.split("-", 1)[0] != app or record.get("app") != app:
                errors.append(f"task/app mismatch: {path.name}")
                continue
            records[task] = record
            record_app[task] = app

    missing = expected_set - set(records)
    extra = set(records) - expected_set
    if missing:
        errors.append(f"missing {len(missing)} task records")
    if extra:
        errors.append(f"unexpected {len(extra)} task records")
    if len(records) != 120:
        errors.append(f"task count mismatch: {len(records)}")

    token_complete = len(records) == len(expected)
    calls_complete = len(records) == len(expected)
    for task, record in records.items():
        if record.get("status") not in ("ok", "failed"):
            errors.append(f"non-terminal or invalid record status: {task}: {record.get('status')}")
        if record.get("missing_ledger") or record.get("infrastructure_error") or record.get("infrastructure_errors"):
            errors.append(f"missing ledger or infrastructure error: {task}")
        if type(record.get("success")) is not bool or type(record.get("reached")) is not bool:
            errors.append(f"success/reached must be explicit booleans: {task}")
        else:
            if (record["success"] is True) != (record.get("status") == "ok"):
                errors.append(f"status/success mismatch: {task}")
            if record["success"] is True and (
                    record["reached"] is not True or record.get("activity_ok") is not True
                    or record.get("anchor_ok") is not True or record.get("verify_ok") is not True):
                errors.append(f"strict-success evidence mismatch: {task}")

        tokens = record.get("tokens")
        record_tokens_valid = isinstance(tokens, dict) and all(nonnegative_int(tokens.get(k)) for k in TOKEN_FIELDS)
        if not record_tokens_valid:
            errors.append(f"missing or invalid record token fields: {task}")
            token_complete = False
        elif tokens["prompt_tokens"] <= 0 or tokens["uncached_tokens"] > tokens["prompt_tokens"]:
            errors.append(f"invalid record prompt/uncached relationship: {task}")
            token_complete = False

        stages = record.get("stage_ledgers")
        if not isinstance(stages, list):
            errors.append(f"missing stage ledger list: {task}")
            token_complete = calls_complete = False
            continue
        runners = tuple(stage.get("runner") for stage in stages if isinstance(stage, dict))
        if runners not in stage_shapes(args.method):
            errors.append(f"unexpected stage structure for {args.method}: {task}: {runners}")
            token_complete = calls_complete = False
        if args.method in ("ours", "a3_map_raw") and runners == ("map_runner.py",):
            map_ledger = stages[0].get("ledger") or {}
            public_task = manifest_by_id[task]
            easy_navigation = public_task.get("category") == "navigation" and public_task.get("difficulty") == "easy"
            if map_ledger.get("terminal_arrival") is not True and not (
                    map_ledger.get("gate_used") is True and easy_navigation):
                errors.append(f"unauthorized map-only early exit: {task}")
        stage_totals = {field: 0 for field in TOKEN_FIELDS}
        stage_tokens_valid = bool(stages)
        stage_calls_valid = bool(stages)
        for stage in stages:
            if not isinstance(stage, dict) or stage.get("missing") or stage.get("timeout"):
                errors.append(f"missing/timed-out stage: {task}")
                stage_tokens_valid = stage_calls_valid = False
                continue
            ledger = stage.get("ledger")
            if not isinstance(ledger, dict):
                errors.append(f"missing stage ledger payload: {task}")
                stage_tokens_valid = stage_calls_valid = False
                continue
            if ledger.get("usage_missing"):
                errors.append(f"stage usage_missing: {task}: {stage.get('runner')}")
                stage_tokens_valid = stage_calls_valid = False
            if not nonnegative_int(ledger.get("api_calls")) or ledger["api_calls"] < 1:
                errors.append(f"model stage has no valid recorded API call: {task}: {stage.get('runner')}")
                stage_calls_valid = False
            for field in TOKEN_FIELDS:
                value = ledger.get(field)
                if not nonnegative_int(value):
                    errors.append(f"missing/invalid stage token field {field}: {task}: {stage.get('runner')}")
                    stage_tokens_valid = False
                else:
                    stage_totals[field] += value
            if "calls" in ledger:
                call_records = ledger.get("calls")
                if not isinstance(call_records, list) or len(call_records) != ledger.get("api_calls"):
                    errors.append(f"call count does not match per-call records: {task}: {stage.get('runner')}")
                    stage_tokens_valid = stage_calls_valid = False
                else:
                    call_totals = {field: 0 for field in TOKEN_FIELDS}
                    for call in call_records:
                        if not isinstance(call, dict) or call.get("usage_missing"):
                            errors.append(f"missing per-call usage: {task}: {stage.get('runner')}")
                            stage_tokens_valid = stage_calls_valid = False
                            continue
                        for field in TOKEN_FIELDS:
                            value = call.get(field)
                            if not nonnegative_int(value) or (field == "prompt_tokens" and value <= 0):
                                errors.append(f"invalid per-call {field}: {task}: {stage.get('runner')}")
                                stage_tokens_valid = False
                            else:
                                call_totals[field] += value
                        if nonnegative_int(call.get("uncached_tokens")) and nonnegative_int(call.get("prompt_tokens")):
                            if call["uncached_tokens"] > call["prompt_tokens"]:
                                errors.append(f"per-call uncached exceeds prompt: {task}: {stage.get('runner')}")
                                stage_tokens_valid = False
                    if all(nonnegative_int(ledger.get(field)) for field in TOKEN_FIELDS) and any(
                            call_totals[field] != ledger[field] for field in TOKEN_FIELDS):
                        errors.append(f"per-call tokens do not equal stage totals: {task}: {stage.get('runner')}")
                        stage_tokens_valid = False
            if nonnegative_int(ledger.get("prompt_tokens")) and nonnegative_int(ledger.get("uncached_tokens")):
                if ledger["prompt_tokens"] <= 0 or ledger["uncached_tokens"] > ledger["prompt_tokens"]:
                    errors.append(f"invalid stage prompt/uncached relationship: {task}: {stage.get('runner')}")
                    stage_tokens_valid = False
        if not stage_tokens_valid:
            token_complete = False
        elif record_tokens_valid and any(tokens[field] != stage_totals[field] for field in TOKEN_FIELDS):
            errors.append(f"record tokens do not equal stage-token sums: {task}: {tokens} != {stage_totals}")
            token_complete = False
        if not stage_calls_valid:
            calls_complete = False

        if args.method == "a5_map_prompt" and stages and isinstance(stages[0], dict):
            map_ledger = stages[0].get("ledger") or {}
            if type(map_ledger.get("steps")) is not int or map_ledger.get("steps") != 0:
                errors.append(f"A5 map steps are not zero: {task}")
            if map_ledger.get("executed_path") not in (None, []) or map_ledger.get("action_executed"):
                errors.append(f"A5 deterministic map action or executed path: {task}")
            if map_ledger.get("gate_used") is True:
                errors.append(f"A5 unexpectedly used map gate: {task}")
            early_no_plan = any(str(map_ledger.get("reason", "")).startswith(prefix)
                                for prefix in ("ground-failed", "no-bfs-path"))
            if map_ledger.get("prompt_only") is not True and not early_no_plan:
                errors.append(f"A5 missing prompt-only marker: {task}")
            if len(stages) > 1 and isinstance(stages[1], dict):
                text_ledger = stages[1].get("ledger") or {}
                handoff = text_ledger.get("map_handoff")
                if not isinstance(handoff, dict) or not handoff:
                    errors.append(f"A5 text stage lacks public map handoff: {task}")
                elif map_ledger.get("prompt_only") is True:
                    if handoff.get("prompt_only") is not True:
                        errors.append(f"A5 text handoff lacks prompt-only marker: {task}")
                    expected_route = map_ledger.get("map_path")
                    if handoff.get("route_truncated") is True and isinstance(expected_route, list):
                        expected_route = expected_route[:32]
                    if handoff.get("map_path") != expected_route:
                        errors.append(f"A5 text handoff route mismatch: {task}")

    if not token_complete:
        errors.append("aggregate token accounting is incomplete")
    if not calls_complete:
        errors.append("aggregate API-call accounting is incomplete")

    def total(field: str):
        if not token_complete:
            return None
        return sum(record["tokens"][field] for record in records.values())

    uncached_tokens = total("uncached_tokens")
    prompt_tokens = total("prompt_tokens")
    completion_tokens = total("completion_tokens")
    cached_tokens = None if prompt_tokens is None else prompt_tokens - uncached_tokens
    calls = None
    if calls_complete:
        calls = sum(stage["ledger"]["api_calls"] for record in records.values() for stage in record["stage_ledgers"])
    strict_pass = sum(record.get("success") is True for record in records.values())
    files = [{"path": path.relative_to(args.root).as_posix(), "sha256": sha256(path)}
             for path in sorted(p for p in args.root.rglob("*") if p.is_file())]
    result = {
        "validation": "valid" if not errors else "invalid_incomplete",
        "run_id": args.run_id, "method": args.method, "model": args.model,
        "bench_sha": args.bench_sha, "task_set": args.task_set,
        "task_set_manifest_sha256": expected_manifest_sha256,
        "map_sha256": expected_map_sha256 if uses_map else None,
        "n": len(records), "task_denominator": len(expected), "missing_tasks": sorted(missing),
        "strict_pass": strict_pass, "success_rate": strict_pass / len(expected),
        "reached": sum(record.get("reached") is True for record in records.values()),
        "uncached_tokens": uncached_tokens, "cached_tokens": cached_tokens,
        "completion_tokens": completion_tokens, "api_calls": calls,
        "errors": errors, "files": files,
    }
    args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({key: value for key, value in result.items() if key != "files"}, ensure_ascii=False))
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
