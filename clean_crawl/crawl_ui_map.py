#!/usr/bin/env python3
"""Task-blind UI crawl map builder for MobileEngine.

Runs on a GHA emulator. The input directory contains ONLY crawl_ui_map.py plus
apps.py and uilib.py (app-level package/entry/prep metadata and UI primitives).
This script never reads task specifications, fixtures, reference actions, or
oracle files, and refuses to start if any are present in its work root.

Output per app matches map_runner.py's expected schema:
  {app: {entry: <pid>, pages: {pid: {activity, anchor, label, texts, cds, package, terminal}},
         edges: [{from, to, op, value}, ...]}}
All pages have terminal=False and all crawl edges are empirically executed on the
device to verify a transition before being recorded.
"""
import argparse
import hashlib
import json
import os
import re
import sys
import time
from collections import deque
from pathlib import Path

BLACKLIST_SUBSTR = (
    "delete", "erase", "factory reset", "uninstall", "remove all", "clear all",
    "clear data", "clear cache", "sign out", "log out", "remove account",
    "reset app", "reset settings", "reset to", "wipe", "destroy",
)
GENERIC_TAP_IDS = {
    "toolbar", "action_bar", "actionbar", "content", "container", "root",
    "main_content", "drawer_layout", "viewpager", "pager", "recycler_view",
    "list", "content_frame", "fragment_container", "decor_content_parent",
}
CHROME_CDS = {
    "navigate up", "more options", "open navigation drawer", "open drawer",
    "close navigation drawer", "back", "close", "collapse",
}
ONBOARD_LABELS = (
    "Allow", "While using the app", "ALLOW", "While using the app",
    "Next", "NEXT", "Skip", "SKIP", "Done", "DONE", "Got it", "START", "Start",
    "Continue", "CONTINUE", "Get started", "GET STARTED", "Okay", "OK",
)
TIME_RE = re.compile(r"^\d{1,2}:\d{2}(:\d{2})?(\s*(am|pm|AM|PM))?$")
NUMERIC_RE = re.compile(r"^[\d\s.,:/%+\-–—()#°]+$")


def is_stable_text(s):
    s = (s or "").strip()
    if not s or len(s) < 2 or len(s) > 60:
        return False
    if TIME_RE.match(s) or NUMERIC_RE.match(s):
        return False
    if not re.search(r"[A-Za-z]", s):
        return False
    return True


def parse_bounds(b):
    m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", b or "")
    if not m:
        return None
    return tuple(int(x) for x in m.groups())


def is_visible(n):
    return n.get("visible-to-user") != "false"


def node_matches_op(n, op, value):
    if op == "tap_text":
        return (n.get("text") or "").strip() == value
    if op == "tap_cd":
        return (n.get("content-desc") or "").strip() == value
    if op == "tap_id":
        rid = n.get("resource-id") or ""
        return rid.endswith(":id/" + value) or rid == value
    return False


def count_op_matches(root, op, value, U):
    return sum(1 for n in U.nodes(root) if is_visible(n) and node_matches_op(n, op, value))


