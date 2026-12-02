#!/usr/bin/env python3
"""Native (docker-free) runner for Android Bench 1.0 tasks.

Reproduces the official harness semantics:
  - repo at before_commit.sha
  - apply test.patch
  - run task.yaml commands with the official test-dump init script
  - parse the JSONL dump (+ androidTest XML) into passed/failed sets
  - PASS iff every fail_to_pass + pass_to_pass test passed and none failed

Usage:
  runner.py prepare <task_id>            # fetch repo + apply test.patch + build
  runner.py test <task_id> [--patch P]   # run tests (optionally apply an agent patch first)
  runner.py list [--filter unit|android]
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

import yaml

BENCH = Path(os.environ.get("ME_BENCH", "/root/autodl-tmp/bench/android-bench"))
TASKS = BENCH / "dataset" / "tasks"
WORK = Path(os.environ.get("ME_WORK", "/root/autodl-tmp/work"))
SDK = Path(os.environ.get("ME_SDK", "/root/autodl-tmp/android-sdk"))
JAVA_HOME = os.environ.get("JAVA_HOME", "/usr/lib/jvm/java-17-openjdk-amd64")
INIT_SCRIPT = BENCH / "utils" / "test-dump-init-script.gradle"
LOGDIR = Path(os.environ.get("ME_RUNS", "/root/autodl-tmp/runs"))


def java_home_for(task):
    v = (task.get("before_commit") or {}).get("java_version")
    base = os.environ.get("ME_JDKS", "")
    if v and base:
        p = Path(base) / f"jdk{v}"
        if (p / "bin" / "java").exists():
            return str(p)
    return JAVA_HOME


def jdk_prop():
    """Unused; kept for compatibility with older call sites."""
    return ""


def jdk_paths():
    jdks = os.environ.get("ME_JDKS", "")
    if not jdks:
        return []
    return [str(p) for p in sorted(Path(jdks).glob("jdk*")) if (p / "bin" / "java").exists()]


def write_gradle_props(project):
    """Gradle reads the toolchain paths from gradle.properties (env vars with dots do not work).
    Writing it into the repo also makes the agent's own ./gradlew runs work."""
    paths = jdk_paths()
    if not paths:
        return
    f = Path(project) / "gradle.properties"
    line = "org.gradle.java.installations.paths=" + ",".join(paths)
    txt = f.read_bytes().decode("utf-8", "replace") if f.exists() else ""
    if "org.gradle.java.installations.paths" in txt:
        return
    if txt and not txt.endswith(chr(10)):
        txt += chr(10)
    f.write_text(txt + line + chr(10))


def apply_jdk_env(e):
    jdk_paths()


def _redirect_caches(e):
    """$HOME on the cluster is a small quota-limited Lustre.  Kotlin/Native, the
    Kotlin compile daemon and the XDG dirs all write under $HOME and blow the
    quota mid-build ('Disk quota exceeded'), so point them at $TMPDIR."""
    tmp = Path(os.environ.get("TMPDIR") or tempfile.gettempdir())
    for key, sub in (("KONAN_DATA_DIR", "konan"),
                     ("XDG_DATA_HOME", "xdg-data"),
                     ("XDG_CACHE_HOME", "xdg-cache"),
                     ("ANDROID_USER_HOME", "android-home")):
        d = tmp / sub
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
        e.setdefault(key, str(d))
        e[key] = str(d)


def _per_jdk_gradle_home(e, jh):
    """Gradle keys its compiled-init-script cache by Gradle version only.  Two tasks
    on different JDKs sharing one GRADLE_USER_HOME then read each other's class
    files -> 'Unsupported class file major version 61'."""
    base = os.environ.get("GRADLE_USER_HOME")
    m = re.search(r"(\d+)$", Path(jh).name)
    if not base or not m:
        return
    gu = Path(base) / f"j{m.group(1)}"
    (gu / "init.d").mkdir(parents=True, exist_ok=True)
    for src in (Path(base) / "init.d").glob("*.gradle"):
        dst = gu / "init.d" / src.name
        if not dst.exists():
            shutil.copy2(src, dst)
    e["GRADLE_USER_HOME"] = str(gu)


