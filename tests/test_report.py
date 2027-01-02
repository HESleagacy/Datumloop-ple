"""What the report of a run lets out, and when it calls the run failed."""

import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

REPORT = pathlib.Path(__file__).parents[1] / ".github/report.py"
COUNTS = {"tokens_out": 50, "seconds": 100, "lost_sec": 5, "unsteady": 0, "replies": 7, "gate_names": 1, "said": "the shelf"}


class Report(unittest.TestCase):

  def setUp(self):
    folder = tempfile.TemporaryDirectory()
    self.addCleanup(folder.cleanup)
    self.folder = pathlib.Path(folder.name)
    self.put("task/environment/files/basis.txt", "Shelves must be 40 cm deep.")
    (self.folder / "keep").mkdir()

  def put(self, name, text):
    path = self.folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)

  def report(self, score=None, counts=COUNTS, log="", **files):
    if score is not None:
      self.put("run/results.json", json.dumps({"tasks": [{"id": "shelves", "score": score, "measured": True, "said": "the shelf"}]}))
    if counts:
      self.put("run/jobs/console.txt", f'pi: bash {{"command": "cat basis.txt"}}\nharness: harness-ple: {json.dumps(counts)}\n')
    for name, text in files.items():
      self.put(f"run/artifacts/shelves/files/app/{name}", text)
    self.put("run.log", log)
    done = subprocess.run([sys.executable, REPORT, "run", "run.log", "keep", "task"], cwd=self.folder, capture_output=True, text=True, timeout=60)
    self.assertNotIn("Traceback", done.stderr)
    kept = {p.name: p.read_text() for p in (self.folder / "keep").iterdir()}
    self.assertNotRegex(" ".join(kept.values()) + done.stdout + done.stderr, "(?i)the shelf|shelves must|cat basis")
    return json.loads(kept.pop("report.json")), kept, done.returncode

  def test_a_run_with_a_score(self):
    found, kept, code = self.report(0.25, out="A,1")
    self.assertEqual((found["score"], found["model_service"], found["harness"]["replies"], found["tools"]), (0.25, "steady", 7, {"bash": 1}))
    self.assertEqual((kept, found["files"], found["files as given"], code), ({}, 1, 0, 0))

  def test_a_file_that_came_with_the_task_is_counted_apart(self):
    found, kept, code = self.report(0.0, out="A,1", copy="Shelves must be 40 cm deep.")
    self.assertEqual((sorted(kept), found["files"], found["files as given"], code), ([], 2, 1, 0))

  def test_a_run_that_broke_off(self):
    log = ("[PASS] files: fine\n[FAIL] build: The shelf is not there\nValueError: Shelves must be 40 cm deep\n"
           "harbor.errors.AgentTimeoutError: the shelf, HTTP 429\nThe shelf: OSError\nerror: the shelf\n")
    found, kept, code = self.report(counts=None, log=log)
    self.assertEqual((found["errors"], found["failed stages"], found["error lines"]), (["429", "AgentTimeoutError", "ValueError"], ["build"], 4))
    self.assertEqual((found["no result"], kept, code), ("FileNotFoundError", {}, 1))

  def test_a_score_from_an_unsteady_model_is_marked(self):
    found, _, code = self.report(0.5, {**COUNTS, "lost_sec": 40, "unsteady": 1})
    self.assertEqual((found["model_service"], found["lost_share"], code), ("unsteady: do not compare this score", 0.4, 0))

  def test_a_task_that_was_not_measured_is_no_result(self):
    self.put("run/results.json", json.dumps({"tasks": [{"id": "shelves", "score": 0.0, "measured": False}]}))
    self.assertEqual(self.report()[2], 1)

  def test_a_silent_model_is_no_result(self):
    found, _, code = self.report(0.0, {**COUNTS, "tokens_out": 0})
    self.assertEqual((found["model_service"], code), ("silent: this is not a score", 1))


if __name__ == "__main__":
  unittest.main()