class Crawler:
    def __init__(self, app, serial, lib_dir, budget_seconds, max_pages, max_per_page):
        os.environ["ME_DUMP_BUDGET"] = "20"
        os.environ["ME_DUMP_TIMEOUT"] = "8"
        os.environ["ME_DUMP_RETRIES"] = "2"
        sys.path.insert(0, str(lib_dir))
        import apps as A
        import uilib as U
        self.A, self.U = A, U
        self.app = app
        self.serial = serial
        self.budget_seconds = budget_seconds
        self.max_pages = max_pages
        self.max_per_page = max_per_page
        self.t0 = time.time()

        cfg = A.APPS[app]
        self.cfg = cfg
        self.pkg = U.installed_package(serial, cfg["pkg"])
        self.entry_comp = cfg["entry"]

        self.pages = {}          # pid -> public page dict
        self.meta = {}           # pid -> {"sig_texts": set, "sig_cds": set, "path": [...], "activity_short": str}
        self.pid_by_key = {}     # exact signature key -> pid
        self.edges = []
        self.edge_keys = set()
        self.stats = {
            "taps_executed": 0, "edges_recorded": 0, "backtracks_root": 0,
            "replay_failures": 0, "skipped_blacklist": 0, "skipped_nonunique": 0,
            "external_app_backs": 0, "expanded_pages": 0,
        }

    def elapsed(self):
        return time.time() - self.t0

    def time_left(self, reserve=15):
        return (self.t0 + self.budget_seconds) - time.time() > reserve

    @staticmethod
    def sha256_file(p):
        return hashlib.sha256(Path(p).read_bytes()).hexdigest()

    def foreground_full_cls(self):
        comp = self.U.foreground_activity(self.serial) or ""
        if "/" in comp:
            p, cls = comp.split("/", 1)
            if cls.startswith("."):
                cls = p + cls
            return p, cls
        return self.pkg, comp

    def activity_short(self, full_cls):
        return (full_cls or self.pkg).split(".")[-1]

    def safe_dump(self, tries=3):
        last = None
        for k in range(tries):
            try:
                return self.U.dump(self.serial)
            except Exception as e:
                last = e
                print(f"[crawl] safe_dump retry {k+1}: {type(e).__name__} {str(e)[:120]}", flush=True)
                try:
                    self.U.adb(self.serial, "shell", "pkill", "-f", "uiautomator", timeout=10)
                except Exception:
                    pass
                time.sleep(1.2)
        raise RuntimeError(f"safe_dump failed after {tries} tries: {last}")

    def snapshot(self):
        root = self.safe_dump()
        _, full_cls = self.foreground_full_cls()
        return root, full_cls

    def extract_features(self, root, full_cls):
        texts, cds, ids = [], [], []
        seen_t, seen_cd, seen_id = set(), set(), set()
        for n in self.U.nodes(root):
            if not is_visible(n):
                continue
            b = parse_bounds(n.get("bounds"))
            if b and b[1] < 50:
                continue
            t = (n.get("text") or "").strip()
            cd = (n.get("content-desc") or "").strip()
            rid = n.get("resource-id") or ""
            if is_stable_text(t) and t not in seen_t:
                seen_t.add(t)
                texts.append(t)
            if is_stable_text(cd) and cd.lower() not in CHROME_CDS and cd not in seen_cd:
                seen_cd.add(cd)
                cds.append(cd)
            if rid and ":id/" in rid:
                suffix = rid.split(":id/", 1)[1]
                if suffix and suffix not in seen_id and not rid.startswith("android:id/"):
                    seen_id.add(suffix)
                    ids.append(suffix)
        # Signature uses ONLY digit-free stable labels (immune to counters, dates, timestamps, versions).
        sig_text_list = [t for t in texts if not re.search(r"\d", t)]
        sig_cd_list = [c for c in cds if not re.search(r"\d", c)]
        ordered_texts = sig_text_list + [t for t in texts if re.search(r"\d", t)]
        short_act = self.activity_short(full_cls)
        label_parts = [short_act] + ordered_texts[:4]
        if len(ordered_texts) < 3 and cds:
            label_parts += cds[:3]
        label = " | ".join(label_parts)[:150]
        return {
            "activity": full_cls,
            "label": label,
            "texts": ordered_texts[:8],
            "cds": cds[:6],
            "ids": ids[:8],
            "sig_texts": set(sig_text_list[:25]),
            "sig_cds": set(sig_cd_list[:20]),
        }

    def signature_key(self, feat):
        return (feat["activity"], tuple(sorted(feat["sig_texts"])), tuple(sorted(feat["sig_cds"])))

    def match_page(self, root, full_cls):
        f = self.extract_features(root, full_cls)
        key = self.signature_key(f)
        if key in self.pid_by_key:
            return self.pid_by_key[key]
        # fuzzy merge to absorb snackbars / minor dynamic text changes on the same activity
        best_pid, best_j = None, 0.0
        for pid, m in self.meta.items():
            if m["activity"] != f["activity"]:
                continue
            a, b = f["sig_texts"], m["sig_texts"]
            if not a and not b:
                continue
            j = len(a & b) / max(1, len(a | b))
            if j >= 0.88 and j > best_j:
                best_pid, best_j = pid, j
        return best_pid

    def make_pid(self, feat):
        short_act = self.activity_short(feat["activity"])
        if short_act not in self.pages:
            return short_act
        slug_src = next((t for t in feat["texts"] if is_stable_text(t)), None)
        if slug_src:
            slug = re.sub(r"[^a-z0-9]+", "_", slug_src.lower()).strip("_")[:22]
            cand = f"{short_act}::{slug}"
            if slug and cand not in self.pages:
                return cand
        i = 2
        while f"{short_act}::p{i}" in self.pages:
            i += 1
        return f"{short_act}::p{i}"

    def add_page(self, pid, feat, path):
        self.pages[pid] = {
            "activity": feat["activity"],
            "anchor": None,
            "label": feat["label"],
            "texts": feat["texts"],
            "cds": feat["cds"],
            "ids": feat["ids"],
            "terminal": False,
            "package": self.pkg,
        }
        self.meta[pid] = {
            "sig_texts": feat["sig_texts"], "sig_cds": feat["sig_cds"],
            "activity": feat["activity"], "path": list(path),
        }
        self.pid_by_key[self.signature_key(feat)] = pid

    def add_edge(self, src, dst, op, value):
        if src == dst or (src, dst) in self.edge_keys:
            return
        self.edges.append({"from": src, "to": dst, "op": op, "value": value})
        self.edge_keys.add((src, dst))
        self.stats["edges_recorded"] += 1

    def find_node_by_op(self, root, op, value):
        if op == "tap_text":
            return self.U.find_label(root, value)
        if op == "tap_cd":
            return self.U.find_content_desc(root, value)
        if op == "tap_id":
            return self.U.find_id_suffix(root, value)
        return None

    def tap_locator(self, op, value, retries=2, root=None):
        for attempt in range(retries):
            r = root if (root is not None and attempt == 0) else None
            if r is None:
                try:
                    r = self.safe_dump(tries=2)
                except Exception:
                    time.sleep(0.6)
                    continue
            n = self.find_node_by_op(r, op, value)
            if n is not None:
                self.U.tap(self.serial, n)
                self.stats["taps_executed"] += 1
                time.sleep(0.3)
                return True
            time.sleep(0.5)
        return False

    def dismiss_system_dialogs(self):
        for _ in range(4):
            try:
                root = self.safe_dump(tries=1)
            except Exception:
                return
            rpkg = root.get("package") or ""
            if "permissioncontroller" not in rpkg and "packageinstaller" not in rpkg:
                return
            for lbl in ("Allow", "While using the app", "ALLOW", "OK", "Done"):
                n = self.U.find_label(root, lbl)
                if n is not None:
                    self.U.tap(self.serial, n)
                    time.sleep(1.0)
                    break
            else:
                self.U.back(self.serial)
                time.sleep(0.8)

    def go_root(self):
        self.U.adb(self.serial, "shell", "am", "force-stop", self.pkg, timeout=30)
        time.sleep(0.6)
        self.U.launch_app(self.serial, self.pkg, self.entry_comp, reset=False,
                          resolve=not self.cfg.get("no_resolve", False))
        time.sleep(1.8)
        self.dismiss_system_dialogs()
        if not self.cfg.get("prep_lands") and not self.U.activity_matches(self.serial, self.entry_comp):
            self.U.launch_app(self.serial, self.pkg, self.entry_comp, reset=False,
                              resolve=not self.cfg.get("no_resolve", False))
            time.sleep(1.2)
        self.stats["backtracks_root"] += 1

    def restore_pid(self, pid, entry_pid):
        if pid == entry_pid:
            self.go_root()
            root, cls = self.snapshot()
            self.last_state = (root, cls)
            cur = self.match_page(root, cls)
            return cur == pid
        for _attempt in range(2):
            self.go_root()
            ok = True
            for op, value in self.meta[pid]["path"]:
                if not self.time_left(5) or not self.tap_locator(op, value):
                    ok = False
                    break
            if not ok:
                continue
            time.sleep(1.0)
            root, cls = self.snapshot()
            self.last_state = (root, cls)
            if self.match_page(root, cls) == pid:
                return True
        self.stats["replay_failures"] += 1
        return False

    def back_to_pid(self, pid):
        for _ in range(2):
            self.U.back(self.serial)
            time.sleep(0.4)
            root, cls = self.snapshot()
            self.last_state = (root, cls)
            if self.match_page(root, cls) == pid:
                return True
        return False

    def candidates(self, root):
        all_nodes = [n for n in self.U.nodes(root) if is_visible(n)]
        out = []
        seen = set()
        for idx, n in enumerate(all_nodes):
            b = parse_bounds(n.get("bounds"))
            if not b:
                continue
            x1, y1, x2, y2 = b
            if x2 - x1 < 8 or y2 - y1 < 8 or y1 < 50 or y1 > 2260:
                continue
            cls = n.get("class") or ""
            if "EditText" in cls:
                continue
            clickable = n.get("clickable") == "true"
            t = (n.get("text") or "").strip()
            cd = (n.get("content-desc") or "").strip()
            rid = n.get("resource-id") or ""
            # Prefer human-readable tap_text / tap_cd locators over resource-id taps.
            locs = []
            if is_stable_text(t):
                if count_op_matches(root, "tap_text", t, self.U) == 1:
                    locs.append((0, "tap_text", t))
            if is_stable_text(cd):
                if count_op_matches(root, "tap_cd", cd, self.U) == 1:
                    locs.append((1, "tap_cd", cd))
            is_container_cls = any(k in cls for k in ("Layout", "ScrollView", "ViewPager", "ViewGroup", "DrawerLayout", "RecyclerView", "Toolbar"))
            if not t and not cd and is_container_cls:
                continue
            if ":id/" in rid and not rid.startswith("android:id/"):
                suffix = rid.split(":id/", 1)[1]
                if suffix and re.search(r"[A-Za-z]", suffix) and len(suffix) >= 4 and suffix.lower() not in GENERIC_TAP_IDS:
                    if count_op_matches(root, "tap_id", suffix, self.U) == 1:
                        locs.append((2, "tap_id", suffix))
            if not locs:
                continue
            # pick best locator for this element, then deduplicate by (op, value)
            locs.sort()
            pref, op, value = locs[0]
            non_short = 1 if (pref == 0 and (len(value) > 28 or re.search(r"[\U00010000-\U0010ffff]", value) or "watching" in value.lower())) else 0
            low = (t + " " + cd + " " + value).lower()
            if any(bad in low for bad in BLACKLIST_SUBSTR):
                self.stats["skipped_blacklist"] += 1
                continue
            if (op, value) in seen:
                continue
            seen.add((op, value))
            out.append((pref, non_short, 0 if clickable else 1, idx, op, value))
        out.sort()
        return [(op, v) for _, _, _, _, op, v in out[:self.max_per_page]]

    def normalize_entry(self):
        serial, U, cfg = self.serial, self.U, self.cfg
        A = self.A
        pkg = self.pkg
        A.reset_env(serial)
        cfg["prep"](serial, pkg)
        comp = "%s/%s" % (pkg, self.entry_comp)
        try:
            U.adb(serial, "shell", "am", "start", "-n", comp, timeout=30)
        except Exception:
            pass
        time.sleep(2.5)
        for _ in range(10):
            try:
                root = self.safe_dump(tries=2)
            except Exception:
                time.sleep(1.0)
                continue
            rpkg = root.get("package") or ""
            if "permissioncontroller" in rpkg or "packageinstaller" in rpkg:
                moved = False
                for lbl in ("Allow", "While using the app", "ALLOW", "OK"):
                    n = U.find_label(root, lbl)
                    if n is not None:
                        U.tap(serial, n)
                        time.sleep(1.0)
                        moved = True
                        break
                if not moved:
                    U.back(serial)
                    time.sleep(0.8)
                continue
            act_ok = U.activity_matches(serial, self.entry_comp)
            if act_ok:
                full_texts = " ".join(U.texts(root))
                n_labels = len({(n.get("text") or "").strip() for n in U.nodes(root) if (n.get("text") or "").strip()})
                if n_labels <= 3 and U.find_label(root, "OK") is not None:
                    U.back(serial)
                    time.sleep(1.0)
                    if not U.activity_matches(serial, self.entry_comp):
                        U.adb(serial, "shell", "am", "start", "-n", comp, timeout=30)
                        time.sleep(1.5)
                    continue
                if "Got it" in full_texts and ("full screen" in full_texts.lower() or "swipe down" in full_texts.lower()):
                    n = U.find_label(root, "Got it")
                    if n is not None:
                        U.tap(serial, n)
                        time.sleep(1.2)
                        continue
                return True
            moved = False
            for lbl in ("Got it", "SKIP", "Skip", "NEXT", "Next", "DONE", "Done", "CONTINUE", "Continue"):
                n = U.find_label(root, lbl)
                if n is not None:
                    U.tap(serial, n)
                    time.sleep(1.2)
                    moved = True
                    break
            try:
                U.adb(serial, "shell", "am", "start", "-n", comp, timeout=30)
                time.sleep(1.5 if moved else 2.0)
            except Exception:
                pass
        try:
            U.launch_app(serial, pkg, self.entry_comp, reset=False, resolve=not cfg.get("no_resolve", False))
            time.sleep(2.0)
        except Exception:
            pass
        return U.activity_matches(serial, self.entry_comp)

    def run(self):
        serial, U, pkg = self.serial, self.U, self.pkg
        ok_entry = self.normalize_entry()
        root, cls = self.snapshot()
        entry_feat = self.extract_features(root, cls)
        entry_pid = self.activity_short(self.entry_comp)
        self.add_page(entry_pid, entry_feat, [])
        print(f"[crawl] {self.app} entry_ok={ok_entry} entry_pid={entry_pid} actual_cls={cls} label={entry_feat['label']!r}", flush=True)

        queue = deque([entry_pid])
        queued = {entry_pid}
        passes = {entry_pid: 0}
        tried_map = {entry_pid: set()}
        cur_root, cur_cls = root, cls

        def requeue(p):
            if p not in queued and passes.get(p, 0) < 3:
                queue.append(p)
                queued.add(p)
                return True
            return False

        while queue and self.time_left(25) and len(self.pages) < self.max_pages:
            pid = queue.popleft()
            queued.discard(pid)
            if passes.get(pid, 0) >= 3 or not self.time_left(25):
                continue
            t_r = time.time()
            if self.match_page(cur_root, cur_cls) != pid:
                if not self.restore_pid(pid, entry_pid):
                    passes[pid] = passes.get(pid, 0) + 1
                    print(f"[crawl] +{self.elapsed():.0f}s pass fail for pid={pid} (pass {passes[pid]})", flush=True)
                    requeue(pid)
                    continue
                cur_root, cur_cls = self.last_state
            passes[pid] = passes.get(pid, 0) + 1
            self.stats["expanded_pages"] = self.stats.get("expanded_pages", 0) + 1
            cands_all = self.candidates(cur_root)
            untried = [c for c in cands_all if c not in tried_map.setdefault(pid, set())]
            print(f"[crawl] +{self.elapsed():.0f}s expand pid={pid} pass={passes[pid]} untried={len(untried)}/{len(cands_all)} restore_dt={time.time()-t_r:.1f}s", flush=True)
            if not untried:
                passes[pid] = 99
                continue

            for op, value in untried:
                if not self.time_left(25) or len(self.pages) >= self.max_pages:
                    break
                tried_map[pid].add((op, value))
                step_t = time.time()
                if not self.tap_locator(op, value, retries=1, root=cur_root):
                    try:
                        chk_root, chk_cls = self.snapshot()
                    except Exception:
                        chk_root = None
                    if chk_root is None or self.match_page(chk_root, chk_cls) != pid:
                        if not self.restore_pid(pid, entry_pid):
                            requeue(pid)
                            break
                        cur_root, cur_cls = self.last_state
                    else:
                        cur_root, cur_cls = chk_root, chk_cls
                    continue

                try:
                    root, full_cls = self.snapshot()
                except Exception as e:
                    print(f"[crawl] +{self.elapsed():.0f}s post-tap dump failed: {str(e)[:80]}", flush=True)
                    if not self.restore_pid(pid, entry_pid):
                        requeue(pid)
                        break
                    cur_root, cur_cls = self.last_state
                    continue

                rpkg = root.get("package") or ""
                if rpkg and not rpkg.startswith(self.pkg) and "permissioncontroller" not in rpkg:
                    self.stats["external_app_backs"] += 1
                    self.U.back(serial)
                    time.sleep(0.6)
                    try:
                        root, full_cls = self.snapshot()
                        rpkg = root.get("package") or ""
                    except Exception:
                        if not self.restore_pid(pid, entry_pid):
                            requeue(pid)
                            break
                        cur_root, cur_cls = self.last_state
                        continue
                if "permissioncontroller" in rpkg or "packageinstaller" in rpkg:
                    self.dismiss_system_dialogs()
                    root, full_cls = self.snapshot()

                dst_pid = self.match_page(root, full_cls)
                is_new = False
                if dst_pid is None and len(self.pages) < self.max_pages:
                    feat = self.extract_features(root, full_cls)
                    dst_pid = self.make_pid(feat)
                    new_path = self.meta[pid]["path"] + [(op, value)]
                    self.add_page(dst_pid, feat, new_path)
                    tried_map.setdefault(dst_pid, set())
                    if dst_pid not in queued:
                        queue.append(dst_pid)
                        queued.add(dst_pid)
                    is_new = True
                if dst_pid and dst_pid != pid:
                    self.add_edge(pid, dst_pid, op, value)

                sig_now = self.signature_key(self.extract_features(root, full_cls))
                if dst_pid == pid and self.pid_by_key.get(sig_now) == pid:
                    cur_root, cur_cls = root, full_cls
                else:
                    back_ok = self.back_to_pid(pid) or self.restore_pid(pid, entry_pid)
                    if not back_ok:
                        print(f"[crawl] +{self.elapsed():.0f}s could not return to pid={pid}; requeue for next pass", flush=True)
                        requeue(pid)
                        break
                    cur_root, cur_cls = self.last_state
                self.stats["candidates_tried"] = self.stats.get("candidates_tried", 0) + 1
                print(f"[crawl] +{self.elapsed():.0f}s pid={pid} {op}:{value[:28]!r} -> {dst_pid}{' (new)' if is_new else ''} dt={time.time()-step_t:.1f}s", flush=True)

        # Prune unreachable nodes and nodes never expanded that have broken incoming structure:
        # keep all nodes reachable from entry over recorded verified edges.
        adj = {}
        for e in self.edges:
            adj.setdefault(e["from"], set()).add(e["to"])
        seen = {entry_pid}
        dq = deque([entry_pid])
        while dq:
            u = dq.popleft()
            for v in sorted(adj.get(u, ())):
                if v not in seen:
                    seen.add(v)
                    dq.append(v)
        pages_out = {k: v for k, v in self.pages.items() if k in seen}
        edges_out = [e for e in self.edges if e["from"] in seen and e["to"] in seen]
        # ensure entry comes first in dict order for P00 alias
        ordered_pages = {entry_pid: pages_out[entry_pid]}
        for k in self.pages:
            if k in pages_out and k != entry_pid:
                ordered_pages[k] = pages_out[k]

        app_map = {
            "entry": entry_pid,
            "pages": ordered_pages,
            "edges": edges_out,
        }
        acts = sorted({p["activity"] for p in pages_out.values()})
        manifest = {
            "app": self.app,
            "package": pkg,
            "entry_pid": entry_pid,
            "pages": len(pages_out),
            "edges": len(edges_out),
            "activities": len(acts),
            "elapsed_seconds": round(self.elapsed(), 1),
            "budget_seconds": self.budget_seconds,
            "max_pages": self.max_pages,
            "stats": self.stats,
        }
        return {self.app: app_map}, manifest


