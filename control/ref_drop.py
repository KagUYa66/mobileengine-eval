#!/usr/bin/env python3
"""Dropped-final-action negative control (diagnostic only; no model calls).

Executes each task's reference actions with the last effective action removed
(trailing sleeps stripped, then the final non-sleep action dropped), then runs
the existing oracle. If a task still scores strict success without its final
action, its success condition cannot distinguish 'almost done' from 'done'.
Writes the same zero-token traj.json shape as ref.py so the harness grades it.
"""
import argparse, json, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ref as R
import oracle as O


def drop_last(steps):
    s = [tuple(x) for x in steps]
    while s and s[-1][0] == "sleep":
        s.pop()
    for i in range(len(s) - 1, -1, -1):
        if s[i][0] != "sleep":
            del s[i]
            break
    return s


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--task", required=True)
    ap.add_argument("--serial", default="emulator-5554")
    args = ap.parse_args()
    task = json.load(open(args.task, encoding="utf-8"))
    task_dir = os.path.dirname(args.task)
    grading = dict(task)
    op = os.path.join(task_dir, "oracle.json")
    if os.path.exists(op):
        grading.update(json.load(open(op, encoding="utf-8")))
    ref_data = json.load(open(os.path.join(task_dir, "reference.json"), encoding="utf-8"))
    steps = ref_data.get("actions", ref_data) if isinstance(ref_data, dict) else ref_data
    steps = drop_last(steps)
    ledger = {"steps": 0, "api_calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
              "uncached_tokens": 0, "verdict": "fail", "reason": "", "stage": "ref_drop"}
    traj = os.path.join(task_dir, "traj.json")
    try:
        for op_, val in steps:
            R.do(args.serial, op_, val)
    except Exception as e:
        ledger["reason"] = str(e)[-240:]
        json.dump(ledger, open(traj, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print("RESULT verdict=fail reason=drop-exec-error", flush=True)
        return 1
    time.sleep(3)
    act_ok, anchor_ok, cur, root = O.reached(args.serial, grading)
    verify_spec = grading.get("effect") or grading["verify"]
    ok = bool(act_ok and anchor_ok and O.verify_holds(root, verify_spec))
    ledger["verdict"] = "pass" if ok else "fail"
    ledger["reason"] = "dropped-final-strict-success" if ok else "dropped-final-strict-miss"
    ledger["steps"] = len([o for o, _ in steps if o not in ("sleep", "back")])
    json.dump(ledger, open(traj, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("RESULT verdict=%s reason=%s activity=%s" % ("pass" if ok else "fail", ledger["reason"], cur), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
