"""Keeps what may leave the machine after a dev task: numbers and fixed words.

    python report.py RUN_FOLDER RUN_LOG KEEP_FOLDER TASK_FOLDER

Task text, commands, traces, grader output and deliverables are only counted, never copied.
Fails if there is no score.
"""

import collections
import hashlib
import json
import pathlib
import re
import sys

run, log, keep, task = map(pathlib.Path, sys.argv[1:])
EVENTS = {
    "cut off": "resuming, the reply was longer", "no connection": "resuming, the model could not", "empty reply": "resuming, the last reply",
    "stopped": "resuming, the agent stopped", "gave up": "giving up on the session", "fresh start": "starting afresh", "gate off": "the gate is off", "model error": "pi: model error",
    "compaction": "pi: compaction_start", "waited for the model": "harness: the model failed (",
    "starter's settings": "harness: refused, going back",
}
out: dict = {}


def mark(path: pathlib.Path) -> str:
  return hashlib.sha256(path.read_bytes()).hexdigest()


try:
  results = json.loads((run / "results.json").read_text())
  row = results["tasks"][0]
  out = {k: row.get(k) for k in ("id", "score", "measured", "kind", "seconds", "tokens")}
except (OSError, ValueError, LookupError) as exc:
  out = {"no result": type(exc).__name__}
  text = log.read_text(errors="replace") if log.exists() else ""
  # What stopped it, without the messages: they can quote a file or a prompt.
  bad = [line for line in text.splitlines() if re.match(r"\s*(?:\[FAIL\]|(?:[\w.]+)?(?:[Ee]rror|Exception)\b)", line)]
  out["error lines"] = len(bad)
  out["errors"] = sorted(set(re.findall(r"\b[A-Z][A-Za-z]*(?:Error|Exception|Timeout)\b|(?<=HTTP )\d{3}\b|(?<=status code )\d{3}\b", "\n".join(bad))))[:9]
  stages = "submission.yaml", "files", "build", "model", "listen", "smoke", "mcp", "kit"
  out["failed stages"] = [s for s in stages if f"[FAIL] {s}:" in text]

tools, events = collections.Counter(), collections.Counter()
known = {"bash", "read", "write", "edit", "view_page", "check_model", "tool_search"}
best = ""
for path in run.rglob("*.txt"):  # the console of each trial
  text = path.read_text(errors="replace")
  if text.count("pi: ") > best.count("pi: "):
    best = text
for name in re.findall(r"pi: (?!auto_retry_start|compaction_start)([A-Za-z_][\w-]*) \{", best):
  tools[name if name in known else "mcp" if name.startswith("mcp") else "other"] += 1
for name, words in EVENTS.items():
  if best.count(words):
    events[name] = best.count(words)
tally = re.findall(r"harness-ple: (\{[^{}]*\})", best)
counts = {k: v for k, v in json.loads(tally[-1]).items() if isinstance(v, (int, float))} if tally else {}
out.update(tools=dict(tools), events=dict(events), harness=counts or None)
# A low score says nothing about the harness if the model was away for much of the time.
if counts and not counts.get("tokens_out"):
  out["model_service"] = "silent: this is not a score"
elif counts.get("seconds"):
  out["lost_share"] = round(counts["lost_sec"] / counts["seconds"], 2)
  out["model_service"] = "unsteady: do not compare this score" if counts["unsteady"] else "steady"

# A task can collect a whole folder that also holds its inputs, so those are counted apart.
files = [p for p in (run / "artifacts").glob("*/files/**/*") if p.is_file()]
given = {mark(p) for p in task.rglob("*") if p.is_file()}
out["files"], out["files as given"] = len(files), sum(mark(p) in given for p in files)
(keep / "report.json").write_text(json.dumps(out, indent=2) + "\n")
print(json.dumps(out, indent=2))
if not out.get("measured") or not isinstance(out.get("score"), (int, float)) or out.get("model_service", "").startswith("silent"):
  sys.exit("This run has no score that counts.")
