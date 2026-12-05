#!/usr/bin/env python3
"""Grade the tasks of one app of the Android UI benchmark on an emulator.

Environment:
  APP         app key (e.g. markor)
  BENCH       checkout of the private benchmark repo (contains bench/ and eval/patches/)
  WORK        checkout of the app repo at its base commit
  OUT         result directory
  SERIAL      adb serial (default emulator-5554)
  PATCH_KIND  golden | agent
  JAVA_HOME   JDK for the build
"""
import glob
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import traceback

HERE = pathlib.Path(__file__).resolve().parent
APPS = json.loads((HERE / "apps.json").read_text())

APP = os.environ["APP"]
BENCH = pathlib.Path(os.environ["BENCH"])
WORK = pathlib.Path(os.environ["WORK"])
OUT = pathlib.Path(os.environ.get("OUT", "runs"))
SERIAL = os.environ.get("SERIAL", "emulator-5554")
KIND = os.environ.get("PATCH_KIND", "golden")
OUT.mkdir(parents=True, exist_ok=True)

cfg = APPS[APP]
manifest = json.loads((BENCH / "bench" / "manifest.json").read_text())
tasks = [t["id"] for t in manifest["tasks"] if t["app"] == APP]


def run(cmd, cwd=None, timeout=3600, env=None):
    return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)


def reset():
    run(["git", "-C", str(WORK), "checkout", "--", "."])
    run(["git", "-C", str(WORK), "clean", "-fdq"])


def gradle_env():
    env = dict(os.environ)
    env.setdefault("ANDROID_HOME", "/usr/local/lib/android/sdk")
    env.setdefault("ANDROID_SDK_ROOT", env["ANDROID_HOME"])
    env["GRADLE_USER_HOME"] = env.get("GRADLE_USER_HOME", str(pathlib.Path.home() / ".gradle"))
    guh = pathlib.Path(env["GRADLE_USER_HOME"])
    guh.mkdir(parents=True, exist_ok=True)
    # Both fixes are app-specific: a global init script forces configuration
    # realization in every project and breaks some AGP modules.
    if APP == "gallery":
        (guh / "gradle.properties").write_text("ksp.incremental=false\n")
    if APP == "calendar":
        initd = guh / "init.d"
        initd.mkdir(parents=True, exist_ok=True)
        (initd / "duolingo.gradle").write_text(
            "allprojects { configurations.all { resolutionStrategy.eachDependency { d ->\n"
            "  if (d.requested.group == 'com.github.duolingo' && d.requested.name == 'rtl-viewpager')\n"
            "    d.useVersion('v2.0.0') } } }\n")
    return env


def newest_apk(since):
    best = None
    for p in glob.glob(str(WORK / "**" / "build" / "outputs" / "apk" / "**" / "*.apk"),
                       recursive=True):
        if "androidTest" in p:
            continue
        if os.path.getmtime(p) < since - 5:
            continue
        if best is None or os.path.getmtime(p) > os.path.getmtime(best):
            best = p
    return best


def build():
    t0 = time.time()
    try:
        os.chmod(WORK / "gradlew", 0o755)
    except OSError:
        pass
    cmd = ["./gradlew", cfg["gradle"], "-x", "lint", "--no-daemon",
           "-Dorg.gradle.jvmargs=-Xmx3g -XX:MaxMetaspaceSize=768m",
           "-Dorg.gradle.internal.repository.max.retries=5",
           "-Dorg.gradle.internal.repository.initial.backoff=1000",
           "-Pksp.incremental=false"]
    # Maven Central rate-limits the shared GitHub runner IPs (HTTP 429) and
    # that surfaces as "Could not resolve ... classpath", indistinguishable at
    # a glance from a real build break.  Retry those, and only those.
    for attempt in range(3):
        p = run(cmd, cwd=str(WORK), env=gradle_env(), timeout=3000)
        blob = (p.stdout or "") + (p.stderr or "")
        transient = any(x in blob for x in (
            "429", "Too Many Requests", "Connection reset", "Read timed out",
            "Could not resolve all", "was not found in any of the following sources",
            "Could not GET", "Connect timed out", "Remote host terminated",
        ))
        if p.returncode == 0 or not transient or attempt == 2:
            break
        time.sleep(30 * (attempt + 1))
    return p, newest_apk(t0), time.time() - t0


def patch_path(task):
    if KIND == "golden":
        return BENCH / "bench" / task / "gold.patch"
    return BENCH / "eval" / "patches" / (task + ".patch")


def main():
    print(f"=== {APP}: {len(tasks)} tasks, patch={KIND}", flush=True)
    results = []
    for task in tasks:
        rec = {"task": task, "app": APP, "status": "error"}
        t0 = time.time()
        try:
            reset()
            patch = patch_path(task)
            if not patch.exists() or patch.stat().st_size == 0:
                rec["status"] = "no_patch"
                results.append(rec)
                continue
            chk = run(["git", "-C", str(WORK), "apply", "--check", str(patch)])
            if chk.returncode != 0:
                rec["status"] = "patch_failed"
                rec["detail"] = (chk.stderr or chk.stdout)[-800:]
                results.append(rec)
                continue
            run(["git", "-C", str(WORK), "apply", str(patch)])
            b, apk, bdt = build()
            rec["build_seconds"] = round(bdt, 1)
            build_log = (b.stdout or "") + (b.stderr or "")
            (OUT / (task + ".build.log")).write_text(build_log[-200000:])
            if b.returncode != 0 or not apk:
                rec["status"] = "build_failed"
                rec["detail"] = build_log[-6000:]
                results.append(rec)
                continue
            inst = run(["adb", "-s", SERIAL, "install", "-r", "-t", "-g", apk], timeout=600)
            if inst.returncode != 0 or "Success" not in (inst.stdout or ""):
                rec["status"] = "install_failed"
                rec["detail"] = ((inst.stdout or "") + (inst.stderr or ""))[-800:]
                results.append(rec)
                continue
            t = run([sys.executable, str(BENCH / "bench" / task / "test.py"),
                     "--serial", SERIAL], timeout=1200)
            rec["test_exit"] = t.returncode
            if t.returncode != 0:
                cb = run(["adb", "-s", SERIAL, "logcat", "-b", "crash", "-d", "-t", "200"], timeout=120)
                (OUT / (task + ".crash.txt")).write_text((cb.stdout or "")[-100000:])
                lg = run(["adb", "-s", SERIAL, "logcat", "-d", "-t", "400"], timeout=120)
                (OUT / (task + ".logcat.txt")).write_text((lg.stdout or "")[-200000:])
                wn = run(["adb", "-s", SERIAL, "shell", "dumpsys", "window"], timeout=120)
                keep = [l for l in (wn.stdout or "").splitlines()
                        if "mCurrentFocus" in l or "mFocusedApp" in l]
                (OUT / (task + ".window.txt")).write_text("\n".join(keep))
            rec["detail"] = ((t.stdout or "") + (t.stderr or ""))[-1200:]
            rec["status"] = "ok" if t.returncode == 0 else "test_failed"
        except Exception:  # noqa: BLE001
            rec["detail"] = traceback.format_exc()[-3000:]
        finally:
            rec["seconds"] = round(time.time() - t0, 1)
            out = OUT / (task + ".result.json")
            out.write_text(json.dumps(rec, ensure_ascii=False, indent=1))
            print(f"--- {task}: {rec['status']} ({rec['seconds']}s)", flush=True)
            results.append(rec)
    reset()
    (OUT / f"{APP}.summary.json").write_text(json.dumps(results, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
