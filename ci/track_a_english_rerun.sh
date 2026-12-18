#!/usr/bin/env bash
# At-most-once dispatch and validation for one English Navigation120 arm.
set -uo pipefail

: "${GH_TOKEN:?missing GitHub token}"
: "${MODEL:?missing model}"
: "${METHOD:?missing method}"
: "${TASKS:?missing frozen task list}"
: "${BENCH_REF:?missing benchmark SHA}"
: "${BATCH_ID:?missing batch id}"
: "${COOLDOWN_SECONDS:=360}"
: "${WORKFLOW_REF:?missing workflow ref}"
: "${WORKFLOW_SHA:?missing workflow SHA}"
TASK_SET="tasks_nav120_en_v1"
REPO="${GITHUB_REPOSITORY:?missing repository}"
LABEL="${BATCH_ID}-${METHOD}-${MODEL}"
TITLE="track_a [${LABEL}]"
LEDGER="english-${METHOD}-${MODEL}.ndjson"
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
  local pages matches count
  if ! pages=$(api_get --paginate --slurp "repos/${REPO}/actions/workflows/track_a.yml/runs?event=workflow_dispatch&per_page=100"); then
    return 20
  fi
  if ! matches=$(jq -c --arg title "$TITLE" --arg sha "$WORKFLOW_SHA" \
      '[.[].workflow_runs[] | select(.display_title == $title and .head_sha == $sha) | {id,head_sha}] | unique_by(.id)' <<< "$pages"); then
    return 21
  fi
  count=$(jq -r 'length' <<< "$matches") || return 21
  if [[ "$count" == "0" ]]; then
    return 0
  fi
  if [[ "$count" != "1" ]]; then
    echo "duplicate labelled runs for $TITLE at $WORKFLOW_SHA: $matches" >&2
    return 22
  fi
  jq -r '.[0].id' <<< "$matches"
}

record() {
  local run_id="$1" url="$2" status="$3" conclusion="$4"
  jq -cn --arg model "$MODEL" --arg method "$METHOD" --arg task_set "$TASK_SET" \
    --arg run_id "$run_id" --arg url "$url" --arg status "$status" \
    --arg conclusion "$conclusion" --arg bench_ref "$BENCH_REF" \
    --arg workflow_sha "$WORKFLOW_SHA" --arg recorded_utc "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    '{model:$model,method:$method,task_set:$task_set,run_id:$run_id,url:$url,status:$status,conclusion:$conclusion,bench_ref:$bench_ref,workflow_sha:$workflow_sha,recorded_utc:$recorded_utc}' \
    >> "$LEDGER"
}

case "$METHOD" in
  ours)
    RUNNER=hybrid; TEXT_COMPACT=on; MAP_GATE=cross_activity; MAP_FINALIZE=on
    ACTION_GROUND=on; MAP_EDGE_PREFIX=auto; MAP_HANDOFF=off; MAP_PROMPT_ONLY=off
    ;;
  androidlab)
    RUNNER=androidlab; TEXT_COMPACT=off; MAP_GATE=strict; MAP_FINALIZE=off
    ACTION_GROUND=off; MAP_EDGE_PREFIX=off; MAP_HANDOFF=off; MAP_PROMPT_ONLY=off
    ;;
  t3a)
    RUNNER=t3a; TEXT_COMPACT=off; MAP_GATE=strict; MAP_FINALIZE=off
    ACTION_GROUND=off; MAP_EDGE_PREFIX=off; MAP_HANDOFF=off; MAP_PROMPT_ONLY=off
    ;;
  a1_text)
    RUNNER=text; TEXT_COMPACT=off; MAP_GATE=strict; MAP_FINALIZE=off
    ACTION_GROUND=off; MAP_EDGE_PREFIX=off; MAP_HANDOFF=off; MAP_PROMPT_ONLY=off
    ;;
  a2_compact)
    RUNNER=text; TEXT_COMPACT=on; MAP_GATE=strict; MAP_FINALIZE=off
    ACTION_GROUND=off; MAP_EDGE_PREFIX=off; MAP_HANDOFF=off; MAP_PROMPT_ONLY=off
    ;;
  a3_map_raw)
    RUNNER=hybrid; TEXT_COMPACT=off; MAP_GATE=cross_activity; MAP_FINALIZE=on
    ACTION_GROUND=on; MAP_EDGE_PREFIX=auto; MAP_HANDOFF=off; MAP_PROMPT_ONLY=off
    ;;
  a4_no_fallback)
    RUNNER=map; TEXT_COMPACT=on; MAP_GATE=cross_activity; MAP_FINALIZE=on
    ACTION_GROUND=on; MAP_EDGE_PREFIX=auto; MAP_HANDOFF=off; MAP_PROMPT_ONLY=off
    ;;
  a5_map_prompt)
    RUNNER=hybrid; TEXT_COMPACT=on; MAP_GATE=cross_activity; MAP_FINALIZE=on
    ACTION_GROUND=off; MAP_EDGE_PREFIX=auto; MAP_HANDOFF=on; MAP_PROMPT_ONLY=on
    ;;
  *) echo "unknown method: $METHOD" >&2; exit 2 ;;
esac

