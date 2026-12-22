#!/usr/bin/env bash
#
# Phase 1 development run: archive untouched Pi, point only the temporary
# submission copy at NVIDIA, run kit check, and optionally run one checks-only
# dev task. The baseline revision is never modified.

set -Eeuo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
KIT_DIR="${KIT_DIR:-"$ROOT/../ple"}"
BASELINE_REV="${BASELINE_REV:-a40b96c4b2acb64f7433a66ce1eba557a0ba6116}"
MODEL="${MODEL:-nvidia/nemotron-3.5-super-vl-120b-a12b}"
MODEL_BASE_URL="${MODEL_BASE_URL:-https://integrate.api.nvidia.com/v1}"
TASK_ID="${TASK_ID:-wind-diaphragm-shear}"
TASKS_DIR="${TASKS_DIR:-"$ROOT/../Claude/physical-engineerings-last-exam/tasks"}"
OUTPUT_ROOT="${OUTPUT_ROOT:-"$ROOT/runs/phase1-baseline-$(date -u +%Y%m%dT%H%M%SZ)"}"
NVIDIA_ENV_FILE="${NVIDIA_ENV_FILE:-"$ROOT/../ple-lab/.env"}"
SMOKE_ONLY=0

usage() {
  cat <<'EOF'
Usage: phase1_baseline.sh [--smoke-only] [--task TASK_ID] [--tasks-dir DIR]

Archives the untouched Pi baseline, temporarily configures NVIDIA, runs the
official kit smoke/MCP check, and (unless --smoke-only is supplied) runs one
checks-only PLE development task. Results are written below OUTPUT_ROOT.

Environment:
  KIT_DIR, BASELINE_REV, MODEL, MODEL_BASE_URL, TASK_ID, TASKS_DIR,
  OUTPUT_ROOT, NVIDIA_ENV_FILE
EOF
}

while (($#)); do
  case "$1" in
    --smoke-only) SMOKE_ONLY=1 ;;
    --task) TASK_ID="$2"; shift ;;
    --tasks-dir) TASKS_DIR="$2"; shift ;;
    --help|-h) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

command -v git >/dev/null
command -v uv >/dev/null
[[ -d "$KIT_DIR" ]] || { echo "PLE kit not found: $KIT_DIR" >&2; exit 2; }
[[ -f "$NVIDIA_ENV_FILE" ]] || {
  echo "NVIDIA env file not found: $NVIDIA_ENV_FILE" >&2
  exit 2
}

MODEL_API_KEY="$(awk -F= '$1 == "NVIDIA_API_KEY" {sub(/^[^=]*=/, ""); print; exit}' "$NVIDIA_ENV_FILE" | tr -d '\r')"
[[ -n "$MODEL_API_KEY" ]] || {
  echo "NVIDIA_API_KEY is empty in $NVIDIA_ENV_FILE" >&2
  exit 2
}

mkdir -p "$OUTPUT_ROOT"
ENTRY="$OUTPUT_ROOT/entry"
CHECK_WORK="$OUTPUT_ROOT/check"
ENV_FILE="$OUTPUT_ROOT/model.env"
mkdir -p "$ENTRY"

git -C "$ROOT" archive "$BASELINE_REV" | tar -x -C "$ENTRY"

python3 - "$ENTRY/submission.yaml" "$MODEL" "$MODEL_BASE_URL" <<'PY'
from pathlib import Path
import re
import sys

path, model, base_url = sys.argv[1:]
text = Path(path).read_text(encoding="utf-8")
text = re.sub(r"^model_api:.*$", f"model_api: openai-compatible/{model}", text, flags=re.MULTILINE)
if re.search(r"^model_base_url:", text, flags=re.MULTILINE):
    text = re.sub(r"^model_base_url:.*$", f"model_base_url: {base_url}", text, flags=re.MULTILINE)
else:
    text = text.rstrip() + f"\nmodel_base_url: {base_url}\n"
Path(path).write_text(text, encoding="utf-8")
PY

umask 077
printf 'MODEL_API_KEY=%s\n' "$MODEL_API_KEY" >"$ENV_FILE"

STARTED="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
set +e
(cd "$KIT_DIR" && uv run --python 3.12 python -m kit check "$ENTRY" \
  --work "$CHECK_WORK" --env-file "$ENV_FILE") 2>&1 | tee "$OUTPUT_ROOT/check.log"
CHECK_EXIT="${PIPESTATUS[0]}"
set -e

cat >"$OUTPUT_ROOT/phase1-run.json" <<EOF
{
  "phase": "1",
  "baseline_revision": "$BASELINE_REV",
  "model": "$MODEL",
  "model_base_url": "$MODEL_BASE_URL",
  "task_id": "$TASK_ID",
  "mode": "$([[ "$SMOKE_ONLY" == 1 ]] && echo smoke-only || echo smoke-and-one-task)",
  "started_utc": "$STARTED",
  "check_exit": $CHECK_EXIT,
  "cost": "unknown"
}
EOF

if ((CHECK_EXIT != 0)); then
  echo "Phase 1 kit check failed; see $CHECK_WORK/check.json" >&2
  exit "$CHECK_EXIT"
fi
if ((SMOKE_ONLY)); then
  echo "Phase 1 smoke complete: $OUTPUT_ROOT"
  exit 0
fi

[[ -d "$TASKS_DIR/$TASK_ID" ]] || {
  echo "Task directory not found: $TASKS_DIR/$TASK_ID" >&2
  exit 2
}

EVAL_OUT="$OUTPUT_ROOT/eval"
set +e
(cd "$KIT_DIR" && uv run --python 3.12 python eval/run.py "$ENTRY" \
  --tasks "$TASK_ID" --tasks-dir "$TASKS_DIR" --env-file "$ENV_FILE" \
  --attempts 1 --trials 1 --out "$EVAL_OUT") 2>&1 | tee "$OUTPUT_ROOT/eval.log"
EVAL_EXIT="${PIPESTATUS[0]}"
set -e

python3 - "$OUTPUT_ROOT/phase1-run.json" "$EVAL_EXIT" <<'PY'
import json
from pathlib import Path
import sys

path = Path(sys.argv[1])
data = json.loads(path.read_text())
data["eval_exit"] = int(sys.argv[2])
data["artifacts_dir"] = str(path.parent / "entry" / "artifacts")
path.write_text(json.dumps(data, indent=2) + "\n")
PY

echo "Phase 1 run complete: $OUTPUT_ROOT"
echo "Official result: $EVAL_OUT/results.json"
echo "Entry artifacts: $ENTRY/artifacts"
# A task score/failure is data to review; infrastructure and kit failures above
# remain hard failures.
exit 0
