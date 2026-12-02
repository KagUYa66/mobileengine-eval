#!/usr/bin/env python3
"""Plan the device-task shards for the CI eval.

Clones nothing: the workflow clones the benchmark first, then calls this with the
checkout path.  Writes matrix.json ({"shards": [[task,...],...]}) and emits the
shard indices for the GitHub matrix.
"""
import json
import os
import pathlib
import sys

import yaml

bench = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "bench")
per_shard = int(os.environ.get("TASKS_PER_SHARD", "3"))
max_shards = int(os.environ.get("SHARD_COUNT", "20"))
only = os.environ.get("ONLY", "").strip()

tasks = []
for d in sorted((bench / "dataset" / "tasks").iterdir()):
    f = d / "task.yaml"
    if not f.is_file():
        continue
    t = yaml.safe_load(f.read_text())
    ac = t.get("acceptance_criteria") or {}
    crit = (ac.get("fail_to_pass") or []) + (ac.get("pass_to_pass") or [])
    if any(c.startswith("connected") for c in crit):
        tasks.append(d.name)

if only:
    keep = {x.strip() for x in only.split(",") if x.strip()}
    tasks = [t for t in tasks if t in keep]

n = max(1, min(max_shards, -(-len(tasks) // per_shard)))
shards = [tasks[i::n] for i in range(n)]

pathlib.Path("matrix.json").write_text(json.dumps({"shards": shards}, indent=1))
print("device tasks:", len(tasks), "shards:", n, "sizes:", [len(s) for s in shards])

out = os.environ.get("GITHUB_OUTPUT")
if out:
    with open(out, "a") as fh:
        fh.write("indices=" + json.dumps(list(range(n))) + "\n")
        fh.write(f"count={len(tasks)}\n")
        fh.write(f"shards={n}\n")