run_id=$(find_run)
lookup_rc=$?
if [[ "$lookup_rc" != "0" ]]; then
  record "" "" "lookup_failed_or_duplicate" "failure"
  exit 1
fi
if [[ -z "$run_id" ]]; then
  active=$(api_get "repos/${REPO}/actions/workflows/track_a.yml/runs?per_page=100" |
    jq -r --arg suffix "-${MODEL}]" '[.workflow_runs[] | select(.status != "completed" and (.display_title | endswith($suffix)))] | length')
  if [[ "$active" != "0" ]]; then
    echo "another active run exists for $MODEL; refusing to replace its queue slot" >&2
    record "" "" "active_conflict" "failure"
    exit 1
  fi

  if ! remote_ref=$(api_get "repos/${REPO}/git/ref/heads/${WORKFLOW_REF}"); then
    record "" "" "workflow_ref_lookup_failed" "failure"
    exit 1
  fi
  remote_sha=$(jq -r '.object.sha // ""' <<< "$remote_ref")
  if [[ "$remote_sha" != "$WORKFLOW_SHA" ]]; then
    echo "workflow branch moved: expected $WORKFLOW_SHA, found $remote_sha" >&2
    record "" "" "workflow_ref_moved" "failure"
    exit 1
  fi

  payload=$(jq -cn \
    --arg ref "$WORKFLOW_REF" --arg tasks "$TASKS" --arg runner "$RUNNER" \
    --arg model "$MODEL" --arg label "$LABEL" --arg text_compact "$TEXT_COMPACT" \
    --arg map_gate "$MAP_GATE" --arg map_finalize "$MAP_FINALIZE" \
    --arg action_ground "$ACTION_GROUND" --arg map_edge_prefix "$MAP_EDGE_PREFIX" \
    --arg map_handoff "$MAP_HANDOFF" --arg map_prompt_only "$MAP_PROMPT_ONLY" \
    --arg bench_ref "$BENCH_REF" --arg task_set "$TASK_SET" \
    '{ref:$ref,inputs:{tasks:$tasks,runner:$runner,model:$model,repeat_label:$label,
      bench_ref:$bench_ref,thinking:"off",sweep:"control",text_compact:$text_compact,
      task_set:$task_set,map_gate:$map_gate,map_finalize:$map_finalize,
      action_ground:$action_ground,map_edge_prefix:$map_edge_prefix,map_handoff:$map_handoff,
      map_prompt_only:$map_prompt_only,capture_frames:"off",text_step_cap:"20",t3a_mode:"official",uicompass_map_run_id:""}}')
  echo "dispatching $TITLE"
  if ! printf '%s' "$payload" | gh api --method POST \
      "repos/${REPO}/actions/workflows/track_a.yml/dispatches" --input -; then
    echo "dispatch response failed; reconciling without a duplicate POST" >&2
  fi
  for _ in $(seq 1 40); do
    if ! run_id=$(find_run); then
      record "" "" "reconcile_lookup_failed_or_duplicate" "failure"
      exit 1
    fi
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

wait_start=$SECONDS
while true; do
  if ! detail=$(api_get "repos/${REPO}/actions/runs/${run_id}"); then
    if (( SECONDS - wait_start >= 16200 )); then
      record "$run_id" "" "api_lookup" "wait_timeout"
      exit 1
    fi
    sleep 60
    continue
  fi
  status=$(jq -r '.status' <<< "$detail")
  conclusion=$(jq -r '.conclusion // ""' <<< "$detail")
  url=$(jq -r '.html_url' <<< "$detail")
  echo "$TITLE run=$run_id status=$status conclusion=$conclusion url=$url"
  [[ "$status" == "completed" ]] && break
  if (( SECONDS - wait_start >= 16200 )); then
    record "$run_id" "$url" "$status" "wait_timeout"
    exit 1
  fi
  sleep 60
done

# A terminal model/infrastructure failure is isolated to this arm. Dispatch
# uncertainty above stops this model chain to avoid duplicate submissions.
if [[ "$conclusion" != "success" ]]; then
  record "$run_id" "$url" "$status" "$conclusion"
  sleep "$COOLDOWN_SECONDS"
  exit 0
fi

DEST="english-artifacts-${METHOD}-${MODEL}-${run_id}-${GITHUB_RUN_ID}"
if [[ -e "$DEST" ]]; then
  record "$run_id" "$url" "validation" "destination_conflict"
  exit 1
fi
if ! gh run download "$run_id" --repo "$REPO" --dir "$DEST"; then
  record "$run_id" "$url" "artifacts" "download_failed"
  sleep "$COOLDOWN_SECONDS"
  exit 0
fi
VALIDATION="english-validation-${METHOD}-${MODEL}.json"
if python -I ci/validate_track_a_run.py \
    --root "$DEST" --selection "bench/bench/track_a/${TASK_SET}/selection.json" \
    --task-set "$TASK_SET" --method "$METHOD" --model "$MODEL" \
    --bench-sha "$BENCH_REF" --run-id "$run_id" --output "$VALIDATION"; then
  record "$run_id" "$url" "validated" "success"
else
  record "$run_id" "$url" "validation" "invalid_incomplete"
fi
sleep "$COOLDOWN_SECONDS"