def env_for(task):
    e = dict(os.environ)
    jh = java_home_for(task)          # per-task JDK from task.yaml (11/17/21/25)
    _redirect_caches(e)
    e["JAVA_HOME"] = jh
    e["PATH"] = f"{jh}/bin:{SDK}/platform-tools:{SDK}/emulator:{SDK}/cmdline-tools/latest/bin:" + e.get("PATH", "")
    e["ANDROID_HOME"] = str(SDK)
    e["ANDROID_SDK_ROOT"] = str(SDK)
    e["GRADLE_OPTS"] = os.environ.get("ME_GRADLE_OPTS", "-Xmx3g")
    _per_jdk_gradle_home(e, jh)
    apply_jdk_env(e)

    return e


def sh(cmd, cwd=None, timeout=None, env=None, log=None):
    """Run a command; a timeout is a normal result (rc=1), never an exception.

    The reference harness's shell helper catches TimeoutExpired and carries on, so
    one slow suite must not take the whole grading run down with it.
    """
    t0 = time.time()
    if log:
        with open(log, "w") as f:
            try:
                p = subprocess.run(cmd, shell=isinstance(cmd, str), cwd=cwd, env=env,
                                   stdout=f, stderr=subprocess.STDOUT, timeout=timeout)
                rc = p.returncode
            except subprocess.TimeoutExpired:
                f.write(f"\n[runner] TIMEOUT after {timeout}s\n")
                rc = 1
        out = Path(log).read_text(errors="replace")
        return {"cmd": cmd if isinstance(cmd, str) else " ".join(cmd),
                "rc": rc, "out": out, "err": "", "log": log,
                "secs": round(time.time() - t0, 1)}
    try:
        p = subprocess.run(cmd, shell=isinstance(cmd, str), cwd=cwd, env=env,
                           capture_output=True, text=True, timeout=timeout)
        rc, so, se = p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired as ex:
        rc = 1
        so = (ex.stdout or "") if isinstance(ex.stdout, str) else ""
        se = "TIMEOUT"
    return {"cmd": cmd if isinstance(cmd, str) else " ".join(cmd),
            "rc": rc, "out": so, "err": se,
            "secs": round(time.time() - t0, 1)}


GRADLE_MIRROR = os.environ.get("ME_GRADLE_MIRROR",
                               "https://mirrors.cloud.tencent.com/gradle/")


def fix_gradle_wrapper(project):
    """services.gradle.org 307-redirects and the wrapper's Java downloader cannot follow it."""
    if os.environ.get("ME_NO_WRAPPER_MIRROR"):
        return False   # off-cluster hosts reach services.gradle.org directly
    f = Path(project) / "gradle" / "wrapper" / "gradle-wrapper.properties"
    if not f.exists():
        return False
    txt = f.read_bytes().decode("latin-1")  # some repos store non-UTF-8 bytes here
    m = re.search(r"distributionUrl=.*?/(gradle-[0-9.]+-(?:bin|all)\.zip)", txt)
    if not m:
        return False
    host = GRADLE_MIRROR.split("://", 1)[-1].rstrip("/")
    new = f"distributionUrl=https\\://{host}/{m.group(1)}"
    txt = re.sub(r"^distributionUrl=.*$", new, txt, flags=re.M)
    f.write_text(txt, encoding="latin-1")
    return True


def load_task(tid):
    return yaml.safe_load((TASKS / tid / "task.yaml").read_text())


