#!/usr/bin/env python3
"""Run one serial model lane of clean-map arms with at-most-once valid acceptance.

Each arm runs on the inner track_a_clean_map.yml workflow (frozen benchmark code at
ca892362...). Only tasks whose records are missing or fail integrity/ledger checks
(infrastructure/missing-usage errors, never genuine model failures) are re-run in
bounded repair rounds, and only into unfilled slots.
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from clean_map_validate import (  # noqa: E402
    package_record, validate_meta, validate_record,
)

MODELS = ["qwen3.8-27b", "qwen4-35b-a3b", "deepseek-v4.1-flash-1017"]
ARMS_ORDER = ["ours", "a5_map_prompt", "a3_map_raw", "a4_no_fallback"]

ARM_PARAMS = {
    "ours": dict(runner="hybrid", text_compact="on", action_ground="on",
                 map_handoff="off", map_prompt_only="off"),
    "a5_map_prompt": dict(runner="hybrid", text_compact="on", action_ground="off",
                          map_handoff="on", map_prompt_only="on"),
    "a3_map_raw": dict(runner="hybrid", text_compact="off", action_ground="on",
                       map_handoff="off", map_prompt_only="off"),
    "a4_no_fallback": dict(runner="map", text_compact="on", action_ground="on",
                           map_handoff="off", map_prompt_only="off"),
}


def gh_api(args, retries=5, method=None, input_json=None):
    cmd = ["gh", "api"] + args
    if method:
        cmd += ["--method", method]
    data = None
    if input_json is not None:
        cmd += ["--input", "-"]
        data = json.dumps(input_json).encode("utf-8")
    last_err = ""
    for attempt in range(1, retries + 1):
        p = subprocess.run(cmd, input=data, capture_output=True, timeout=60)
        if p.returncode == 0:
            return p.stdout.decode("utf-8")
        last_err = p.stderr.decode("utf-8", "replace")[:400]
        print(f"gh api retry {attempt}/{retries}: {last_err}", flush=True)
        if attempt < retries:
            time.sleep(attempt * 10)
    raise RuntimeError(f"gh api failed: {args} :: {last_err}")


class LaneRunner:
    def __init__(self, args):
        self.args = args
        self.repo = os.environ["GITHUB_REPOSITORY"]
        self.workflow_ref = os.environ["WORKFLOW_REF"]
        self.workflow_sha = os.environ["WORKFLOW_SHA"]
        self.arms = [a.strip() for a in args.arms.split(",") if a.strip()]
        if not self.arms or any(a not in ARM_PARAMS for a in self.arms):
            raise SystemExit(f"invalid --arms: {args.arms!r}")
        self.bench_root = Path("bench")
        checked_head = subprocess.run(["git", "-C", "bench", "rev-parse", "HEAD"],
                                      capture_output=True, text=True).stdout.strip()
        if checked_head != args.bench_ref or len(args.bench_ref) != 40:
            raise SystemExit(f"bench checkout HEAD {checked_head} != expected full SHA {args.bench_ref}")
        self.selection = json.loads(
            (self.bench_root / "bench/track_a/tasks_nav120_en_v1/selection.json").read_text("utf-8"))["task_ids"]
        assert len(self.selection) == 120 and len(set(self.selection)) == 120
        manifest_path = self.bench_root / "bench/track_a/tasks_nav120_en_v1/manifest.json"
        self.expected_manifest_sha = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
        self.all_tasks = sorted(self.selection)
        self.work = Path("lane_work")
        self.work.mkdir(exist_ok=True)
        self.out_root = Path("lane_out")
        (self.out_root / "manifests").mkdir(parents=True, exist_ok=True)
        (self.out_root / "checkpoints").mkdir(parents=True, exist_ok=True)

    def assert_branch_unmoved(self):
        r = json.loads(gh_api([f"repos/{self.repo}/git/ref/heads/{self.workflow_ref}"], retries=3))
        remote_sha = (r.get("object") or {}).get("sha", "")
        if remote_sha != self.workflow_sha:
            raise RuntimeError(f"branch {self.workflow_ref} moved: expected {self.workflow_sha}, remote {remote_sha}")

    def inner_runs(self):
        out = gh_api([
            "--paginate", "--slurp",
            f"repos/{self.repo}/actions/workflows/track_a_clean_map.yml/runs?event=workflow_dispatch&per_page=100",
        ])
        pages = json.loads(out)
        runs = []
        for page in pages:
            runs.extend(page.get("workflow_runs", []))
        return runs

    def find_run(self, title):
        matches = [
            {"id": r["id"], "head_sha": r["head_sha"], "status": r["status"]}
            for r in self.inner_runs()
            if r.get("display_title") == title and r.get("head_sha") == self.workflow_sha
        ]
        uniq = {m["id"]: m for m in matches}
        vals = sorted(uniq.values(), key=lambda m: m["id"])
        if len(vals) > 1:
            print(f"WARNING: {len(vals)} inner runs share title {title}; keeping earliest {vals[0]['id']} and cancelling extras", flush=True)
            for extra in vals[1:]:
                try:
                    gh_api([f"repos/{self.repo}/actions/runs/{extra['id']}/cancel"], method="POST", retries=1)
                except Exception as e:
                    print(f"could not cancel duplicate {extra['id']}: {e}", flush=True)
        return vals[0] if vals else None

    def dispatch_inner(self, label, method, model, task_ids):
        p = ARM_PARAMS[method]
        title = f"track_a_clean_map [{label}]"
        existing = self.find_run(title)
        if existing:
            print(f"reusing labelled inner run {existing['id']} for {title}", flush=True)
            return existing["id"]
        self.assert_branch_unmoved()
        payload = {
            "ref": self.workflow_ref,
            "inputs": {
                "tasks": ",".join(task_ids),
                "runner": p["runner"],
                "model": model,
                "repeat_label": label,
                "bench_ref": self.args.bench_ref,
                "clean_map_run_id": str(self.args.clean_map_run_id),
                "clean_map_sha256": self.args.clean_map_sha256,
                "thinking": "off",
                "sweep": "control",
                "text_compact": p["text_compact"],
                "task_set": "tasks_nav120_en_v1",
                "map_gate": "off",
                "map_finalize": "on",
                "action_ground": p["action_ground"],
                "map_edge_prefix": "auto",
                "map_handoff": p["map_handoff"],
                "map_prompt_only": p["map_prompt_only"],
                "capture_frames": "off",
                "text_step_cap": "20",
                "t3a_mode": "official",
                "uicompass_map_run_id": "",
            },
        }
        print(f"dispatching {title} ({len(task_ids)} tasks)", flush=True)
        # At most one POST: never auto-retry a dispatch POST (avoid duplicate runs).
        try:
            gh_api([f"repos/{self.repo}/actions/workflows/track_a_clean_map.yml/dispatches"],
                   method="POST", input_json=payload, retries=1)
        except Exception as e:
            print(f"dispatch POST returned error, reconciling via run list without re-POST: {e}", flush=True)
        for _ in range(40):
            try:
                found = self.find_run(title)
            except Exception as e:
                print(f"find_run transient error during reconcile: {e}", flush=True)
                found = None
            if found:
                return found["id"]
            time.sleep(15)
        raise RuntimeError(f"dispatch unresolved for {title}")

    def wait_run(self, run_id):
        t0 = time.time()
        poll_failures = 0
        while True:
            try:
                d = json.loads(gh_api([f"repos/{self.repo}/actions/runs/{run_id}"], retries=3))
                poll_failures = 0
            except Exception as e:
                poll_failures += 1
                if poll_failures >= 10:
                    raise RuntimeError(f"lost contact while waiting for inner run {run_id}: {e}") from e
                time.sleep(30)
                continue
            status, conclusion = d.get("status"), d.get("conclusion")
            if status == "completed":
                print(f"inner run {run_id} completed conclusion={conclusion} after {int(time.time()-t0)}s", flush=True)
                return conclusion, d.get("html_url", "")
            if time.time() - t0 > 4.5 * 3600:
                raise RuntimeError(f"inner run {run_id} exceeded 4.5h wall time (status={status})")
            time.sleep(60)

    def collect_run(self, run_id, method, model, passed_ids, round_index):
        dest = self.work / f"run_{run_id}_r{round_index}"
        for attempt in range(3):
            if dest.exists():
                shutil.rmtree(dest)
            dest.mkdir(parents=True)
            p = subprocess.run(["gh", "run", "download", str(run_id), "--repo", self.repo,
                                "--pattern", "track_a-*", "--dir", str(dest)],
                               capture_output=True, timeout=600)
            if p.returncode == 0:
                break
            print(f"gh run download attempt {attempt+1} failed for {run_id}: {p.stderr.decode('utf-8','replace')[:200]}", flush=True)
            time.sleep(10)
        per_app = {}
        for app_dir in sorted(dest.glob("track_a-*")):
            if not app_dir.is_dir():
                continue
            meta_path = app_dir / "run_meta.json"
            if not meta_path.is_file():
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception as e:
                per_app[f"unreadable_{app_dir.name}"] = ([f"corrupt run_meta.json: {e}"], {})
                continue
            app = meta.get("app")
            expected_order = [t for t in self.all_tasks
                              if t.split("-", 1)[0] == app and t in set(passed_ids)]
            m_errs = validate_meta(
                meta, app, model, method, "tasks_nav120_en_v1",
                self.expected_manifest_sha, self.args.clean_map_sha256,
                self.args.bench_ref, expected_order,
            )
            recs = {}
            for f in app_dir.glob("*.json"):
                if f.name == "run_meta.json" or f.name.endswith(".summary.json"):
                    continue
                try:
                    rec = json.loads(f.read_text(encoding="utf-8"))
                except Exception:
                    continue
                tid = rec.get("task")
                if isinstance(tid, str) and tid in expected_order:
                    recs[tid] = rec
            per_app[app] = (m_errs, recs)

        valid_found = {}
        invalid_reasons = {}
        for tid in passed_ids:
            app = tid.split("-", 1)[0]
            entry = per_app.get(app)
            if entry is None:
                invalid_reasons[tid] = ["app artifact/run_meta missing"]
                continue
            m_errs, recs = entry
            if m_errs:
                invalid_reasons[tid] = [f"meta: {e}" for e in m_errs[:5]]
                continue
            rec = recs.get(tid)
            if rec is None:
                invalid_reasons[tid] = ["task record missing"]
                continue
            r_errs = validate_record(rec, tid, method)
            if r_errs:
                invalid_reasons[tid] = r_errs[:8]
            else:
                valid_found[tid] = rec
        return valid_found, invalid_reasons

    def run_arm(self, method, model):
        t0 = time.time()
        accepted = {}
        provenance = {}
        repair_log = []
        rounds = 1 + self.args.max_repair_rounds

        for rnd in range(rounds):
            if rnd == 0:
                todo = list(self.selection)
                label = f"{self.args.batch_id}-{method}-{model}"
            else:
                todo = sorted(t for t in self.selection if t not in accepted)
                if not todo:
                    break
                label = f"{self.args.batch_id}-rep{rnd}-{method}-{model}"
                print(f"[{method}/{model}] repair round {rnd}: {len(todo)} tasks: {todo[:20]}", flush=True)
            run_id = self.dispatch_inner(label, method, model, todo)
            conclusion, url = self.wait_run(run_id)
            valid_found, invalid_reasons = self.collect_run(run_id, method, model, todo, rnd)
            newly = {t: r for t, r in valid_found.items() if t not in accepted}
            for tid, rec in newly.items():
                accepted[tid] = rec
                provenance[tid] = {
                    "run_id": run_id, "run_url": url, "round": rnd,
                    "round_label": label, "conclusion": conclusion,
                    "record_sha256": hashlib.sha256(
                        json.dumps(rec, sort_keys=True).encode("utf-8")).hexdigest(),
                }
            for t, r in list(invalid_reasons.items())[:5]:
                print(f"  invalid example {t}: {r}", flush=True)
            remaining_n = 120 - len(accepted)
            repair_log.append({
                "round": rnd, "run_id": run_id, "run_url": url, "label": label,
                "conclusion": conclusion, "requested_tasks": len(todo),
                "valid_records_found": len(valid_found), "newly_accepted": len(newly),
                "remaining_invalid": remaining_n,
                "invalid_examples": dict(list(invalid_reasons.items())[:30]),
            })
            print(f"[{method}/{model}] round {rnd}: newly_accepted={len(newly)} "
                  f"total_valid={len(accepted)}/120 remaining={remaining_n}", flush=True)
            self.write_checkpoint(method, model, provenance, repair_log, accepted)
            if len(accepted) == 120:
                break
            if len(newly) == 0:
                print(f"ABORT arm {method}/{model}: 0 newly valid records in round {rnd}; refusing blind retries", flush=True)
                break

        remaining = sorted(t for t in self.selection if t not in accepted)
        if remaining:
            inc_dir = self.out_root / "manifests"
            (inc_dir / f"{model}__{method}__INCOMPLETE.json").write_text(json.dumps({
                "model": model, "method": method, "valid": len(accepted),
                "missing_tasks": remaining, "repair_log": repair_log,
            }, indent=2), encoding="utf-8")
            raise RuntimeError(f"{method}/{model} incomplete after rounds: {len(remaining)} tasks missing: {remaining[:15]}")

        arm_dir = self.out_root / model / method
        arm_dir.mkdir(parents=True, exist_ok=True)
        recs = {}
        for tid in self.selection:
            pkg = package_record(accepted[tid], model, method)
            recs[tid] = pkg
            (arm_dir / f"{tid}.json").write_text(
                json.dumps(pkg, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        summary = {
            "model": model, "arm": method,
            "clean_map_sha256": self.args.clean_map_sha256,
            "bench_ref": self.args.bench_ref,
            "n": 120,
            "pass": sum(1 for r in recs.values() if r["success"]),
            "reached": sum(1 for r in recs.values() if r["reached"]),
            "calls": sum(r["usage"]["api_calls"] for r in recs.values()),
            "uncached": sum(r["tokens"]["uncached_tokens"] for r in recs.values()),
            "cached": sum(r["tokens"]["cached_tokens"] for r in recs.values()),
            "prompt": sum(r["tokens"]["prompt_tokens"] for r in recs.values()),
            "completion": sum(r["tokens"]["completion_tokens"] for r in recs.values()),
            "map_stage_runs": sum(1 for r in recs.values() for s in r["stage_ledgers"] if s["runner"] == "map_runner.py"),
            "text_stage_runs": sum(1 for r in recs.values() for s in r["stage_ledgers"] if s["runner"] == "agent_text.py"),
            "elapsed_seconds": round(time.time() - t0, 1),
            "repair_log": repair_log,
            "provenance": provenance,
        }
        (self.out_root / "manifests" / f"{model}__{method}.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print(f"ARM_DONE {method}/{model}: pass={summary['pass']}/120 uncached={summary['uncached']} "
              f"calls={summary['calls']} elapsed={summary['elapsed_seconds']}s", flush=True)

    def write_checkpoint(self, method, model, provenance, repair_log, accepted):
        d = self.out_root / "checkpoints"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{model}__{method}.json").write_text(json.dumps({
            "model": model, "method": method, "accepted_count": len(accepted),
            "accepted_tasks": sorted(accepted.keys()), "provenance": provenance,
            "repair_log": repair_log,
        }, indent=2), encoding="utf-8")

    def run(self):
        summary_path = self.out_root / "manifests" / f"lane_summary_{self.args.model}.json"
        arms_status = {}
        for arm in self.arms:
            try:
                self.run_arm(arm, self.args.model)
                arms_status[arm] = "ok"
            except Exception as e:
                print(f"ARM FAILED {arm}/{self.args.model}: {e}", flush=True)
                arms_status[arm] = f"failed: {e}"
            summary_path.write_text(json.dumps({
                "model": self.args.model, "arms": arms_status,
            }, indent=2), encoding="utf-8")
        failed = {k: v for k, v in arms_status.items() if v != "ok"}
        if failed:
            raise SystemExit(f"lane completed with failed arms: {failed}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True, choices=MODELS)
    ap.add_argument("--arms", default=",".join(ARMS_ORDER))
    ap.add_argument("--clean-map-run-id", required=True)
    ap.add_argument("--clean-map-sha256", required=True)
    ap.add_argument("--bench-ref", required=True)
    ap.add_argument("--batch-id", default="clean-crawl-20270101")
    ap.add_argument("--max-repair-rounds", type=int, default=2)
    args = ap.parse_args()
    LaneRunner(args).run()


if __name__ == "__main__":
    main()
