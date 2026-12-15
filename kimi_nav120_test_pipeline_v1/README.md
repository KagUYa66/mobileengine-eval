# Frozen generated tests for the eight Navigation120 pilot tasks

This directory carries only the public-source-derived formal artifacts for eight
unchanged Navigation120 tasks:

- `candidate_freeze.json` and `generation_manifest.json`: frozen hash manifest.
- `candidates/<task-id>.json`: deterministic tap actions for `calendar-03`,
  `newpipe-07`, `uhabits-03`, `tusky-01`, `antennapod-01`,
  `nextcloudnews-04`, `markor-02`, and `privacynotes-07`.
- `generated_replay.py`: model-free replay runner. It reads only the candidate
  directory and public `task.json` / `spec_agent.md`, validates frozen public
  hashes and action schemas, and records ordered Activity and UI observations.

## Provenance and disclosed exploratory draft exposure

The formal candidates were authored by the Kimi main interactive session
(`kimi-k3.1-pro[1m]` using Claude Code read/search tools) from public task
metadata/specs and cited public source resources. They were frozen with public
input hashes before evaluator/oracle access and before emulator execution.

An initial fresh subagent unexpectedly reported a different runtime identity
(`deepseek-flash[1m]`) and produced exploratory drafts. Those drafts are not
formal candidates, are not copied into this directory, and are not relabeled as
Kimi output. The main session saw the exploratory action summary, so the formal
candidates are Kimi-authored with disclosed exploratory-draft exposure, not an
independent clean-room reproduction. Interactive subscription token totals are
unavailable and are recorded as missing, not zero. No emulator run was launched
from the exploratory drafts.

## No hidden oracle upload

This package contains no original hidden grading oracle, reference answer,
per-task fixture, traversal oracle or provenance, source/APK archive, or
exploratory draft. The workflow validates only the public `task.json` and
`spec_agent.md` hashes against `tasks_nav120` via the replay validator and
rejects coordinates, self-assertions, and task ids outside the fixed eight.
The existing Track A harness still grades on the runner against the private
task set, but uploaded artifacts contain only per-app run records, candidate
validation metadata, and the frozen manifest files. No hidden traversal or
final oracle file is uploaded.

## Modes

- `generated`: deterministic replay of the frozen tap actions on API 36
  (`pixel_6`), capturing initial and post-action observations. No model or API
  secrets are passed and structural online model calls are zero.
- `generated_noop`: identical frozen/public-hash validation and initial
  observation, with `ME_GENERATED_NOOP=1` so zero actions are tapped. This is
  the observation-only control for the same fixed slots.

## Local-only independent traversal grading

After downloading the per-app `track_a_generated-<app>-<mode>` artifacts, grade
the replay observations locally against the private traversal checkpoints. Each
run record under `runs/` embeds the replay ledger (`stage_ledgers` with per-step
Activity and UI lists); `runs/generated_validation.json` lists all eight fixed
slots. Export/download this metadata for analysis, but keep traversal
checkpoints and grading local. All eight slots are retained; failed,
infrastructure-error, or missing slots are kept as-is and results are never
deleted or reclassified by the candidate itself.
