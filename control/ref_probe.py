#!/usr/bin/env python3
"""UI probe (diagnostic only; no model calls).

For each task, execute the reference actions with the last effective action
removed, dump that 'almost-done' UI (the state the loose oracle may misjudge),
then perform the final action and dump the 'done' UI. Saves both UI hierarchies
as runs/<task>_drop.xml and runs/<task>_full.xml so the success condition can be
redesigned and tested offline against real device states.
"""
import argparse, json, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ref as R
import uilib as U
import oracle as O


def split_last(steps):
    s = [tuple(x) for x in steps]
    while s and s[-1][0] == "sleep":
        s.pop()
    last = None
    for i in range(len(s) - 1, -1, -1):
        if s[i][0] != "sleep":
            last = s[i]
            del s[i]
            break
    return s, last


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--task", required=True)
    ap.add_argument("--serial", default="emulator-5554")
    args = ap.parse_args()
    task = json.load(open(args.task, encoding="utf-8"))
    task_dir = os.path.dirname(args.task)
    tid = task["id"]
    grading = dict(task)
    op = os.path.join(task_dir, "oracle.json")
    if os.path.exists(op):
        grading.update(json.load(open(op, encoding="utf-8")))
    ref_data = json.load(open(os.path.join(task_dir, "reference.json"), encoding="utf-8"))
    steps = ref_data.get("actions", ref_data) if isinstance(ref_data, dict) else ref_data
    drop_steps, last = split_last(steps)
    out = os.environ.get("OUT", ".")
    os.makedirs(out, exist_ok=True)
    ledger = {"steps": 0, "api_calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
              "uncached_tokens": 0, "verdict": "fail", "reason": "", "stage": "ref_probe"}
    traj = os.path.join(task_dir, "traj.json")

    def save(name, raw):
        p = os.path.join(out, "%s_%s.xml" % (tid, name))
        with open(p, "w", encoding="utf-8") as f:
            f.write(raw)

    try:
        for op_, val in drop_steps:
            R.do(args.serial, op_, val)
        time.sleep(2)
        save("drop", U.dump_raw_xml(args.serial))
        if last is not None:
            R.do(args.serial, last[0], last[1])
        time.sleep(3)
        save("full", U.dump_raw_xml(args.serial))
    except Exception as e:
        ledger["reason"] = str(e)[-240:]
        json.dump(ledger, open(traj, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print("RESULT verdict=fail reason=probe-error", flush=True)
        return 1
    act_ok, anchor_ok, cur, root = O.reached(args.serial, grading)
    verify_spec = grading.get("effect") or grading["verify"]
    ok = bool(act_ok and anchor_ok and O.verify_holds(root, verify_spec))
    ledger["verdict"] = "pass" if ok else "fail"
    ledger["reason"] = "probe-full-strict-success" if ok else "probe-full-strict-miss"
    json.dump(ledger, open(traj, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("RESULT verdict=%s reason=%s" % ("pass" if ok else "fail", ledger["reason"]), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
