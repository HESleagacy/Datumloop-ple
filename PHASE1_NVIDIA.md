# Phase 1: untouched Pi baseline through NVIDIA

This branch is deliberately based on the untouched Pi baseline. The runner
archives commit `a40b96c4b2acb64f7433a66ce1eba557a0ba6116` into a temporary entry
and changes only that temporary entry's model configuration to NVIDIA Nemotron.
It does not run the DatumLoop candidate prompt.

## What it records

- pinned kit revision and baseline revision
- official `kit check` build, smoke, and MCP results
- one checks-only public dev task when requested
- `check.json`, evaluator `results.json`, exported `artifacts/`, logs, and
  model/token usage where the kit reports it
- cost as `unknown` until NVIDIA billing/quota data is available

The default checks-only pilot is `wind-diaphragm-shear`. It has automated
checks, so no judge endpoint is required. This is a development run only;
NVIDIA is not an eligible final competition model.

## Run from GitHub Actions

The repository already has `NVIDIA_API_KEY`. Add the Hugging Face read token as
an Actions secret named `HF_TOKEN` before selecting **Run official task**:

1. Open **Actions → Phase 1 untouched Pi baseline**.
2. For the first pass, leave **Run official task** off. This runs the official
   kit smoke/MCP check without gated task content.
3. Add `HF_TOKEN`, then run it again with **Run official task** on and task ID
   `wind-diaphragm-shear`.
4. Download the `phase1-pi-baseline-*` artifact. The official task result is
   under `eval/results.json`; the entry artifact is under `entry/artifacts/`.

The workflow never puts the dataset, NVIDIA key, or HF token in Git. The
official task is downloaded only into the ephemeral runner.

## Local command

With Docker, `uv`, the local gated checkout, and `ple-lab/.env` available:

```sh
KIT_DIR="$PWD/../ple" \
TASKS_DIR="$PWD/../Claude/physical-engineerings-last-exam/tasks" \
bash scripts/phase1_baseline.sh --task wind-diaphragm-shear
```

The baseline run is complete only after a gradable official artifact exists
and its score, runtime, model usage, and cost status are recorded.
