#!/usr/bin/env python3
"""Merge per-app task-blind crawl fragments into clean_crawl_map.json and validate."""
import argparse
import hashlib
import json
from collections import deque
from pathlib import Path

APPS = [
    "aegis", "antennapod", "calendar", "feeder", "forecastie", "gallery", "markor",
    "newpipe", "nextcloudnews", "notes", "owncloud", "privacynotes", "transistor",
    "tusky", "uhabits", "vinyl",
]
ALLOWED_OPS = {"tap_text", "tap_cd", "tap_id"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True, help="directory containing per-app part dirs or json files")
    ap.add_argument("--out", required=True)
    ap.add_argument("--require-all", action="store_true")
    ap.add_argument("--expect-count", type=int, default=0)
    ap.add_argument("--allow-smoke", action="store_true")
    args = ap.parse_args()

    root = Path(args.root)
    fragments = {}
    manifests = {}
    for p in sorted(root.rglob("*.map.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        for app, m in d.items():
            if app in fragments:
                raise SystemExit(f"duplicate fragment for app {app}: {p}")
            fragments[app] = m
    for p in sorted(root.rglob("*.crawl_manifest.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        manifests[d["app"]] = d

    missing = [a for a in APPS if a not in fragments]
    if args.require_all and missing:
        raise SystemExit(f"missing crawl fragments for apps: {missing}")
    if args.expect_count and len(fragments) != args.expect_count:
        raise SystemExit(f"fragment count {len(fragments)} != expected {args.expect_count}")

    combined = {}
    per_app_stats = {}
    total_pages = total_edges = 0
    for app in sorted(fragments):
        m = fragments[app]
        assert set(m.keys()) >= {"entry", "pages", "edges"}, app
        entry = m["entry"]
        pages_in = m["pages"]
        assert entry in pages_in, f"{app}: entry {entry} missing from pages"
        clean_pages = {}
        for pid, p in pages_in.items():
            assert p.get("terminal") is False, f"{app}/{pid}: terminal flag must be false"
            assert isinstance(p.get("activity"), str) and p["activity"], f"{app}/{pid}: missing activity"
            assert isinstance(p.get("label"), str) and p["label"], f"{app}/{pid}: missing label"
            clean_pages[pid] = {
                "activity": p["activity"],
                "anchor": None,
                "label": p["label"],
                "texts": list(p.get("texts") or []),
                "cds": list(p.get("cds") or []),
                "ids": list(p.get("ids") or []),
                "terminal": False,
                "package": p.get("package", ""),
            }

        edge_seen = set()
        clean_edges = []
        adj = {}
        for e in m["edges"]:
            fr, to, op, val = e.get("from"), e.get("to"), e.get("op"), e.get("value")
            assert fr in clean_pages and to in clean_pages, f"{app}: edge endpoint missing: {e}"
            assert op in ALLOWED_OPS, f"{app}: disallowed op {op}"
            assert isinstance(val, str) and val, f"{app}: empty edge value"
            if fr == to or (fr, to) in edge_seen:
                continue
            edge_seen.add((fr, to))
            clean_edges.append({"from": fr, "to": to, "op": op, "value": val})
            adj.setdefault(fr, []).append(to)

        # BFS reachability from entry over verified edges
        reach = {entry}
        dq = deque([entry])
        while dq:
            u = dq.popleft()
            for v in adj.get(u, []):
                if v not in reach:
                    reach.add(v)
                    dq.append(v)

        final_pages = {entry: clean_pages[entry]}
        for k, v in clean_pages.items():
            if k in reach and k != entry:
                final_pages[k] = v
        final_edges = [e for e in clean_edges if e["from"] in reach and e["to"] in reach]

        acts = sorted({p["activity"] for p in final_pages.values()})
        combined[app] = {"entry": entry, "pages": final_pages, "edges": final_edges}
        per_app_stats[app] = {
            "pages": len(final_pages), "edges": len(final_edges), "activities": len(acts),
            "crawl_manifest": manifests.get(app, {}),
        }
        total_pages += len(final_pages)
        total_edges += len(final_edges)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    map_path = out / "clean_crawl_map.json"
    raw = (json.dumps(combined, ensure_ascii=False, indent=1) + "\n").encode("utf-8")
    map_path.write_bytes(raw)
    map_sha = hashlib.sha256(raw).hexdigest()
    meta = {
        "map_sha256": map_sha,
        "app_count": len(combined),
        "missing_apps": missing,
        "total_pages": total_pages,
        "total_edges": total_edges,
        "per_app": per_app_stats,
        "construction": "automated UI crawl on GHA emulators; zero task/reference/oracle access; all terminal flags false",
    }
    (out / "clean_crawl_map_meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in meta.items() if k != "per_app"}, ensure_ascii=False, indent=1))
    for app, s in sorted(per_app_stats.items()):
        print(f"  {app:14s}: pages={s['pages']:3d} edges={s['edges']:3d} activities={s['activities']:2d}")


if __name__ == "__main__":
    main()