def ensure_sdk(task):
    """Install the platform/build-tools this task compiles against."""
    sdk = task["before_commit"].get("target_sdk") or 34
    need = [f"platforms;android-{sdk}"]
    # build-tools major usually tracks platform; pick the highest matching one available
    listing = sh(f"{SDK}/cmdline-tools/latest/bin/sdkmanager --list 2>/dev/null | grep -o 'build-tools;{sdk}\\.[0-9.]*' | sort -V | tail -1")
    bt = listing["out"].strip()
    if bt:
        need.append(bt)
    have = {p.name for p in (SDK / "platforms").glob("android-*")} if (SDK / "platforms").exists() else set()
    if f"android-{sdk}" not in have or (bt and not (SDK / "build-tools" / bt.split(";")[1]).exists()):
        cmd = f"yes | {SDK}/cmdline-tools/latest/bin/sdkmanager {' '.join(need)}"
        r = sh(cmd, timeout=1800)
        return r
    return None


def fetch_repo(task, dest):
    repo = task["repository"]
    owner, name = repo.get("owner"), repo.get("name")
    if not owner or not name:  # some tasks only carry the url
        m = re.match(r"https?://github\.com/([^/]+)/([^/#]+?)(?:\.git)?/?$", repo.get("url") or "")
        owner = owner or m.group(1)
        name = name or m.group(2)
    sha = task["before_commit"]["sha"]
    url = f"https://codeload.github.com/{owner}/{name}/tar.gz/{sha}"
    tmp = Path(tempfile.mkdtemp(prefix="repo-"))
    tarball = tmp / "repo.tar.gz"
    urllib.request.urlretrieve(url, tarball)
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tarball) as tf:
        tf.extractall(tmp / "x")
    inner = [p for p in (tmp / "x").iterdir()][0]
    for item in inner.iterdir():
        shutil.move(str(item), dest / item.name)
    shutil.rmtree(tmp, ignore_errors=True)


def apply_patch(project, patch_path, exclude_tests=False):
    """Apply a patch the way the reference harness does.

    GNU patch(1) cannot create the GIT binary hunks that five of the dataset's
    test.patch files contain, and it applies whatever hunks it can while returning
    rc=1 -- so a partially-applied tree would be graded silently.  `git apply` is
    all-or-nothing and handles binary hunks.
    """
    pf = str(Path(patch_path).resolve())
    ex = ""
    if exclude_tests:
        # the reference harness refuses to let the model edit the graded tests
        ex = ("--exclude='**/androidTest/*' --exclude='**/test/*' --exclude='**/testDemo/*' "
              "--exclude='**/*Test.kt' --exclude='**/*Test.java' --exclude='**/*Tests.kt' "
              "--exclude='**/*Tests.java' ")
    r = sh(f"git apply --binary --whitespace=nowarn {ex}{sh_q(pf)}", cwd=project, timeout=600)
    if r["rc"] != 0:
        r2 = sh(f"git apply --binary --3way --whitespace=nowarn {ex}{sh_q(pf)}", cwd=project, timeout=600)
        if r2["rc"] == 0:
            return r2
    return r


def sh_q(s):
    return "'" + str(s).replace("'", "'\\''") + "'"


