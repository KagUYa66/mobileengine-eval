#!/usr/bin/env python3
"""Validate a downloaded full Navigation120 run without modifying task results."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

EXPECTED_RUNNER = {
    "ours": "hybrid",
    "androidlab": "agent_androidlab_react.py",
    "t3a": "agent_t3a.py",
}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--selection", type=Path, required=True)
    parser.add_argument("--method", choices=sorted(EXPECTED_RUNNER), required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--bench-sha", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    selection = json.loads(args.selection.read_text(encoding="utf-8"))
    expected = selection["task_ids"]
    expected_set = set(expected)
    apps = sorted({task.split("-", 1)[0] for task in expected})
    errors = []
    records = {}
    metadata = []

    for app in apps:
        artifact = args.root / f"track_a-{app}"
        if not artifact.is_dir():
            errors.append(f"missing artifact directory: track_a-{app}")
            continue
        meta_path = artifact / "run_meta.json"
        if not meta_path.is_file():
            errors.append(f"missing run_meta.json: {app}")
            continue
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        metadata.append(meta)
        env = meta.get("env", {})
        if meta.get("bench_commit") != args.bench_sha:
            errors.append(f"benchmark SHA mismatch: {app}")
        if env.get("ME_MODEL") != args.model:
            errors.append(f"model mismatch: {app}")
        if env.get("ME_TASK_SET") != "tasks_nav120":
            errors.append(f"task-set mismatch: {app}")
        if env.get("RUNNER") != EXPECTED_RUNNER[args.method]:
            errors.append(f"runner mismatch: {app}")
        if env.get("ME_STEP_CAP") != "20" or env.get("ME_FALLBACK_RESET") != "0":
            errors.append(f"cap/reset mismatch: {app}")
        if args.method == "ours":
            expected_env = {
                "ME_TEXT_COMPACT": "1", "ME_MAP_GATE": "cross_activity",
                "ME_MAP_FINALIZE": "on", "ME_ACTION_GROUND": "on",
                "ME_MAP_EDGE_PREFIX": "auto", "ME_NO_PROGRESS": "1",
            }
        else:
            expected_env = {
                "ME_TEXT_COMPACT": "0", "ME_MAP_GATE": "strict",
                "ME_MAP_FINALIZE": "off", "ME_ACTION_GROUND": "off",
                "ME_MAP_EDGE_PREFIX": "off", "ME_NO_PROGRESS": "0",
            }
        if args.method == "t3a":
            expected_env["ME_T3A_MODE"] = "official"
        for key, value in expected_env.items():
            if env.get(key) != value:
                errors.append(f"{key} mismatch: {app}")

        for path in artifact.glob("*.json"):
            if path.name == "run_meta.json" or path.name.endswith(".summary.json"):
                continue
            record = json.loads(path.read_text(encoding="utf-8"))
            task = record.get("task")
            if task not in expected_set:
                errors.append(f"unexpected task record: {path.name}")
                continue
            if task in records:
                errors.append(f"duplicate task record: {task}")
                continue
            records[task] = record

    missing = expected_set - set(records)
    extra = set(records) - expected_set
    if missing:
        errors.append(f"missing {len(missing)} task records")
    if extra:
        errors.append(f"unexpected {len(extra)} task records")
    if len(records) != 120 or len(expected) != 120:
        errors.append(f"task count mismatch: {len(records)}")

    for task, record in records.items():
        tokens = record.get("tokens")
        if not isinstance(tokens, dict):
            errors.append(f"missing token ledger: {task}")
            continue
        if any(tokens.get(key) is None for key in ("prompt_tokens", "uncached_tokens", "completion_tokens")):
            errors.append(f"incomplete token fields: {task}")
        if record.get("missing_ledger"):
            errors.append(f"missing_ledger flag: {task}")
        if record.get("infrastructure_error") or record.get("infrastructure_errors"):
            errors.append(f"infrastructure error: {task}")

    files = []
    for path in sorted(p for p in args.root.rglob("*") if p.is_file()):
        files.append({
            "path": path.relative_to(args.root).as_posix(),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        })

    def total(field):
        return sum((record.get("tokens") or {}).get(field, 0) for record in records.values())

    calls = sum(
        (stage.get("ledger") or {}).get("api_calls", 0)
        for record in records.values()
        for stage in (record.get("stage_ledgers") or [])
    )
    result = {
        "validation": "valid" if not errors else "invalid_incomplete",
        "run_id": args.run_id,
        "method": args.method,
        "model": args.model,
        "bench_sha": args.bench_sha,
        "n": len(records),
        "strict_pass": sum(bool(record.get("success")) for record in records.values()),
        "reached": sum(bool(record.get("reached")) for record in records.values()),
        "uncached_tokens": total("uncached_tokens"),
        "cached_tokens": total("prompt_tokens") - total("uncached_tokens"),
        "completion_tokens": total("completion_tokens"),
        "api_calls": calls,
        "errors": errors,
        "files": files,
    }
    args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({key: value for key, value in result.items() if key != "files"}, ensure_ascii=False))
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
