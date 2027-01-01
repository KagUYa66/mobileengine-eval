#!/usr/bin/env bash
# Emulator body for task-blind UI crawl. Only apps.py, uilib.py and crawl_ui_map.py are in work_root.
set -euo pipefail

adb devices
adb shell settings put system screen_off_timeout 2147483647 || true
adb shell settings put global window_animation_scale 0 || true
adb shell settings put global transition_animation_scale 0 || true
adb shell settings put global animator_duration_scale 0 || true
adb shell svc power stayon true || true

mkdir -p "$CRAWL_OUT"
adb install -r -t -g "$APK"
python3 "$CRAWL_WORK/crawl_ui_map.py" \
  --app "$APP" \
  --lib-dir "$CRAWL_WORK/app_lib" \
  --work-root "$CRAWL_WORK" \
  --out "$CRAWL_OUT" \
  --serial emulator-5554 \
  --budget-seconds "$BUDGET_SECONDS" \
  --max-pages "$MAX_PAGES" \
  --max-per-page "$MAX_PER_PAGE"