def ensure_emulator(log):
    r = sh(f"{SDK}/platform-tools/adb devices")
    if re.search(r"emulator-\d+\s+device", r["out"]):
        return True
    if not (SDK / "emulator" / "emulator").exists():
        return False          # no emulator installed: degrade, never raise
    avd_home = Path(os.environ.get("ANDROID_AVD_HOME", os.path.expanduser("~/.android/avd")))
    avd_home.mkdir(parents=True, exist_ok=True)
    android_dir = Path(os.path.expanduser("~/.android"))
    android_dir.mkdir(parents=True, exist_ok=True)
    (android_dir / "repositories.cfg").touch()
    if not (avd_home / "t34.avd").exists():
        sh(f"echo no | {SDK}/cmdline-tools/latest/bin/avdmanager create avd -n t34 "
           f"-k 'system-images;android-34;google_apis;x86_64' --force", timeout=600)
    e = dict(os.environ)
    e["ANDROID_I_WANT_MY_TCG"] = "yes"
    e["ANDROID_HOME"] = str(SDK)
    e["ANDROID_SDK_ROOT"] = str(SDK)
    e["ANDROID_AVD_HOME"] = str(avd_home)
    # the emulator hard-requires a writable XDG_RUNTIME_DIR (it writes /run/user/<uid>/avd/running)
    xdg = Path(os.environ.get("TMPDIR", "/tmp")) / "xdg"
    xdg.mkdir(parents=True, exist_ok=True)
    os.chmod(xdg, 0o700)
    e["XDG_RUNTIME_DIR"] = str(xdg)
    e["PATH"] = f"{SDK}/platform-tools:{SDK}/emulator:" + e["PATH"]
    logf = open(LOGDIR / "emulator.log", "a")
    subprocess.Popen(
        [f"{SDK}/emulator/emulator", "-avd", "t34", "-no-window", "-no-audio",
         "-no-snapshot", "-no-boot-anim", "-gpu", "swiftshader_indirect",
         "-accel", "off", "-memory", "4096", "-cores", "2", "-no-metrics"],
        env=e, stdout=logf, stderr=logf, start_new_session=True)
    for _ in range(60):  # TCG boot takes ~8 min; allow 20
        time.sleep(20)
        r = sh(f"{SDK}/platform-tools/adb shell getprop sys.boot_completed 2>/dev/null | tr -d '\r'")
        if r["out"].strip() == "1":
            return True
    return False


def collect_patch(tid, out):
    dest = WORK / tid
    sh("git add -A", cwd=dest, timeout=600)
    d = sh("git diff --cached --binary", cwd=dest, timeout=600)
    Path(out).write_text(d["out"])
    return {"task": tid, "patch_bytes": len(d["out"]), "path": out,
            "files": len([l for l in d["out"].splitlines() if l.startswith("diff --git")])}


def prepare(tid):
    task = load_task(tid)
    dest = WORK / tid
    LOGDIR.mkdir(exist_ok=True, parents=True)
    if (dest / ".prepared").exists():
        return {"task": tid, "status": "already_prepared"}
    shutil.rmtree(dest, ignore_errors=True)
    fetch_repo(task, dest)
    fix_gradle_wrapper(dest)
    # NOTE: test.patch is deliberately NOT applied here.  The reference harness
    # gives the model a tree WITHOUT the held-out tests and only applies them at
    # grading time, after the model's patch; otherwise the agent can edit the very
    # tests it is graded on.
    r = {"rc": 0, "out": "test.patch deferred to grading"}
    write_gradle_props(dest)
    # make it a git repo so we can diff the agent's changes and new files
    sh("git init -q && git add -A && git -c user.email=a@b -c user.name=bench commit -qm base",
       cwd=dest, timeout=600)
    # spotless-style plugins hard-require a remote-tracking ref ('No such reference
    # origin/master'); a tarball checkout has none, so synthesise a plausible one.
    sh("git update-ref refs/remotes/origin/master HEAD && "
       "git symbolic-ref refs/remotes/origin/HEAD refs/remotes/origin/master",
       cwd=dest, timeout=120)
    sdk_r = ensure_sdk(task)
    e = env_for(task)
    for c in task.get("commands", {}).get("before_build") or []:
        sh(c, cwd=dest, env=e, timeout=900,
           log=str(LOGDIR / f"{tid}.beforebuild.log"))
    build = task.get("commands", {}).get("build") or []
    outs = []
    # ME_SKIP_BUILD: grading only.  The test command recompiles everything anyway,
    # so the agent-facing build step is pure duplicated wall-clock.
    if not os.environ.get("ME_SKIP_BUILD"):
        for i, c in enumerate(build):
            c = c + " -Dorg.gradle.workers.max=4 --no-daemon" + jdk_prop()
            outs.append(sh(c, cwd=dest, env=e, timeout=3600,
                           log=str(LOGDIR / f"{tid}.build{i}.log")))
    (dest / ".prepared").write_text("1")
    return {"task": tid, "patch_rc": r["rc"], "patch_out": r["out"][-800:],
            "sdk": (sdk_r or {}).get("rc"), "build": [{k: o[k] for k in ("cmd", "rc", "secs")} for o in outs],
            "build_tail": outs[-1]["out"][-1500:] if outs else ""}


