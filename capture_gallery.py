#!/usr/bin/env python3
"""Capture deterministic public app screens on a fresh GHA emulator."""
import json
import os
import pathlib
import sys
import time

APP = os.environ["APP"]
BENCH = pathlib.Path(os.environ["BENCH"])
OUT = pathlib.Path(os.environ["OUT"])
APK = os.environ["APK"]
SERIAL = os.environ.get("SERIAL", "emulator-5554")
TRACK = BENCH / "bench" / "track_a"
sys.path.insert(0, str(TRACK))
import apps as A  # noqa: E402
import ref as R  # noqa: E402
import uilib as U  # noqa: E402


def save(name, payload):
    path = OUT / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)


def screenshot(stage):
    path = "%s_%s.png" % (APP, stage)
    save(path, U.screenshot(SERIAL))
    return path


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    meta = {"app": APP, "serial": SERIAL, "screens": [], "stages": []}
    cfg = A.APPS[APP]
    result = U.adb(SERIAL, "install", "-r", "-t", "-g", APK, timeout=600)
    if result.returncode != 0 or "Success" not in (result.stdout or ""):
        raise RuntimeError("APK install failed")
    pkg = U.installed_package(SERIAL, cfg["pkg"])
    A.reset_env(SERIAL)
    cfg["prep"](SERIAL, pkg)
    if not cfg.get("prep_lands"):
        U.launch_app(SERIAL, pkg, cfg["entry"], reset=False,
                     resolve=not cfg.get("no_resolve", False))
    if not U.ensure_foreground(SERIAL, pkg, cfg["entry"]):
        raise RuntimeError("app is not foreground")
    time.sleep(3)
    meta["screens"].append(screenshot("main"))
    plan = json.loads((TRACK / "plans" / (APP + "_settings.json")).read_text(encoding="utf-8"))["actions"]
    for index, item in enumerate(plan[:3], 1):
        try:
            R.do(SERIAL, item["op"], item.get("value"))
            time.sleep(2)
            stage = "settings" if index == 2 else "appearance" if index == 3 else "menu"
            meta["screens"].append(screenshot(stage))
            meta["stages"].append({"index": index, "status": "captured"})
        except Exception as exc:
            meta["stages"].append({"index": index, "status": "error",
                                   "error": (type(exc).__name__ + ": " + str(exc))[-300:]})
            break
    (OUT / (APP + "_capture.json")).write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print("CAPTURED", APP, meta["screens"], flush=True)


if __name__ == "__main__":
    main()
