#!/usr/bin/env python3
"""Emit the matrix for the UI benchmark workflow."""
import json
import os
import pathlib

HERE = pathlib.Path(__file__).resolve().parent
apps = json.loads((HERE / "apps.json").read_text())
only = os.environ.get("ONLY", "").strip()
if only:
    keep = {x.strip() for x in only.split(",") if x.strip()}
    apps = {k: v for k, v in apps.items() if k in keep}
names = sorted(apps)
print("apps=" + json.dumps(names))
with open("matrix.json", "w") as f:
    json.dump(names, f)
print("count=" + str(len(names)))