TEST_NAME_RE = r"^\w+#Test"


def _test_patch_kinds(tid):
    """Which test source sets the held-out test.patch touches.

    The file layout is the only reliable signal for old-style criteria
    ('Test foo(com.x.Bar)'), where the name does not say whether the graded test
    is a JVM test or an instrumented one.
    """
    f = TASKS / tid / "test.patch"
    if not f.exists():
        return set()
    txt = f.read_text(errors="replace")
    kinds = set()
    for p in re.findall(r"^\+\+\+ b/(.+)$", txt, re.M):
        if "/androidTest/" in p or p.startswith("androidTest/"):
            kinds.add("android")
        elif ("/test/" in p or "/commonTest/" in p or "/jvmTest/" in p
              or "/unitTest/" in p or "/testDebug/" in p):
            kinds.add("unit")
    return kinds


def scope_for(task, tid=None):
    """Which command family the acceptance criteria actually need.

    Most tasks ship an `android_test` command even when every graded test is a JVM
    unit test; running connectedDebugAndroidTest for those costs 30-60 min of TCG
    emulation and cannot change the score.  New-style criteria say it outright via
    the `connected...` task prefix; old-style ones do not, so fall back to the file
    layout of the held-out test.patch.
    """
    ac = task.get("acceptance_criteria") or {}
    crit = (ac.get("fail_to_pass") or []) + (ac.get("pass_to_pass") or [])
    if not crit:
        return "all"
    android_name = any(c.startswith("connected") for c in crit)
    unit_name = any(not c.startswith("connected") for c in crit)
    if android_name:
        return "all" if unit_name else "android"
    kinds = _test_patch_kinds(tid) if tid else set()
    if kinds == {"android"}:
        return "android"
    if kinds == {"unit"}:
        return "unit"
    return "all"


def _norm(t):
    return re.sub(r"ComposableLambdaImpl@[a-zA-Z0-9]+(?=\))", "ComposableLambdaImpl", t)


