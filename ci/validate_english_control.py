#!/usr/bin/env python3
"""Validate full English reference/no-op controls without altering verdicts."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

EXPECTED_APPS = {
    "aegis", "antennapod", "calendar", "feeder", "forecastie", "gallery", "markor",
    "newpipe", "nextcloudnews", "notes", "owncloud", "privacynotes", "transistor",
    "tusky", "uhabits", "vinyl",
}
TOKEN_FIELDS = ("prompt_tokens", "uncached_tokens", "completion_tokens")


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--selection", type=Path, required=True)
    parser.add_argument("--task-set", choices=["tasks_nav120_en_v1"], required=True)
    parser.add_argument("--control", choices=["ref", "noop"], required=True)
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
    manifest_ids = [task.get("id") for tasks in manifest.get("apps", {}).values() for task in tasks]
    if set(manifest.get("apps", {})) != EXPECTED_APPS:
        errors.append("manifest app keys do not match the expected 16-app matrix")
    for app, tasks in manifest.get("apps", {}).items():
        for task in tasks:
            if task.get("app") != app or not str(task.get("id", "")).startswith(app + "-"):
                errors.append(f"manifest task/app mismatch: {task.get('id')}")
    if manifest.get("total") != 120 or manifest_ids != expected:
        errors.append("manifest task IDs/order do not match selection")
    expected_manifest = sha256(manifest_path)
    apps = sorted({task.split("-", 1)[0] for task in expected})
    if len(apps) != 16 or set(apps) != EXPECTED_APPS:
        errors.append("selection does not cover the expected 16-app matrix")
    expected_artifacts = {f"track_a-{app}" for app in apps}
    actual_artifacts = {path.name for path in args.root.glob("track_a-*") if path.is_dir()}
    for name in sorted(actual_artifacts - expected_artifacts):
        errors.append(f"unexpected artifact directory: {name}")
    expected_runner = {"ref": "ref.py", "noop": "noop.py"}[args.control]
    expected_success = 120 if args.control == "ref" else 0
    records: dict[str, dict] = {}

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
        if meta.get("task_set") != args.task_set or env.get("ME_TASK_SET") != args.task_set:
            errors.append(f"task-set mismatch: {app}")
        if meta.get("task_set_sha256") != expected_manifest:
            errors.append(f"task-set manifest SHA mismatch: {app}")
        expected_order = [task for task in expected if task.split("-", 1)[0] == app]
        if meta.get("task_order") != expected_order:
            errors.append(f"task-order mismatch: {app}")
        if env.get("RUNNER") != expected_runner:
            errors.append(f"runner mismatch: {app}")
        if env.get("ME_MODEL") != "controls":
            errors.append(f"control queue identity mismatch: {app}")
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

    missing = expected_set - set(records)
    extra = set(records) - expected_set
    if missing:
        errors.append(f"missing {len(missing)} task records")
    if extra:
        errors.append(f"unexpected {len(extra)} task records")
    if len(records) != 120:
        errors.append(f"task count mismatch: {len(records)}")
    for task, record in records.items():
        if record.get("status") not in ("ok", "failed"):
            errors.append(f"non-terminal or invalid control record: {task}: {record.get('status')}")
        if record.get("missing_ledger") or record.get("infrastructure_error") or record.get("infrastructure_errors"):
            errors.append(f"missing ledger or infrastructure error: {task}")
        if type(record.get("success")) is not bool or type(record.get("reached")) is not bool:
            errors.append(f"control success/reached must be explicit booleans: {task}")
        else:
            if (record["success"] is True) != (record.get("status") == "ok"):
                errors.append(f"control status/success mismatch: {task}")
            if record["success"] is True and (
                    record["reached"] is not True or record.get("activity_ok") is not True
                    or record.get("anchor_ok") is not True or record.get("verify_ok") is not True):
                errors.append(f"control strict-success evidence mismatch: {task}")
        tokens = record.get("tokens")
        if not isinstance(tokens, dict) or any(type(tokens.get(k)) is not int or tokens[k] != 0 for k in TOKEN_FIELDS):
            errors.append(f"control used model tokens or lacks zero-usage ledger: {task}")
        stages = record.get("stage_ledgers")
        if not isinstance(stages, list) or len(stages) != 1 or stages[0].get("runner") != expected_runner:
            errors.append(f"unexpected control stage structure: {task}")
            continue
        stage = stages[0]
        ledger = stage.get("ledger")
        if stage.get("missing") or stage.get("timeout") or not isinstance(ledger, dict):
            errors.append(f"missing/timed-out control stage: {task}")
            continue
        if ledger.get("usage_missing") or type(ledger.get("api_calls")) is not int or ledger["api_calls"] != 0:
            errors.append(f"control made a model call or lacks usage: {task}")
        if any(type(ledger.get(k)) is not int or ledger[k] != 0 for k in TOKEN_FIELDS):
            errors.append(f"control stage has nonzero or missing tokens: {task}")

    strict_pass = sum(record.get("success") is True for record in records.values())
    if strict_pass != expected_success:
        errors.append(f"{args.control} strict pass must be {expected_success}/120, got {strict_pass}/{len(records)}")
    files = [{"path": path.relative_to(args.root).as_posix(), "sha256": sha256(path)}
             for path in sorted(p for p in args.root.rglob("*") if p.is_file())]
    result = {
        "validation": "valid" if not errors else "invalid_incomplete",
        "control": args.control, "run_id": args.run_id, "bench_sha": args.bench_sha,
        "task_set": args.task_set, "task_set_manifest_sha256": expected_manifest,
        "n": len(records), "task_denominator": 120, "missing_tasks": sorted(missing),
        "strict_pass": strict_pass, "expected_strict_pass": expected_success,
        "success_rate": strict_pass / 120, "errors": errors, "files": files,
    }
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: value for key, value in result.items() if key != "files"}, ensure_ascii=False))
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
