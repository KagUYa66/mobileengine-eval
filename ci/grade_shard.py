#!/usr/bin/env python3
"""Grade one shard of benchmark tasks with the repository's runner.

Environment (set by the workflow):
  ME_BENCH, ME_WORK, ME_RUNS, ME_SDK, ME_JDKS, ME_ANDROID_SERIAL
  PATCH_KIND   golden | agent
  SHARD_INDEX  which shard to run
"""
import json
import os
import pathlib
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
REPO = HERE.parent
RUNS = pathlib.Path(os.environ["ME_RUNS"])
RUNS.mkdir(parents=True, exist_ok=True)
(RUNS / "logs").mkdir(parents=True, exist_ok=True)

idx = int(os.environ["SHARD_INDEX"])
shards = json.loads(pathlib.Path(HERE / ".." / "matrix.json").read_text())["shards"]
if idx >= len(shards):
    print(f"shard {idx} beyond {len(shards)} shards; nothing to do")
    sys.exit(0)
tasks = shards[idx]
patch_kind = os.environ.get("PATCH_KIND", "golden")
bench = pathlib.Path(os.environ["ME_BENCH"])

# "agent" patches come from the model runs (bundled in patches.json, produced on the
# cluster); "golden" patches are the benchmark's own reference solution.
agent_patches = {}
if patch_kind == "agent":
    agent_patches = json.loads((REPO / "patches.json").read_text())
    patch_dir = RUNS / "patches"
    patch_dir.mkdir(parents=True, exist_ok=True)

print(f"=== shard {idx}: {len(tasks)} tasks: {tasks}", flush=True)

for t in tasks:
    if patch_kind == "agent":
        patch = patch_dir / f"{t}.patch"
        patch.write_text(agent_patches.get(t, ""))
    else:
        patch = bench / "dataset" / "tasks" / t / f"{patch_kind}.patch"
    size = patch.stat().st_size if patch.exists() else 0
    print(f"--- {t}  patch={size}B", flush=True)

    env = dict(os.environ, ME_SKIP_BUILD="1")
    with open(RUNS / "logs" / f"{t}.prepare.log", "w") as fh:
        subprocess.run([sys.executable, str(REPO / "runner.py"), "prepare", t],
                       env=env, stdout=fh, stderr=subprocess.STDOUT, cwd=REPO)

    with open(RUNS / f"{t}.result.json", "w") as out, open(RUNS / f"{t}.err", "w") as err:
        subprocess.run([sys.executable, str(REPO / "runner.py"), "test", t,
                        "--patch", str(patch), "--scope", "auto"],
                       env=os.environ, stdout=out, stderr=err, cwd=REPO)

    p = RUNS / f"{t}.result.json"
    try:
        d = json.loads(p.read_text())
        print("RESULT %-46s score=%s status=%-22s passed=%s/%s missing=%s"
              % (t, d.get("score"), d.get("status"), d.get("passed"), d.get("must"),
                 d.get("missing_count")), flush=True)
        if d.get("status") in ("AGENT_FAILED_BUILD", "AGENT_FAILED_TO_APPLY_PATCH",
                               "INFRA_TEST_PATCH_FAILED"):
            gate = RUNS / f"{t}.buildgate0.log"
            src = gate if gate.exists() else (RUNS / "logs" / f"{t}.prepare.log")
            if src.exists():
                tail = src.read_text(errors="replace").splitlines()[-30:]
                print(f"---- {src.name} tail ----", flush=True)
                for line in tail:
                    print("   " + line[:200], flush=True)
    except Exception as e:
        print(f"RESULT {t} UNREADABLE {e}", flush=True)

