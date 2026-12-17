#!/usr/bin/env bash
# At-most-once dispatch, wait, validate, and cool down one independent run.
set -uo pipefail

: "${GH_TOKEN:?missing GitHub token}"
: "${MODEL:?missing model}"
: "${METHOD:?missing method}"
: "${REPEAT:?missing repeat}"
: "${BATCH_ID:?missing batch id}"
: "${TASKS:?missing frozen task list}"
: "${BENCH_REF:?missing benchmark SHA}"
: "${COOLDOWN_SECONDS:=360}"
: "${WORKFLOW_REF:?missing workflow ref}"
: "${WORKFLOW_SHA:?missing workflow SHA}"
REPO="${GITHUB_REPOSITORY:?missing repository}"
LABEL="${BATCH_ID}-r${REPEAT}-${METHOD}-${MODEL}"
TITLE="track_a [${LABEL}]"
LEDGER="main-repeat-${METHOD}-r${REPEAT}-${MODEL}.ndjson"
: > "$LEDGER"

api_get() {
  local attempt
  for attempt in 1 2 3 4 5; do
    gh api "$@" && return 0
    sleep $((attempt * 10))
  done
  return 1
}

find_run() {
  api_get "repos/${REPO}/actions/workflows/track_a.yml/runs?event=workflow_dispatch&per_page=100" |
    jq -r --arg title "$TITLE" --arg sha "$WORKFLOW_SHA" \
      '[.workflow_runs[] | select(.display_title == $title and .head_sha == $sha)] |
       sort_by(.created_at) | last | if . == null then empty else .id end'
}

record() {
  local run_id="$1" url="$2" status="$3" conclusion="$4"
  jq -cn --arg model "$MODEL" --arg method "$METHOD" --arg repeat "$REPEAT" \
    --arg run_id "$run_id" --arg url "$url" --arg status "$status" \
    --arg conclusion "$conclusion" --arg bench_ref "$BENCH_REF" \
    --arg workflow_sha "$WORKFLOW_SHA" --arg recorded_utc "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    '{model:$model,method:$method,repeat:$repeat,run_id:$run_id,url:$url,status:$status,conclusion:$conclusion,bench_ref:$bench_ref,workflow_sha:$workflow_sha,recorded_utc:$recorded_utc}' \
    >> "$LEDGER"
}

case "$METHOD" in
  ours)
    RUNNER=hybrid; TEXT_COMPACT=on; MAP_GATE=cross_activity; MAP_FINALIZE=on
    ACTION_GROUND=on; MAP_EDGE_PREFIX=auto
    ;;
  androidlab)
    RUNNER=androidlab; TEXT_COMPACT=off; MAP_GATE=strict; MAP_FINALIZE=off
    ACTION_GROUND=off; MAP_EDGE_PREFIX=off
    ;;
  t3a)
    RUNNER=t3a; TEXT_COMPACT=off; MAP_GATE=strict; MAP_FINALIZE=off
    ACTION_GROUND=off; MAP_EDGE_PREFIX=off
    ;;
  *) echo "unknown method: $METHOD" >&2; exit 2 ;;
esac

run_id=$(find_run || true)
if [[ -z "$run_id" ]]; then
  # Refuse to replace an active same-model run in the track_a concurrency group.
  active=$(api_get "repos/${REPO}/actions/workflows/track_a.yml/runs?per_page=100" |
    jq -r --arg suffix "-${MODEL}]" '[.workflow_runs[] | select(.status != "completed" and (.display_title | endswith($suffix)))] | length')
  if [[ "$active" != "0" ]]; then
    echo "another active run exists for $MODEL; refusing to replace its queue slot" >&2
    record "" "" "active_conflict" "failure"
    exit 1
  fi

  payload=$(jq -cn \
    --arg ref "$WORKFLOW_REF" --arg tasks "$TASKS" --arg runner "$RUNNER" \
    --arg model "$MODEL" --arg label "$LABEL" --arg text_compact "$TEXT_COMPACT" \
    --arg map_gate "$MAP_GATE" --arg map_finalize "$MAP_FINALIZE" \
    --arg action_ground "$ACTION_GROUND" --arg map_edge_prefix "$MAP_EDGE_PREFIX" \
    --arg bench_ref "$BENCH_REF" \
    '{ref:$ref,inputs:{tasks:$tasks,runner:$runner,model:$model,repeat_label:$label,
      bench_ref:$bench_ref,thinking:"off",sweep:"control",text_compact:$text_compact,
      task_set:"tasks_nav120",map_gate:$map_gate,map_finalize:$map_finalize,
      action_ground:$action_ground,map_edge_prefix:$map_edge_prefix,map_handoff:"off",
      text_step_cap:"20",t3a_mode:"official",uicompass_map_run_id:""}}')
  echo "dispatching $TITLE"
  if ! printf '%s' "$payload" | gh api --method POST \
      "repos/${REPO}/actions/workflows/track_a.yml/dispatches" --input -; then
    # Never re-POST automatically. Reconcile the unique label instead.
    echo "dispatch response failed; reconciling without a duplicate POST" >&2
  fi
  for _ in $(seq 1 40); do
    run_id=$(find_run || true)
    [[ -n "$run_id" ]] && break
    sleep 15
  done
  if [[ -z "$run_id" ]]; then
    record "" "" "dispatch_unresolved" "failure"
    exit 1
  fi
else
  echo "reusing labelled run $run_id for $TITLE"
fi

waited=0
while true; do
  if ! detail=$(api_get "repos/${REPO}/actions/runs/${run_id}"); then
    sleep 60
    continue
  fi
  status=$(jq -r '.status' <<< "$detail")
  conclusion=$(jq -r '.conclusion // ""' <<< "$detail")
  url=$(jq -r '.html_url' <<< "$detail")
  echo "$TITLE run=$run_id status=$status conclusion=$conclusion url=$url"
  [[ "$status" == "completed" ]] && break
  if (( waited >= 18000 )); then
    record "$run_id" "$url" "$status" "wait_timeout"
    exit 1
  fi
  sleep 60
  waited=$((waited + 60))
done

if [[ "$conclusion" != "success" ]]; then
  record "$run_id" "$url" "$status" "$conclusion"
  sleep "$COOLDOWN_SECONDS"
  exit 0
fi

DEST="downloaded-${METHOD}-r${REPEAT}-${MODEL}-${run_id}-${GITHUB_RUN_ID}"
if [[ -e "$DEST" ]]; then
  echo "refusing to overwrite $DEST" >&2
  record "$run_id" "$url" "validation" "destination_conflict"
  exit 1
fi
if ! gh run download "$run_id" --repo "$REPO" --dir "$DEST"; then
  record "$run_id" "$url" "artifacts" "download_failed"
  sleep "$COOLDOWN_SECONDS"
  exit 0
fi
VALIDATION="main-repeat-validation-${METHOD}-r${REPEAT}-${MODEL}.json"
if python -I ci/validate_track_a_run.py \
    --root "$DEST" --selection bench/bench/track_a/tasks_nav120/selection.json \
    --method "$METHOD" --model "$MODEL" --bench-sha "$BENCH_REF" --run-id "$run_id" --output "$VALIDATION"; then
  record "$run_id" "$url" "validated" "success"
else
  record "$run_id" "$url" "validation" "invalid_incomplete"
  sleep "$COOLDOWN_SECONDS"
  exit 0
fi

echo "cooldown ${COOLDOWN_SECONDS}s after $TITLE"
sleep "$COOLDOWN_SECONDS"
