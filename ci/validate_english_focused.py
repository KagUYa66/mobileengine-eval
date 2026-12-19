#!/usr/bin/env python3
"""Validate one focused English v2 task rerun; never merge it into a full run."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

RUNNER = {"t3a": "agent_t3a.py", "a2_compact": "agent_text.py"}
FIELDS = ("prompt_tokens", "uncached_tokens", "completion_tokens")


def valid_int(value, positive=False):
    return type(value) is int and (value > 0 if positive else value >= 0)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--selection", type=Path, required=True)
    p.add_argument("--task", required=True)
    p.add_argument("--method", choices=sorted(RUNNER), required=True)
    p.add_argument("--model", required=True)
    p.add_argument("--bench-sha", required=True)
    p.add_argument("--run-id", required=True)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    selection = json.loads(args.selection.read_text(encoding="utf-8"))
    if args.task not in selection["task_ids"]:
        raise SystemExit("focused task is not in the frozen v2 selection")
    app = args.task.split("-", 1)[0]
    expected_manifest = hashlib.sha256((args.selection.parent / "manifest.json").read_bytes()).hexdigest()
    artifact = args.root / f"track_a-{app}"
    errors = []
    record = {}
    if sorted(path.name for path in args.root.glob("track_a-*") if path.is_dir()) != [f"track_a-{app}"]:
        errors.append("unexpected or missing app artifact directories")
    meta_path = artifact / "run_meta.json"
    record_path = artifact / f"{args.task}.json"
    if not meta_path.is_file() or not record_path.is_file():
        errors.append("missing run metadata or task record")
    else:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        env = meta.get("env", {})
        record = json.loads(record_path.read_text(encoding="utf-8"))
        checks = {
            "benchmark SHA": meta.get("bench_commit") == args.bench_sha,
            "app metadata": meta.get("app") == app,
            "task set metadata": meta.get("task_set") == "tasks_nav120_en_v2" and env.get("ME_TASK_SET") == "tasks_nav120_en_v2",
            "manifest SHA": meta.get("task_set_sha256") == expected_manifest,
            "focused task order": meta.get("task_order") == [args.task],
            "model": env.get("ME_MODEL") == args.model,
            "runner": env.get("RUNNER") == RUNNER[args.method],
            "cap/reset": env.get("ME_STEP_CAP") == "20" and env.get("ME_FALLBACK_RESET") == "0",
            "cache/thinking": env.get("ME_CACHE") == "1" and env.get("ME_THINKING") == "off",
            "map gate/finalize": env.get("ME_MAP_GATE") == "strict" and env.get("ME_MAP_FINALIZE") == "off",
            "map options": env.get("ME_ACTION_GROUND") == "off" and env.get("ME_MAP_EDGE_PREFIX") == "off" and env.get("ME_MAP_HANDOFF") == "off" and env.get("ME_MAP_PROMPT_ONLY") == "0",
            "record task/app": record.get("task") == args.task and record.get("app") == app,
            "terminal status": record.get("status") in ("ok", "failed"),
            "boolean outcomes": type(record.get("success")) is bool and type(record.get("reached")) is bool,
            "no missing/infrastructure flags": not record.get("missing_ledger") and not record.get("infrastructure_error") and not record.get("infrastructure_errors"),
        }
        checks["compact setting"] = env.get("ME_TEXT_COMPACT") == ("0" if args.method == "t3a" else "1")
        if args.method == "t3a":
            checks["T3A official mode"] = env.get("ME_T3A_MODE") == "official"
        for name, ok in checks.items():
            if not ok:
                errors.append(f"failed check: {name}")
        if type(record.get("success")) is bool:
            if (record["success"] is True) != (record.get("status") == "ok"):
                errors.append("status/success mismatch")
            if record["success"] is True and not all(record.get(k) is True for k in ("reached", "activity_ok", "anchor_ok", "verify_ok")):
                errors.append("strict-success evidence mismatch")
        stages = record.get("stage_ledgers")
        tokens = record.get("tokens")
        if not isinstance(stages, list) or len(stages) != 1 or stages[0].get("runner") != RUNNER[args.method]:
            errors.append("unexpected focused stage structure")
            stages = []
        if not isinstance(tokens, dict) or not all(valid_int(tokens.get(k)) for k in FIELDS):
            errors.append("missing/invalid record token ledger")
        for stage in stages:
            ledger = stage.get("ledger")
            if stage.get("missing") or stage.get("timeout") or not isinstance(ledger, dict):
                errors.append("missing/timed-out stage ledger")
                continue
            if ledger.get("usage_missing") or not valid_int(ledger.get("api_calls"), positive=True):
                errors.append("missing usage or no completed model call")
            if not all(valid_int(ledger.get(k)) for k in FIELDS) or not valid_int(ledger.get("prompt_tokens"), positive=True):
                errors.append("invalid stage token fields")
            elif ledger["uncached_tokens"] > ledger["prompt_tokens"]:
                errors.append("uncached exceeds prompt")
            calls = ledger.get("calls")
            if not isinstance(calls, list) or len(calls) != ledger.get("api_calls"):
                errors.append("per-call count mismatch")
            else:
                for call in calls:
                    if not isinstance(call, dict) or call.get("usage_missing") or not all(valid_int(call.get(k)) for k in FIELDS) or not valid_int(call.get("prompt_tokens"), positive=True):
                        errors.append("invalid per-call usage")
                if all(valid_int(call.get(k)) for call in calls for k in FIELDS) and isinstance(tokens, dict):
                    for field in FIELDS:
                        if sum(call[field] for call in calls) != ledger.get(field):
                            errors.append(f"per-call/stage mismatch: {field}")
                        if valid_int(tokens.get(field)) and tokens[field] != ledger.get(field):
                            errors.append(f"record/stage mismatch: {field}")
    result = {
        "validation": "valid" if not errors else "invalid_incomplete",
        "scope": "focused_task_repair_not_a_full_run",
        "run_id": args.run_id, "task": args.task, "method": args.method, "model": args.model,
        "bench_sha": args.bench_sha, "task_set": "tasks_nav120_en_v2",
        "task_set_manifest_sha256": expected_manifest,
        "n": 1 if record else 0, "success": record.get("success"),
        "reached": record.get("reached"),
        "uncached_tokens": (record.get("tokens") or {}).get("uncached_tokens") if not errors else None,
        "cached_tokens": ((record["tokens"]["prompt_tokens"] - record["tokens"]["uncached_tokens"])
                          if not errors and isinstance(record.get("tokens"), dict) else None),
        "completion_tokens": (record.get("tokens") or {}).get("completion_tokens") if not errors else None,
        "api_calls": (record.get("stage_ledgers") or [{}])[0].get("ledger", {}).get("api_calls") if not errors else None,
        "errors": errors,
    }
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