def clean_room_guard(work_root):
    bad_names = {"task.json", "reference.json", "oracle.json", "fixture.json",
                 "selection.json", "source_map.json", "tasks.json"}
    found = []
    total = 0
    for p in Path(work_root).rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(work_root).as_posix()
        if rel.startswith("out/") or rel.startswith("runs/"):
            continue
        total += 1
        if p.name in bad_names or "tasks_nav120" in rel or "reference" in p.name.lower():
            found.append(rel)
    if found:
        raise SystemExit(f"CLEAN-ROOM VIOLATION: task/reference/oracle files present: {found[:10]}")
    return {"guard_passed": True, "work_root_files": total, "forbidden_files_found": 0}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--app", required=True)
    ap.add_argument("--lib-dir", required=True, help="directory containing ONLY apps.py and uilib.py")
    ap.add_argument("--work-root", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--serial", default="emulator-5554")
    ap.add_argument("--budget-seconds", type=int, default=1200)
    ap.add_argument("--max-pages", type=int, default=64)
    ap.add_argument("--max-per-page", type=int, default=28)
    args = ap.parse_args()

    guard = clean_room_guard(args.work_root)
    lib_path = Path(args.lib_dir)
    lib_hashes = {name: Crawler.sha256_file(lib_path / name) for name in ("apps.py", "uilib.py")}

    c = Crawler(args.app, args.serial, args.lib_dir, args.budget_seconds,
                args.max_pages, args.max_per_page)
    app_map, manifest = c.run()
    manifest["clean_room_guard"] = guard
    manifest["lib_sha256"] = lib_hashes
    manifest["entry_activity_from_config"] = c.entry_comp

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{args.app}.map.json").write_text(
        json.dumps(app_map, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    (out / f"{args.app}.crawl_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print("CRAWL_SUMMARY " + json.dumps({
        "app": args.app, "pages": manifest["pages"], "edges": manifest["edges"],
        "activities": manifest["activities"], "elapsed": manifest["elapsed_seconds"],
    }), flush=True)


if __name__ == "__main__":
    main()