def parse_dump(path, strip_task=False):
    passed, failed = set(), set()
    p = Path(path)
    if not p.exists():
        return passed, failed
    for line in p.read_text(errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            j = json.loads(line)
        except json.JSONDecodeError:
            continue
        t = _norm(j.get("test", ""))
        if strip_task and re.match(TEST_NAME_RE, t):
            t = t.partition("#")[2]
        (passed if j.get("status") == "SUCCESS" else failed).add(t)
    return passed, failed


def parse_android_xml(project, passed, failed, strip_task=False):
    for d in Path(project).glob("**/androidTest-results/connected"):
        for xml in d.glob("**/*.xml"):
            try:
                root = ET.parse(xml).getroot()
            except ET.ParseError:
                continue
            flavor = ""
            props = root.find("properties")
            if props is not None:
                for pr in props.findall("property"):
                    if pr.get("name") == "flavor":
                        flavor = pr.get("value") or ""
            task_name = f"connected{flavor.capitalize()}DebugAndroidTest"
            for tc in root.iter("testcase"):
                body = f"Test {tc.get('name')}({tc.get('classname')})"
                name = body if strip_task else f"{task_name}#{body}"
                if tc.find("failure") is not None:
                    failed.add(name)
                elif tc.find("skipped") is None:
                    passed.add(name)
    return passed, failed


def _grade_result(tid, passed, failed, must, runs, status, extra=None):
    failed = set(failed) - set(passed)
    missing = sorted(set(must) - set(passed))
    broke = sorted(set(must) & failed)
    ok = (not missing) and (not broke)
    if not must:
        ok = not failed and all(r.get("rc") == 0 for r in runs)
    out = {"task": tid, "passed": len(passed), "failed": len(failed), "must": len(must),
           "missing": missing[:10], "missing_count": len(missing),
           "broke": broke[:10], "broke_count": len(broke),
           "score": 1.0 if ok else 0.0, "status": status, "runs": runs}
    if extra:
        out.update(extra)
    return out


def run_tests(tid, patch=None, scope="auto", check_build=None):
    task = load_task(tid)
    # ME_SCOPE_OVERRIDE lets a study grade only the command family its registered
    # outcome needs (e.g. unit-only for tasks whose fail_to_pass are JVM tests but
    # whose pass_to_pass also carries device tests).
    ov = os.environ.get("ME_SCOPE_OVERRIDE")
    if ov in ("unit", "android", "all"):
        scope = ov
    elif scope == "auto":
        scope = scope_for(task, tid)
    dest = WORK / tid
    if not dest.exists():
        return {"task": tid, "error": "not prepared"}
    LOGDIR.mkdir(exist_ok=True, parents=True)
    e = env_for(task)
    serial = os.environ.get("ME_ANDROID_SERIAL", "")
    if serial:
        e["ANDROID_SERIAL"] = serial

    ac = task.get("acceptance_criteria") or {}
    f2p = [_norm(x) for x in (ac.get("fail_to_pass") or [])]
    p2p = [_norm(x) for x in (ac.get("pass_to_pass") or [])]
    must = set(f2p + p2p)
    old_fashioned = not ((f2p and re.match(TEST_NAME_RE, f2p[0])) or (p2p and re.match(TEST_NAME_RE, p2p[0])))
    extra = {"old_fashioned": old_fashioned, "scope": scope, "p2p": len(set(p2p)), "f2p": len(set(f2p))}
    # ME_F2P_ONLY scores only the tests the PR is supposed to make pass; use it when
    # pass_to_pass cannot be executed in this environment (device tests without KVM)
    # and report the p2p component separately rather than silently zeroing the task.
    if os.environ.get("ME_F2P_ONLY") and f2p:
        must = set(f2p)
        extra["f2p_only"] = True

    # grade a pristine tree so a stale work dir can never leak into the score
    sh("git reset --hard -q && git clean -fdq", cwd=dest, timeout=900)

    # 1. the model's patch, with the graded tests excluded (reference semantics)
    if patch:
        ap = apply_patch(dest, patch, exclude_tests=True)
        if ap["rc"] != 0:
            return _grade_result(tid, set(), set(), must,
                                 [{"cmd": "apply-agent-patch", "rc": ap["rc"], "secs": ap["secs"],
                                   "tail": ap["out"][-800:]}],
                                 "AGENT_FAILED_TO_APPLY_PATCH", extra)

    # 2. the held-out tests -- applied only now, after the model's patch
    tp = apply_patch(dest, TASKS / tid / "test.patch")
    if tp["rc"] != 0:
        return _grade_result(tid, set(), set(), must,
                             [{"cmd": "apply-test-patch", "rc": tp["rc"], "secs": tp["secs"],
                               "tail": tp["out"][-800:]}],
                             "INFRA_TEST_PATCH_FAILED", extra)

    # 3. the model's tree must still compile, as in the reference harness
    if check_build is None:
        check_build = not os.environ.get("ME_SKIP_BUILD")
    if check_build:
        for i, c in enumerate(task.get("commands", {}).get("build") or []):
            nbc_build = " --no-build-cache" if os.environ.get("ME_NO_BUILD_CACHE") else ""
            b = sh(c + " -Dorg.gradle.workers.max=8 --no-daemon" + nbc_build, cwd=dest, env=e,
                   timeout=10000, log=str(LOGDIR / f"{tid}.buildgate{i}.log"))
            if b["rc"] != 0:
                return _grade_result(tid, set(), set(), must,
                                     [{"cmd": "build-gate", "rc": b["rc"], "secs": b["secs"],
                                       "tail": b["out"][-800:]}],
                                     "AGENT_FAILED_BUILD", extra)

    cmds = []
    if scope in ("all", "unit"):
        cmds += task.get("commands", {}).get("unit_test") or []
    if scope in ("all", "android"):
        android = task.get("commands", {}).get("android_test") or []
        ready = True
        if android and not serial:
            ready = ensure_emulator(None)
        elif android and serial:
            ready = serial in sh(f"{SDK}/platform-tools/adb devices").get("out", "")
        if android and not ready:
            e["__EMU_FAILED"] = "1"
        cmds += android
    extra["emulator_failed"] = bool(e.get("__EMU_FAILED"))

    # the reference harness retries the suite and unions what passed on any attempt
    attempts = int(os.environ.get("ME_TEST_RETRIES", "3"))
    passed, failed, runs = set(), set(), []
    for attempt in range(attempts):
        for idx, c in enumerate(cmds):
            dump = LOGDIR / f"{tid}.a{attempt}.{idx}.jsonl"
            if dump.exists():
                dump.unlink()   # the dump appends; stale rows would be read as this run
            nw = os.environ.get("ME_GRADLE_WORKERS", "4")
            nbc = " --no-build-cache" if os.environ.get("ME_NO_BUILD_CACHE") else ""
            full = (f"{c} -Pandroid.bench.test.log.file.path={dump} "
                    f"--init-script={INIT_SCRIPT} --rerun-tasks -Dorg.gradle.workers.max={nw}{nbc}")
            r = sh(full, cwd=dest, env=e, timeout=10000,
                   log=str(LOGDIR / f"{tid}.a{attempt}.test{idx}.log"))
            p, f = parse_dump(dump, old_fashioned)
            passed |= p
            failed |= f
            runs.append({"attempt": attempt, "cmd": c[:120], "rc": r["rc"], "secs": r["secs"],
                         "passed": len(p), "failed": len(f), "tail": r["out"][-800:]})
        passed, failed = parse_android_xml(dest, passed, failed, old_fashioned)
        failed = failed - passed
        if must and not (must - passed) and not (must & failed):
            break

    return _grade_result(tid, passed, failed, must, runs, "OK", extra)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="op", required=True)
    p1 = sub.add_parser("prepare"); p1.add_argument("task")
    p2 = sub.add_parser("test"); p2.add_argument("task")
    p2.add_argument("--patch", default=None); p2.add_argument("--scope", default="auto",
                                                              choices=["auto", "all", "unit", "android"])
    p3 = sub.add_parser("list"); p3.add_argument("--filter", default="all")
    p4 = sub.add_parser("diff"); p4.add_argument("task"); p4.add_argument("--out", required=True)
    a = ap.parse_args()
    if a.op == "prepare":
        print(json.dumps(prepare(a.task), ensure_ascii=False, indent=2))
    elif a.op == "test":
        print(json.dumps(run_tests(a.task, a.patch, a.scope), ensure_ascii=False, indent=2))
    elif a.op == "diff":
        print(json.dumps(collect_patch(a.task, a.out), ensure_ascii=False, indent=2))
    else:
        out = []
        for d in sorted(TASKS.iterdir()):
            if not (d / "task.yaml").is_file():
                continue
            t = yaml.safe_load((d / "task.yaml").read_text())
            instr = bool(t.get("commands", {}).get("android_test"))
            kind = "android" if instr else "unit"
            if a.filter in ("all", kind):
                out.append({"task": d.name, "kind": kind,
                            "estimate": t.get("time_estimate"), "sdk": t["before_commit"].get("target_sdk")})
        print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
