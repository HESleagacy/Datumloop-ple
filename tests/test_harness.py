"""The supervisor, with a scripted Pi that fails in chosen ways."""

import ast
import hashlib
import asyncio
import json
import os
import pathlib
import re
import shutil
import unittest
import zipfile
from unittest import mock

from tests.support import ROOT, FakeSession, TaskCase, archive, script

import gate
import harness

GOOD = {"write": {"out/result.csv": "1,2"}, "say": "Delivered out/result.csv."}
FIXED = {**GOOD, "say": "Complete summary."}
ALL = {name: True for name in harness.Switches.__dataclass_fields__}
CHECKED = {**GOOD, "say": "Complete summary, now checked."}
DONE = {"say": "DONE"}
DIFFERS = {"say": "1. out/result.csv, line 2: 10 kN, should be 120 kN. Feet were read as inches."}
CUT = {"say": "Let me think", "stop": "length"}


def sessions(starts):
  return [s["argv"][s["argv"].index("--session-id") + 1] for s in starts]


class Supervisor(TaskCase):

  def tally(self, session):
    return json.loads(re.search(r"harness-ple: (.*)", session.logs)[1])

  async def test_everything_off_is_the_starter(self):
    answer, session, starts = await self.play([{"say": "I am done."}])
    self.assertEqual((answer, len(starts)), ("I am done.", 1))
    argv, prompt = starts[0]["argv"], starts[0]["prompt"]
    self.assertEqual(prompt, "Write out/result.csv.")
    self.assertEqual(argv[:9], ["--print", "--mode", "json", "--no-session", "-nc", "-ns", "-np", "-na", "-e"])
    self.assertEqual(argv[9:], [str(ROOT / "task-tools.ts"), "--provider", "model", "--model", "test-model", "--thinking", "max",
                                "--append-system-prompt", harness.NOTE.format(workdir=self.workdir)])
    self.assertNotIn("harness-ple", session.logs)

  async def test_good_work_costs_one_pass(self):
    answer, session, starts = await self.play([GOOD], recovery=True, gate=True, pace=True, keep_task=True)
    self.assertEqual((answer, len(starts)), (GOOD["say"], 1))
    self.assertEqual(self.tally(session), {"passes": 1, "replies": 1, "tokens_in": 10, "tokens_cached": 7, "tokens_out": 5, "work_sec": 0})

  async def test_everything_on(self):
    answer, session, starts = await self.play([GOOD, CHECKED], seconds=20000, **ALL)
    self.assertEqual((answer, len(starts)), (CHECKED["say"], 2))
    self.assertIn("PASS or FAIL", starts[1]["prompt"])
    self.assertEqual(starts[0]["argv"], starts[1]["argv"])
    self.assertEqual(starts[0]["env"], starts[1]["env"])
    self.assertEqual([starts[0]["env"][f"HPLE_{n}"] for n in ("VIEW", "MODEL", "UPLOAD")], ["0"] * 3)  # no use here
    begin, end = map(int, starts[0]["env"]["HPLE_PACE"].split(","))
    self.assertAlmostEqual(end - begin, 20000 - harness.LAST_CALL_SEC - harness.CHECK_SEC, delta=3)

  async def test_missing_file_gets_another_turn_in_the_same_session(self):
    answer, session, starts = await self.play([{"say": "All done!"}, FIXED], gate=True)
    self.assertEqual((answer, len(starts)), ("Complete summary.", 2))
    self.assertIn("out/result.csv: is named in the task and does not exist", starts[1]["prompt"])
    self.assertEqual(starts[0]["argv"], starts[1]["argv"])
    self.assertIn("--session-id", starts[0]["argv"])
    self.assertEqual(self.tally(session)["fixes"], 1)

  async def test_a_finding_the_agent_rejects_is_not_repeated(self):
    steps = [GOOD, {"say": "- NOT NEEDED: `optional.csv`, the task leaves it open."}, CHECKED]
    answer, _, starts = await self.play(steps, "Write result.csv, maybe optional.csv.", gate=True, self_check=True)
    self.assertEqual(len(starts), 3)
    self.assertIn("PASS or FAIL", starts[2]["prompt"])
    self.assertEqual(answer, CHECKED["say"])

  async def test_a_file_that_stays_missing_is_asked_for_twice(self):
    _, _, starts = await self.play([{"say": "done"}] * 9, gate=True, self_check=True)
    self.assertEqual(len(starts), 4)
    self.assertIn("simplest complete version", starts[2]["prompt"])
    self.assertIn("PASS or FAIL", starts[3]["prompt"])

  async def test_fixes_are_bounded(self):
    steps = [{"write": {f"bad{n}.json": "{"}, "say": "done"} for n in range(9)]
    _, _, starts = await self.play(steps, gate=True)
    self.assertEqual(len(starts), 1 + harness.MAX_FIXES)

  def test_not_needed(self):
    self.assertEqual(harness.not_needed("Fixed.\n* NOT NEEDED: data.csv (input)", ["a.csv", "data.csv", "x"]), {"data.csv"})
    for line in ("NOT NEEDED: /app/a.csv", "- **NOT NEEDED**: `/app/a.csv` is an example", "not needed /app/a.csv, /app/b.csv"):
      self.assertIn("/app/a.csv", harness.not_needed(line, ["/app/a.csv", "/app", "app/a.csv", "a.csv"]))
      self.assertNotIn("a.csv", harness.not_needed(line, ["/app/a.csv", "a.csv"]))

  async def test_a_remark_does_not_replace_the_summary(self):
    long = {**GOOD, "say": "Delivered out/result.csv. " * 20}
    answer, _, _ = await self.play([long, {"say": "All checks pass."}], self_check=True)
    self.assertTrue(answer.startswith("All checks pass."))
    self.assertIn(long["say"].strip(), answer)

  async def test_words_from_an_unfinished_pass_are_not_the_answer(self):
    self.short_times()
    answer, _, starts = await self.play([GOOD, {"say": "Let me open the file.", "sleep": 60}], seconds=16, self_check=True)
    self.assertEqual((answer, len(starts)), (GOOD["say"], 2))

  async def test_a_deliverable_broken_by_a_later_pass_comes_back(self):
    good = {"write": {"out/r.json": "[1]", "out/s.json": "[1]"}, "say": "Delivered both files, with the results."}
    worse = {"write": {"out/r.json": "[1", "out/s.json": "[2]"}, "say": "Checked both files, and all is well."}
    for on, left in ((True, "[1]"), (False, "[1")):
      (self.folder / "starts.jsonl").unlink(missing_ok=True)
      answer, _, _ = await self.play([good, worse], "Write out/r.json and out/s.json.", self_check=True, keep_files=on)
      self.assertEqual((self.workdir / "out/r.json").read_text(), left)
      self.assertEqual((self.workdir / "out/s.json").read_text(), "[2]")  # a sound change stays
      self.assertEqual("put back the last sound version" in answer, on)

  async def test_a_program_that_a_later_pass_broke_comes_back(self):
    good, bad = "def f():\n  return 1\n", "def f(:\n"
    sound, broken = ({"hex": archive({"run.py": text}).hex()} for text in (good, bad))
    for name, first, later in (("solve.py", good, bad), ("all.zip", sound, broken)):
      steps = [{"write": {f"out/{name}": first}, "say": "Done."}, {"write": {f"out/{name}": later}, "say": "Checked."}]
      _, session, _ = await self.play(steps + [{"say": "It is fine."}] * 3, f"Write out/{name}.", gate=True, proofread=True,
                                      keep_files=True, self_check=True)
      self.assertEqual((self.workdir / "out" / name).read_bytes(), first.encode() if first == good else bytes.fromhex(first["hex"]))
      self.assertIn('"restored": 1', session.logs)

  async def test_a_program_that_needs_a_file_nobody_asked_for(self):
    program = {"out/solve.py": "import json, helper\nfrom parts import a\n", "out/helper.py": "x = 1\n", "work/parts/a.py": "x = 1\n"}
    for task, asked in (("Write out/solve.py.", True), ("Write out/solve.py and out/helper.py and work/parts/a.py.", False),
                        (f"Write out/solve.py and keep all in {self.workdir}/out/ and {self.workdir}/work/.", False)):
      shutil.rmtree(self.workdir / "out", ignore_errors=True)
      shutil.rmtree(self.workdir / "work", ignore_errors=True)
      _, _, starts = await self.play([{"write": program, "say": "Done."}, {"write": {"out/solve.py": "import json\n"}, "say": "Now alone."}],
                                     task, gate=True, proofread=True)
      self.assertEqual(len(starts), 2 if asked else 1, task)
      if asked:
        self.assertIn("out/helper.py", starts[1]["prompt"])
        self.assertIn("work/parts/a.py", starts[1]["prompt"])

  async def test_the_first_prompt_lists_the_files(self):
    (self.workdir / "in.csv").write_text("12345")
    _, _, starts = await self.play([GOOD, CHECKED], file_map=True, self_check=True)
    self.assertRegex(starts[0]["prompt"], r"^Write out/result.csv\.\n\n## Files[^\n]*\n\S*/app/in.csv \(5 bytes\)$")
    self.assertNotIn("in.csv", starts[1]["prompt"])

  def test_tools_only_for_tasks_that_can_use_them(self):
    on = harness.Switches(model_check=True, uploads=True)
    plain, model = self.session("Write a.csv; specific."), self.session("Write an IFC4 model.")
    self.assertEqual(harness.note(plain, on), harness.note(plain))
    self.assertIn("check_model", harness.note(model, on))
    plain.mcp_servers = [{"name": "files", "url": "http://x"}]
    self.assertIn("@base64:", harness.note(plain, on))
    self.assertTrue(harness.has_models(self.session("Deliver out/plant.ifc.")))

  def test_the_final_reply_is_asked_for_in_full(self):
    text = harness.note(self.session("x"), harness.Switches(full_answer=True))
    self.assertIn("stand on its own", text)
    self.assertNotIn("short summary", text)

  async def test_missing_package_is_built_at_the_end(self):
    steps = [{"write": {"work/a.csv": "1", "work/b.csv": "2"}, "say": "Everything is packed and complete."}] + [{"say": "The package is there."}] * 3
    answer, session, starts = await self.play(steps, "Hand in out/package.zip with a.csv and b.csv.", gate=True)
    self.assertEqual(len(starts), 3)
    with zipfile.ZipFile(self.workdir / "out/package.zip") as z:
      self.assertEqual(z.namelist(), ["a.csv", "b.csv"])
    self.assertIn("out/package.zip was missing at the end", answer)
    self.assertEqual(self.tally(session)["packed"], 1)

  async def test_resumes_a_broken_session(self):
    for broken in ({"say": "partly", "stop": "error"}, {"say": "partly", "stop": "length"}, {"say": "partly", "exit": 1}, {"say": ["partly", ""]}):
      with self.subTest(broken):
        (self.folder / "starts.jsonl").unlink(missing_ok=True)
        answer, session, starts = await self.play([broken, GOOD], recovery=True)
        self.assertEqual((answer, len(starts)), (GOOD["say"], 2))
        self.assertIn("Write out/result.csv." if broken.get("stop") == "error" else "broke off", starts[1]["prompt"])

  async def test_a_reply_that_the_provider_stops(self):
    # It goes on at once and in the same session. It does not get its whole task again.
    self.addCleanup(setattr, harness, "RESUME_WAITS_SEC", harness.RESUME_WAITS_SEC)
    harness.RESUME_WAITS_SEC = (60,)
    stop = {"blocked": "I will"}
    answer, session, starts = await self.play([stop, GOOD], seconds=9000, recovery=True, patience=True)
    self.assertEqual((answer, len(starts)), (GOOD["say"], 2))
    self.assertLess(self.seconds, 30)
    self.assertIn("did not let your last reply through", starts[1]["prompt"])
    self.assertNotIn("Write out/result.csv.", starts[1]["prompt"])
    self.assertNotIn("outages", session.logs)

  async def test_replies_that_are_too_long(self):
    cut = {"say": "Let me think", "stop": "length"}
    answer, session, starts = await self.play([cut, cut, FIXED], seconds=9000, recovery=True, gate=True)
    self.assertEqual((answer, len(starts)), ("Complete summary.", 3))
    self.assertIn("must be a tool call", starts[1]["prompt"])
    self.assertIn("simple solution", starts[2]["prompt"])
    self.assertIn("about 10000 words", starts[0]["argv"][-1])
    self.assertNotIn("words", harness.note(session, harness.Switches(recovery=True), reply_tokens=65536))
    levels = [s["argv"][s["argv"].index("--thinking") + 1] for s in starts]
    self.assertEqual(levels, ["max", "max", "medium"])  # less only when it happens again
    (self.folder / "starts.jsonl").unlink()
    shutil.rmtree(self.workdir / "out")
    answer, session, starts = await self.play([cut] * 4 + [FIXED], seconds=9000, recovery=True, gate=True)
    self.assertIn("nearly up", starts[4]["prompt"])  # not left with nothing
    self.assertEqual((answer, len(starts)), ("Complete summary.", 5))

  async def test_cut_replies_lead_to_an_empty_session(self):
    cut = {"say": "Let me think", "stop": "length"}
    on = dict(recovery=True, restart=True, gate=True, keep_task=True)
    steps = [{**cut, "write": {"out/part.csv": "1"}}, cut, cut, FIXED]
    answer, session, starts = await self.play(steps, seconds=9000, **on)
    self.assertEqual((answer, len(starts)), ("Complete summary.", 4))
    names = [s["argv"][s["argv"].index("--session-id") + 1] for s in starts]
    self.assertEqual(names, ["work", "work", "work", "work-1"])
    self.assertIn("fresh start", starts[3]["prompt"])
    self.assertIn("part.csv", starts[3]["prompt"])  # what is there already
    self.assertTrue(starts[3]["prompt"].endswith("## Task\nWrite out/result.csv."))
    self.assertEqual(self.tally(session)["restarts"], 1)
    self.assertNotIn("giving up", session.logs)

  async def test_empty_sessions_are_bounded_and_the_last_call_follows(self):
    cut = {"say": "Let me think", "stop": "length"}
    passes = 3 * (1 + harness.MAX_RESTARTS) + 1  # the last session is resumed once more
    answer, session, starts = await self.play([cut] * passes + [FIXED], seconds=9000, recovery=True, restart=True, gate=True)
    self.assertEqual((answer, len(starts)), ("Complete summary.", passes + 1))
    self.assertIn("nearly up", starts[-1]["prompt"])
    names = [s["argv"][s["argv"].index("--session-id") + 1] for s in starts]
    self.assertEqual(names[-1], names[-2])  # the last call goes to the latest session
    self.assertEqual(self.tally(session)["restarts"], harness.MAX_RESTARTS)

  async def test_an_empty_session_does_not_help_a_model_that_is_away(self):
    _, session, _ = await self.play([{"say": "x", "stop": "error"}] * 20, recovery=True, restart=True)
    self.assertNotIn("restarts", self.tally(session))

  async def test_the_kept_task_has_no_remarks_around_it(self):
    seen = []
    write = pathlib.Path.write_text
    self.addCleanup(setattr, pathlib.Path, "write_text", write)
    def spy(path, text, *args, **kwargs):
      if path.name.endswith(".task.md"):
        seen.append((path.name, text))
      return write(path, text, *args, **kwargs)
    pathlib.Path.write_text = spy
    cut = {"say": "Let me think", "stop": "length"}
    await self.play([cut, cut, cut, GOOD], recovery=True, restart=True, keep_task=True)
    self.assertEqual(seen, [("work.task.md", "Write out/result.csv."), ("work-1.task.md", "Write out/result.csv.")])

  async def test_the_self_check_has_its_own_time(self):
    self.short_times()
    late = {"write": {"out/result.csv": "1"}, "say": "still working", "sleep": 60}
    answer, session, starts = await self.play([late, CHECKED], seconds=40, gate=True, self_check=True)
    self.assertEqual((answer, len(starts)), (CHECKED["say"], 2))
    self.assertIn("main work is over", starts[1]["prompt"])
    self.assertIn("PASS or FAIL", starts[1]["prompt"])
    self.assertNotIn("last_calls", self.tally(session))
    self.assertEqual(harness.check_time(1200, harness.Switches(self_check=True)), 1200 * harness.CHECK_SHARE)

  async def test_the_best_solution_is_challenged_before_the_self_check(self):
    task = "Write out/result.csv with the\nlowest total cost."
    better = {"write": {"out/result.csv": "1,1"}, "say": "Delivered a cheaper one."}
    answer, session, starts = await self.play([GOOD, better, CHECKED], task, best=True, second_way=True, gate=True, self_check=True)
    self.assertEqual((answer, len(starts)), (CHECKED["say"], 3))
    self.assertIn(harness.BEST_PATH, starts[1]["prompt"])
    self.assertIn("Assume that a better one exists", starts[1]["prompt"])
    self.assertIn("PASS or FAIL", starts[2]["prompt"])
    self.assertIn("suspect the units", starts[2]["prompt"])
    self.assertEqual(len(set(sessions(starts))), 1)
    self.assertEqual(self.tally(session)["bests"], 1)

  async def test_the_search_and_the_self_check_in_one_turn(self):
    task = "Write out/result.csv with the lowest total cost."
    better = {"write": {"out/result.csv": "1,1"}, "say": "Delivered a cheaper one."}
    on = dict(best=True, one_turn=True, second_way=True, gate=True, self_check=True)
    answer, session, starts = await self.play([GOOD, better, CHECKED], task, **on)
    self.assertEqual((answer, len(starts)), (better["say"], 2))
    for words in (harness.BEST_PATH, "Assume that a better one exists", "PASS or FAIL", "suspect the units", "\n5. Then test"):
      self.assertIn(words, starts[1]["prompt"])
    self.assertEqual((self.tally(session)["joined"], self.tally(session).get("self_checks")), (1, None))
    # Without the switch, or where nothing asks for the best, the self-check is a turn of its own.
    shutil.rmtree(self.workdir / "out")
    _, _, starts = await self.play([GOOD, CHECKED], "Write out/result.csv.", **on)
    self.assertEqual(len(starts), 2)
    self.assertIn("Before the work is handed in, test it", starts[1]["prompt"])
    shutil.rmtree(self.workdir / "out")
    _, _, starts = await self.play([GOOD, better], task, **{**on, "self_check": False})
    self.assertNotIn("PASS or FAIL", starts[1]["prompt"])

  async def test_a_joined_turn_that_the_clock_ends_leaves_the_self_check(self):
    self.short_times()
    for name, value in (("BEST_MIN_SEC", 1), ("BEST_MOST_SEC", 3)):
      self.addCleanup(setattr, harness, name, getattr(harness, name))
      setattr(harness, name, value)
    endless = {"say": "still searching", "sleep": 60}
    answer, session, starts = await self.play([GOOD, endless, CHECKED], "Write out/result.csv at the lowest cost.", seconds=60,
                                              best=True, one_turn=True, gate=True, self_check=True)
    self.assertEqual((answer, len(starts)), (CHECKED["say"], 3))
    self.assertNotIn("joined", self.tally(session))

  async def test_clashes_are_solved_before_anything_gets_cheaper(self):
    clash = gate.Finding("clash", "/app/out/result.csv", "1 overlap(s): pipe A goes through wall B")
    task = "Write out/result.csv at the lowest cost."
    with mock.patch.object(gate, "check", return_value=[clash]):
      _, session, starts = await self.play([GOOD] + [DONE] * 9, task, best=True, one_turn=True, gate=True, self_check=True)
    self.assertFalse([s for s in starts if harness.BEST_PATH in s["prompt"]])
    self.assertEqual(self.tally(session)["best_held"], 1)
    check, = [s["prompt"] for s in starts if "test it against the task" in s["prompt"]]
    self.assertTrue(check.startswith("An automatic check still finds"))
    self.assertIn("pipe A goes through wall B", check)
    # Once they are solved, by the last repair too, the search goes on.
    shutil.rmtree(self.workdir / "out")
    with mock.patch.object(gate, "check", side_effect=[[clash], [clash]] + [[]] * 9):
      _, session, starts = await self.play([GOOD] + [DONE] * 9, task, best=True, one_turn=True, gate=True, self_check=True)
    self.assertEqual((self.tally(session)["bests"], self.tally(session)["joined"]), (1, 1))

  async def test_no_search_for_a_better_one_when_it_makes_no_sense(self):
    for task, steps in (("Write out/result.csv.", [GOOD, CHECKED]), ("Write out/result.csv at the lowest cost.", [{"say": "done"}] * 4)):
      shutil.rmtree(self.workdir / "out", ignore_errors=True)
      _, session, starts = await self.play(steps, task, best=True, gate=True, self_check=True)
      self.assertFalse([s for s in starts if harness.BEST_PATH in s["prompt"]], task)
      self.assertNotIn("bests", self.tally(session))
    _, _, starts = await self.play([GOOD, CHECKED], "Write out/result.csv at the lowest cost.", seconds=600, best=True, gate=False, self_check=False)
    self.assertEqual(len(starts), 1)  # too little time

  async def test_a_search_that_the_clock_ends_leaves_the_self_check(self):
    self.short_times()
    for name, value in (("BEST_MIN_SEC", 1), ("BEST_MOST_SEC", 3)):
      self.addCleanup(setattr, harness, name, getattr(harness, name))
      setattr(harness, name, value)
    task, endless = "Write out/result.csv at the lowest cost.", {"say": "still searching", "sleep": 60}
    answer, session, starts = await self.play([GOOD, endless, CHECKED], task, seconds=60, best=True, gate=True, self_check=True)
    self.assertEqual((answer, len(starts)), (CHECKED["say"], 3))
    self.assertIn("main work is over", starts[2]["prompt"])
    self.assertNotIn("last_calls", self.tally(session))
    broken = {"write": {"out/result.json": "{"}, "say": "Delivered a cheaper one."}
    mended = {"write": {"out/result.json": "{}"}, "say": CHECKED["say"]}
    self.assertLess(self.seconds, 20)  # it may not take all the time there is
    shutil.rmtree(self.workdir / "out")
    answer, _, starts = await self.play([GOOD, broken, endless, mended], task, seconds=60, best=True, gate=True, self_check=True)
    self.assertEqual((answer, len(starts)), (CHECKED["say"], 4))  # the repair used up the time
    self.assertIn(harness.BEST_PATH, starts[1]["prompt"])
    self.assertIn("automatic check of your files", starts[2]["prompt"])
    shutil.rmtree(self.workdir / "out")
    late = {**GOOD, "sleep": 60}
    _, _, starts = await self.play([late] + [DONE] * 9, task, seconds=30, best=True, gate=True, self_check=True)
    self.assertGreater(len(starts), 1)
    self.assertFalse([s for s in starts if harness.BEST_PATH in s["prompt"]])  # the work itself is not done

  def test_what_asks_for_the_best(self):
    def asks(text):
      return harness.wants_best(self.session(text))
    for text in ("the lowest total installed cost", "Find the lightest frame", "minimise cost", "minimize the weight", "an optimal layout",
                 "the shortest possible route", "with as few joints... as few as possible", "the lowest\ntotal cost", "Least-cost design"):
      self.assertTrue(asks(text), text)
    for text in ("at least 3 m", "a minimum velocity of 0.6 m/s", "the lowest level of the building", "a light fixture", "the cost of each item",
                 "minimum clearance", "the best regards", "low voltage"):
      self.assertFalse(asks(text), text)

  async def test_repairs_leave_time_for_the_self_check(self):
    self.short_times()
    late = {"say": "still working", "sleep": 60}
    answer, session, starts = await self.play([late, late, CHECKED], seconds=40, gate=True, self_check=True)
    self.assertIn("does not exist", starts[1]["prompt"])
    self.assertIn("PASS or FAIL", starts[2]["prompt"])
    self.assertIn("main work is over", starts[2]["prompt"])
    self.assertEqual(self.tally(session)["self_checks"], 1)

  def test_a_failed_request_is_named_without_its_text(self):
    for text, kind in {
        "429: {\"message\":\"slow down\"}": "429", "503 status code (no body)": "503", "OpenAI API error (400): bad": "400",
        "Request timed out.": "timeout", "Connection error.": "connection", "Stream ended without finish_reason": "broken_stream",
        "ResourceExhausted: 32 of 32": "overload", "room 512 is secret": "other", "": "other", None: "other",
        '{"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}}': "429",
        '400 {"detail": "Function id: DEGRADED function cannot be invoked"}': "degraded",
        '429: {"code": "insufficient_quota"}': "no_credit",
    }.items():
      self.assertEqual(harness.error_kind(text), kind)
    causes = {kind: harness.cause(kind) for kind in ("429", "503", "timeout", "degraded", "other", "400", "401", "no_credit")}
    self.assertEqual(set(list(causes.values())[:5]), {"busy"})
    self.assertEqual(list(causes.values())[5:], ["refused", "denied", "denied"])

  async def test_failed_requests_are_counted_by_kind(self):
    _, session, _ = await self.play([{"say": "x", "stop": "error"}, GOOD], recovery=True)
    self.assertEqual(self.tally(session)["error_other"], 1)

  def test_a_short_task_keeps_no_time_for_the_self_check(self):
    on = harness.Switches(self_check=True)
    self.assertEqual([harness.check_time(t, on) for t in (None, 1200, 7200, 21600)], [0, 0, 1080, 1800])
    self.assertEqual(harness.check_time(21600, harness.Switches()), 0)

  async def test_the_list_of_requirements(self):
    _, _, starts = await self.play([GOOD, CHECKED], requirements=True, self_check=True)
    self.assertIn(harness.REQUIREMENTS, starts[0]["argv"][-1])
    self.assertIn("superseded", starts[0]["argv"][-1])
    self.assertIn(f"Compare them with {harness.REQUIREMENTS}", starts[1]["prompt"])

  async def test_a_pass_without_any_reply_starts_again_with_the_task(self):
    answer, _, starts = await self.play([{"exit": 1}, GOOD], recovery=True)
    self.assertEqual((answer, starts[1]["prompt"]), (GOOD["say"], "Write out/result.csv."))

  async def test_a_model_that_never_answers_is_an_error(self):
    for switches in ({}, ALL):
      (self.folder / "starts.jsonl").unlink(missing_ok=True)
      with self.assertRaisesRegex(RuntimeError, "before the model answered"):
        await self.play([{"exit": 3}] * 20, **switches)
    self.assertEqual(len((self.folder / "starts.jsonl").read_text().splitlines()), 1 + harness.MAX_RESUMES_IN_A_ROW)

  async def test_a_model_that_stays_away_ends_the_task(self):
    _, session, starts = await self.play([{"say": "x", "stop": "error"}] * 20, **{**ALL, "patience": False})
    self.assertEqual(len(starts), 1 + harness.MAX_RESUMES_IN_A_ROW)
    self.assertIn("giving up", session.logs)

  async def test_breaks_with_progress_between_them(self):
    broken = {"say": ["step"] * harness.PROGRESS, "exit": 1}
    answer, _, starts = await self.play([broken] * 6 + [GOOD], recovery=True)
    self.assertEqual((answer, len(starts)), (GOOD["say"], 7))
    (self.folder / "starts.jsonl").unlink()
    _, _, starts = await self.play([broken] * 30, recovery=True)
    self.assertEqual(len(starts), 1 + harness.MAX_RESUMES)

  async def test_no_file_list_means_no_gate(self):
    self.addCleanup(setattr, FakeSession, "timed_out", False)
    FakeSession.timed_out = True
    _, session, starts = await self.play([{"say": "done"}], gate=True)
    self.assertEqual(len(starts), 1)
    self.assertIn("the gate is off", session.logs)

  def short_times(self):
    for name in ("MIN_PASS_SEC", "STOP_BEFORE_SEC", "SELF_CHECK_SEC", "LAST_CALL_MIN_SEC", "FIX_MARGIN"):
      self.addCleanup(setattr, harness, name, getattr(harness, name))
      setattr(harness, name, 1)

  def test_a_last_call_fits_in_the_time_kept_for_it(self):
    for seconds in (600, 900, 1200, 3600, 21600):
      last_call, work_until = harness.plan(self.session("x", seconds), harness.Switches(gate=True))
      self.assertEqual(last_call, work_until)
      self.assertGreaterEqual(last_call - harness.STOP_BEFORE_SEC, harness.LAST_CALL_MIN_SEC, seconds)
      self.assertLessEqual(last_call, seconds / 4 + 1)

  def test_the_prompt_promises_only_time_the_agent_has(self):
    session = self.session("x", 1200)
    self.assertIn("about 19 minutes", harness.note(session))
    self.assertIn("about 15 minutes", harness.note(session, harness.Switches(gate=True)))

  async def test_last_call_when_time_runs_out(self):
    self.short_times()
    answer, session, starts = await self.play([{"say": "working", "sleep": 60}, FIXED], seconds=20, gate=True)
    self.assertEqual((answer, len(starts)), ("Complete summary.", 2))
    self.assertIn("Time is nearly up", starts[1]["prompt"])
    self.assertEqual(starts[0]["argv"], starts[1]["argv"])
    self.assertLess(self.seconds, 20)
    self.assertEqual(self.tally(session)["last_calls"], 1)

  async def test_a_last_call_names_what_is_missing(self):
    self.short_times()
    _, _, starts = await self.play([{"say": "working", "sleep": 60}, FIXED], seconds=20, gate=True)
    self.assertIn("do not exist yet:\n\n- out/result.csv\n", starts[1]["prompt"])
    (self.folder / "starts.jsonl").unlink()
    _, _, starts = await self.play([{**GOOD, "sleep": 60}, FIXED], seconds=20, gate=True)
    self.assertNotIn("do not exist yet", starts[1]["prompt"])

  async def test_work_without_any_file_is_stopped_halfway(self):
    self.short_times()
    answer, session, starts = await self.play([{"say": "searching", "sleep": 60}, FIXED], seconds=16, draft=True, recovery=True, gate=True)
    self.assertEqual((answer, len(starts)), ("Complete summary.", 2))
    self.assertIn("none of these files exists:\n\n- out/result.csv\n", starts[1]["prompt"])
    self.assertLess(self.seconds, 12)
    self.assertEqual((self.tally(session)["drafts"], self.tally(session).get("resumes")), (1, None))
    levels = [s["argv"][s["argv"].index("--thinking") + 1] for s in starts]
    self.assertEqual(levels, ["max", "medium"])

  async def test_work_with_a_first_version_is_left_alone(self):
    self.short_times()
    _, session, starts = await self.play([{**GOOD, "sleep": 9}], "Write out/result.csv and out/b.csv.", seconds=16, draft=True)
    self.assertEqual(len(starts), 1)
    self.assertNotIn("drafts", self.tally(session))
    (self.folder / "starts.jsonl").unlink()
    _, session, starts = await self.play([{"say": "Answered.", "sleep": 9}], "Which beam governs?", seconds=16, draft=True)
    self.assertEqual(len(starts), 1)  # the task names no file

  async def test_a_first_version_is_due_after_a_late_break(self):
    self.short_times()
    self.addCleanup(setattr, harness, "DRAFT_SHARE", harness.DRAFT_SHARE)
    harness.DRAFT_SHARE = 0
    self.addCleanup(setattr, harness.Supervisor, "watch", harness.Supervisor.watch)
    harness.Supervisor.watch = lambda _: None  # it would win the race against this short pass
    _, session, starts = await self.play([{"say": "x", "stop": "length"}, FIXED], seconds=300, draft=True, recovery=True)
    self.assertIn("none of these files exists", starts[1]["prompt"])
    self.assertEqual(len(starts), 2)

  async def test_a_cancelled_task_stays_cancelled(self):
    (self.folder / "scenario.json").write_text(json.dumps([{"say": "x", "sleep": 60}]))
    os.environ["HPLE_DRAFT"] = "1"
    work = asyncio.ensure_future(harness.solve(self.session("Write a.csv.", 600)))
    await asyncio.sleep(2)
    work.cancel()
    with self.assertRaises(asyncio.CancelledError):
      await work
    self.assertEqual(len((self.folder / "starts.jsonl").read_text().splitlines()), 1)

  async def test_the_first_prompt_lists_the_tools(self):
    _, _, starts = await self.play([GOOD, CHECKED], tools=True, self_check=True)
    self.assertIn("## Installed in the container", starts[0]["prompt"])
    self.assertNotIn("## Installed", starts[1]["prompt"])

  def test_symbols_note_only_for_drawings(self):
    on = harness.Switches(drawings=True)
    self.assertIn("legend", harness.note(self.session("Count the devices in drawings.pdf."), on))
    self.assertEqual(harness.note(self.session("Write a.csv."), on), harness.note(self.session("Write a.csv.")))

  def test_differences_are_counted(self):
    for reply, count in {
        "PASS": 0, "**PASS** All within 1 %.": 0, "All 12 agree.\n\nPASS": 0, "1. Load\n2) Area": 2, "**1.** Load": 1,
        "The loads differ.": 1, "1. Load\n\nPASS for the rest": 1, "12.5 kN is wrong": 1,
        "- Load\n- Area\n- Mass": 3, "1. Load\n- 5 kN, not 6": 1,
    }.items():
      self.assertEqual(harness.differences(reply), count, reply)

  def test_the_engineer_is_told_about_short_replies_and_drawings(self):
    session, on = self.session("Count the devices in drawings.pdf."), harness.Switches(recovery=True, drawings=True)
    agent = harness.Agent(session, on, self.folder, {}, "model", "m", True, 16384)
    for text in ("about 10000 words", "view_page", "legend"):
      self.assertIn(text, agent.note)

  async def test_configuration(self):
    relay = type("Relay", (), {"mcp_url": staticmethod(lambda name: f"http://relay/{name}")})
    session = self.session("x")
    session.mcp_servers = [{"name": "m"}]
    for on, expected in ((False, {"url": "http://relay/m", "timeout": 300}), (True, {"url": "http://relay/m", "timeout": 300, "exposure": "direct"})):
      harness.configure(self.folder, relay, session, {"FAKE_PI": str(self.folder), "PATH": "/usr/bin:/bin"}, harness.Switches(mcp_direct=on))
      self.assertEqual(json.loads((self.folder / "mcp.json").read_text())["mcpServers"], {"m": expected})

  async def test_servers_with_very_many_tools_are_searched(self):
    def tools(n, size=300):
      return [{"name": f"do_{i}", "description": "x" * size, "inputSchema": {"type": "object"}} for i in range(n)]
    offers = {"mail": tools(5), "sheets": tools(60), "plans": tools(400), "slow": None, "odd": "oops"}
    session = self.session("Write out/result.csv.")
    session.mcp_servers = [{"name": n, "url": f"http://box/{n}/mcp"} for n in offers]
    asked = []
    async def http(url, method="POST", headers=None, body=b"", timeout_sec=120):
      name, call = url.split("/")[3], json.loads(body)
      asked.append((name, call["method"]))
      if offers[name] is None:
        raise harness.taskbridge.TaskError("no answer")
      result = {"tools": offers[name]} if call["method"] == "tools/list" else {"protocolVersion": "1"}
      text = "gone" if offers[name] == "oops" else json.dumps({"jsonrpc": "2.0", "id": call.get("id"), "result": result})
      return {"status": 200, "headers": {}, "body": text.encode(), "truncated": False}
    session.http = http
    self.addCleanup(setattr, harness, "ASK_AGAIN_SEC", harness.ASK_AGAIN_SEC)
    harness.ASK_AGAIN_SEC = (0, 0)
    large = await harness.crowded(session)
    self.assertEqual({n: len(t) for n, t in large.items()}, {"slow": 0, "odd": 0, "plans": 400})
    self.assertEqual([n for n, call in asked if call == "tools/list"], ["mail", "sheets", "plans"])
    self.assertEqual(asked.count(("slow", "initialize")), 2)  # it may have been starting
    self.assertNotIn("oops", session.logs)
    # Names first, and no more of them than fit.
    text = harness.names_on_demand(large)
    self.assertLess(len(text), harness.MAX_NAMES + 200)
    self.assertIn("- plans: do_0, do_1, ", text)
    shown = text.split("- plans: ")[1].split("\n")[0]
    self.assertEqual(shown.count("do_"), 400)
    few = harness.names_on_demand({"plans": [f"do_{i}" for i in range(9000)]})
    self.assertLess(len(few), harness.MAX_NAMES + 50)
    self.assertEqual(few.count("do_") + int(re.search(r"and (\d+) more", few)[1]), 9000)
    self.assertIn("- slow: its tools could not be listed", text)
    # Pi is told which servers it has to search in, unless it goes back to the starter's settings.
    relay = type("Relay", (), {"mcp_url": staticmethod(lambda name: f"http://relay/{name}")})
    for on, expected in ((True, {"mail": "direct", "sheets": "direct", "plans": "deferred", "slow": "deferred", "odd": "deferred"}), (False, dict.fromkeys(offers))):
      harness.configure(self.folder, relay, session, {"FAKE_PI": str(self.folder), "PATH": "/usr/bin:/bin"}, harness.Switches(mcp_direct=on), large=large)
      servers = json.loads((self.folder / "mcp.json").read_text())["mcpServers"]
      self.assertEqual({n: s.get("exposure") for n, s in servers.items()}, expected)

  async def test_the_names_of_tools_are_in_the_first_prompt(self):
    async def crowded(session):
      return {"plans": ["make_page", "close_task"]}
    self.addCleanup(setattr, harness, "crowded", harness.crowded)
    self.addCleanup(setattr, harness.taskbridge.Session, "mcp_servers", [])
    harness.crowded = crowded
    for on in (True, False):
      session = self.session("Write out/result.csv.")
      session.mcp_servers = [{"name": "plans", "url": "http://box/mcp"}]
      self.session = lambda *args, kept=session: kept
      _, _, starts = await self.play([GOOD], mcp_direct=True, mcp_search=on)
      del self.session
      self.assertEqual("- plans: make_page, close_task" in starts[0]["prompt"], on)
      self.assertEqual(starts[0]["prompt"].startswith("Write out/result.csv."), True)

  def configured(self, model, base=None, **switches):
    os.environ["MODEL_NAME"] = model
    if base:
      os.environ[base] = "http://gateway"
    relay = type("Relay", (), {"mcp_url": None})
    name, _, sees, _ = harness.configure(self.folder, relay, self.session("x"), {"FAKE_PI": str(self.folder), "PATH": "/usr/bin:/bin"}, harness.Switches(**switches))
    entry = json.loads((self.folder / "models.json").read_text())["providers"][name]["models"][0]
    return entry, sees, json.loads((self.folder / "settings.json").read_text()).get("compaction")

  def test_model_limits(self):
    entry, sees, _ = self.configured("gemini-4-neon", "GOOGLE_GEMINI_BASE_URL")
    self.assertEqual((entry["contextWindow"], sees), (128000, False))  # as the starter
    entry, sees, compaction = self.configured("gemini-4-neon", "GOOGLE_GEMINI_BASE_URL", model_limits=True)
    self.assertEqual((entry["contextWindow"], entry["maxTokens"], sees), (1048576, 65536, True))
    self.assertNotIn("reasoning", entry)
    self.assertEqual(compaction, {"modelOverrides": {"google/gemini-4-neon": {"reserveTokens": 65536 + harness.REPLY_MARGIN}}})

  def test_the_newest_models(self):
    entry, sees, _ = self.configured("gemini-helium", "GOOGLE_GEMINI_BASE_URL", model_limits=True)
    self.assertEqual((entry["contextWindow"], entry["maxTokens"], sees), (1048576, 65536, True))
    for model in ("claude-opus-5-6", "claude-sonnet-5-6"):
      os.environ.pop("GOOGLE_GEMINI_BASE_URL", None)
      entry, sees, _ = self.configured(model, "ANTHROPIC_BASE_URL", model_limits=True)
      self.assertEqual((entry["contextWindow"], entry["maxTokens"], entry["reasoning"], sees), (1000000, 128000, True, True))
      self.assertTrue(entry["compat"]["forceAdaptiveThinking"])
      self.assertIsNone(entry["thinkingLevelMap"]["off"])  # a request that turns it off is refused

  def test_a_thinking_level_reaches_open_models(self):
    for model, window, reply, levels in (
        ("openai/gpt-oss-120b", 131072, 32768, {"off": "low"}),
        ("nvidia/nemotron-3.5-super-vl-120b-a12b", 262144, 32768, {"medium": "low", "off": "none"}),
        ("nvidia/nemotron-3-ultra-550b-a55b", 262144, 65536, {"off": "none"}),
        ("glm-5.2", 1000000, 64000, {"max": "max", "medium": "high", "off": "high"})):
      entry, sees, compaction = self.configured(model, model_limits=True)
      self.assertEqual(entry["thinkingLevelMap"], levels)
      self.assertEqual((entry["contextWindow"], entry["maxTokens"], entry["reasoning"], sees), (window, reply, True, False))
      self.assertFalse(entry["compat"]["supportsDeveloperRole"])
      # A full-length reply still fits when Pi has not summarised yet; Pi itself keeps 4,096 tokens.
      free = compaction["modelOverrides"][f"model/{model}"]["reserveTokens"]
      self.assertGreaterEqual(free, reply + 4096)
    self.assertNotIn("reasoning", self.configured("openai/gpt-oss-120b")[0])  # as the starter

  def test_a_small_window_is_left_alone(self):
    self.assertIsNone(self.configured("some-model")[2])

  async def test_a_model_that_sees_gets_the_viewer(self):
    os.environ.update(MODEL_NAME="gemini-4-neon", GOOGLE_GEMINI_BASE_URL="http://gateway")
    _, _, starts = await self.play([GOOD], drawings=True, model_limits=True)
    self.assertIn("view_page", starts[0]["argv"][-1])
    self.assertEqual((starts[0]["env"]["HPLE_VIEW"], starts[0]["env"]["HPLE_HOME"]), ("1", str(ROOT / "parts")))


BUSY, BAD = {"fails": "503: overloaded"}, {"fails": "400: not valid"}


class Patience(TaskCase):
  """What happens when the model does not answer."""

  def tally(self, session):
    return json.loads(re.search(r"harness-ple: (.*)", session.logs)[1])

  def sessions(self, starts):
    return [s["argv"][s["argv"].index("--session-id") + 1] for s in starts]

  def set(self, **values):
    for name, value in values.items():
      self.addCleanup(setattr, harness, name, getattr(harness, name))
      setattr(harness, name, value)

  async def test_an_outage_is_waited_out(self):
    steps = [{"say": ["step"], **BUSY}, BUSY, GOOD]
    answer, session, starts = await self.play(steps, probes=["503", "timeout", "", "503", ""], patience=True)
    self.assertEqual((answer, self.sessions(starts)), (GOOD["say"], ["work"] * 3))
    for start in starts[1:]:  # Pi has the task in its session, so it is not sent again
      self.assertIn("broke off", start["prompt"])
      self.assertNotIn("Write out/result.csv.", start["prompt"])
    tally = self.tally(session)
    self.assertEqual((tally["outages"], tally["probes"], tally.get("resumes")), (2, 5, None))
    self.assertEqual(tally["unsteady"], 1)

  async def test_outages_do_not_use_up_the_resumes(self):
    broken = [{"say": ["step"], "fails": "429: slow down"}] * (harness.MAX_RESUMES + 4)
    answer, _, starts = await self.play([*broken, GOOD], recovery=True, patience=True)
    self.assertEqual((answer, len(starts)), (GOOD["say"], len(broken) + 1))
    (self.folder / "starts.jsonl").unlink()
    answer, session, _ = await self.play([*broken, GOOD], recovery=True, patience=False)
    self.assertIn("giving up", session.logs)

  async def test_a_silent_model_is_not_a_finished_task(self):
    self.set(MAX_OUTAGE_SEC=0)
    with self.assertRaisesRegex(RuntimeError, r"before the model answered \(503\)"):
      await self.play([BUSY] * 20, probes=["503"] * 20, **ALL)

  async def test_a_key_that_never_worked_is_not_waited_for_long(self):
    steps, failures = [{"fails": "429: insufficient_quota"}] * 20, ["401: no key"] * 20
    with self.assertRaisesRegex(RuntimeError, "no_credit"):
      await self.play(steps, probes=failures, seconds=9000, patience=True)
    self.assertEqual(len((self.folder / "starts.jsonl").read_text().splitlines()), 1)

  async def test_an_account_that_ran_dry_can_be_topped_up(self):
    empty = {"fails": "429: insufficient_quota"}
    steps = [{"say": ["step"], **empty}, empty, GOOD]
    answer, _, starts = await self.play(steps, probes=["402: pay"] * 5, seconds=9000, patience=True)
    self.assertEqual((answer, self.sessions(starts)), (GOOD["say"], ["work"] * 3))

  async def test_a_refused_conversation_is_left(self):
    steps = [{"say": ["step"], "write": {"part.csv": "1"}, **BAD}, BAD, GOOD]
    answer, session, starts = await self.play(steps, seconds=9000, patience=True, restart=True, gate=True)
    self.assertEqual((answer, self.sessions(starts)), (GOOD["say"], ["work", "work", "work-1"]))
    self.assertIn("cannot be continued", starts[2]["prompt"])
    self.assertIn("part.csv", starts[2]["prompt"])
    self.assertTrue(starts[2]["prompt"].endswith("## Task\nWrite out/result.csv."))
    self.assertNotIn("small steps", starts[2]["prompt"])  # that is for replies that were too long
    self.assertEqual({s["argv"][s["argv"].index("--thinking") + 1] for s in starts}, {harness.THINKING})
    self.assertNotIn("waiting", session.logs)

  async def test_a_session_too_large_for_the_rate_limit_is_left(self):
    steps = [{"say": ["step"], **BUSY}, BUSY, BUSY, GOOD]  # and every small request is answered
    _, _, starts = await self.play(steps, seconds=9000, patience=True, restart=True)
    self.assertEqual(self.sessions(starts), ["work", "work", "work", "work-1"])

  async def test_refused_settings_give_way_to_those_of_the_starter(self):
    os.environ["MODEL_NAME"] = "openai/gpt-oss-120b"
    answer, session, starts = await self.play([BAD, GOOD], probes=["400: no such level"], patience=True, restart=True, model_limits=True)
    self.assertEqual((answer, self.sessions(starts)), (GOOD["say"], ["work", "work"]))
    entries = [json.loads(s["models"])["providers"]["model"]["models"][0] for s in starts]
    self.assertTrue(entries[0]["reasoning"])
    # at once, as waiting does not change what was sent
    self.assertEqual(session.logs.partition("going back to")[0].count("asking for one word"), 1)
    self.assertEqual(entries[1], {"id": "openai/gpt-oss-120b", "name": "openai/gpt-oss-120b", **harness.UNKNOWN_MODEL})
    self.assertEqual(self.tally(session)["plain"], 1)

  async def test_a_task_that_is_refused_from_the_start(self):
    # A description of a tool may be at fault, which the small request does not have.
    answer, session, starts = await self.play([BAD, GOOD], seconds=9000, patience=True, restart=True)
    self.assertEqual((answer, self.sessions(starts)), (GOOD["say"], ["work", "work"]))
    self.assertEqual((self.tally(session)["plain"], self.tally(session).get("restarts")), (1, None))

  async def test_good_work_is_not_counted_as_silence(self):
    self.set(MAX_OUTAGE_SEC=1)
    answer, _, _ = await self.play([{**GOOD, "sleep": 1.2}, BUSY, CHECKED], patience=True, gate=True, self_check=True)
    self.assertEqual(answer, CHECKED["say"])

  async def test_a_model_that_refuses_everything(self):
    _, session, starts = await self.play([{"say": ["step"], **BAD}] + [BAD] * 20, seconds=9000, patience=True, restart=True)
    self.assertEqual(self.sessions(starts), ["work", "work", "work-1", "work-2", "work-2"])
    self.assertIn("giving up", session.logs)

  async def test_the_small_request_cannot_block_the_work(self):
    answer, _, starts = await self.play([{"say": ["step"], **BUSY}, GOOD], probes=["503"] * 20, patience=True)
    self.assertEqual((answer, len(starts)), (GOOD["say"], 2))

  async def test_an_outage_leaves_the_later_passes_their_time(self):
    self.set(OUTAGE_WAITS_SEC=(99,), MIN_PASS_SEC=1, STOP_BEFORE_SEC=1, SELF_CHECK_SEC=1, LAST_CALL_MIN_SEC=1, FIX_MARGIN=1)
    steps = [{"say": ["step"], "write": GOOD["write"], **BUSY}, CHECKED]
    answer, session, starts = await self.play(steps, seconds=40, patience=True, gate=True, self_check=True)
    self.assertEqual((answer, len(starts)), (CHECKED["say"], 2))
    self.assertTrue(starts[1]["prompt"].startswith(harness.LATE))  # the work was not finished
    self.assertIn("PASS or FAIL", starts[1]["prompt"])
    self.assertNotIn("giving up", session.logs)

  async def test_an_outage_until_after_the_self_check_leaves_the_last_call(self):
    # The model has never answered before that. Even then the task is not lost.
    self.set(OUTAGE_WAITS_SEC=(99,), MIN_PASS_SEC=1, STOP_BEFORE_SEC=1, SELF_CHECK_SEC=1, LAST_CALL_MIN_SEC=1, FIX_MARGIN=1)
    steps = [BUSY, BUSY, BUSY, GOOD]  # the work, a repair as the file is missing, the self-check
    answer, _, starts = await self.play(steps, seconds=40, patience=True, gate=True, self_check=True)
    self.assertEqual((answer, len(starts)), (GOOD["say"], 4))
    self.assertIn("Time is nearly up", starts[3]["prompt"])
    self.assertIn("out/result.csv", starts[3]["prompt"])

  async def test_a_silent_small_request_leaves_them_their_time_too(self):
    self.set(MIN_PASS_SEC=1, STOP_BEFORE_SEC=1, SELF_CHECK_SEC=1, LAST_CALL_MIN_SEC=1, FIX_MARGIN=1)
    steps = [{"say": ["step"], "write": GOOD["write"], **BUSY}, CHECKED]
    answer, session, starts = await self.play(steps, seconds=16, probes=["silence"], patience=True, gate=True, self_check=True)
    self.assertEqual((answer, len(starts)), (CHECKED["say"], 2))
    self.assertIn("PASS or FAIL", starts[1]["prompt"])

  async def test_time_lost_to_failures_is_counted(self):
    run = harness.Run(self.session("x"), "model")
    await run.on_event({"type": "tool_execution_end"})
    failed = {"type": "message_end", "message": {"role": "assistant", "content": [], "stopReason": "error", "errorMessage": "429: x"}}
    await asyncio.sleep(0.05)
    await run.on_event(failed)
    self.assertTrue(0.05 <= run.lost < 1, run.lost)
    await run.on_event({"type": "auto_retry_start", "delayMs": 7000})
    await run.on_event({"type": "message_end", "message": {"role": "assistant", "content": [], "stopReason": "stop"}})
    self.assertTrue(7.05 <= run.lost < 8, run.lost)
    self.assertEqual(run.error, "")
    await run.on_event({"type": "compaction_end", "result": {"summary": "x"}})
    self.assertNotIn("compactions_failed", run.tally)
    await run.on_event({"type": "compaction_end", "errorMessage": "Summarization failed: 429"})
    self.assertEqual(run.tally["compactions_failed"], 1)

  def settings(self, seconds=None, **switches):
    relay = type("Relay", (), {"mcp_url": None})
    env = {"FAKE_PI": str(self.folder), "PATH": "/usr/bin:/bin"}
    harness.configure(self.folder, relay, self.session("x", seconds), env, harness.Switches(**switches))
    return json.loads((self.folder / "settings.json").read_text())

  def test_a_silent_request_cannot_take_the_whole_task(self):
    for seconds, minutes in ((600, 5), (7200, 12), (21600, 36), (90000, 60), (None, 60)):
      silence = self.settings(seconds, patience=True)["httpIdleTimeoutMs"] / 60000
      self.assertAlmostEqual(silence, minutes, delta=0.1)
      self.assertEqual(self.settings(seconds)["httpIdleTimeoutMs"], harness.SETTINGS["httpIdleTimeoutMs"])

  def test_tasks_do_not_retry_in_step(self):
    self.assertEqual(self.settings()["retry"], harness.SETTINGS["retry"])
    several = [self.settings(patience=True)["retry"] for _ in range(5)]
    self.assertGreater(len({p["baseDelayMs"] for p in several}), 1)
    for p in several:
      self.assertEqual(p["maxRetries"], 8)
      self.assertTrue(1500 <= p["baseDelayMs"] <= 2500 and 45000 <= p["maxAgentDelayMs"] <= 75000, p)


class Repository(unittest.TestCase):

  def test_switches_match_the_submission(self):
    text = (ROOT / "submission.yaml").read_text()
    names = {f"HPLE_{name.upper()}" for name in harness.Switches.__dataclass_fields__}
    self.assertEqual(set(re.findall(r'^  (HPLE_\w+): "[01]"$', text, re.M)), names)

  def test_only_the_tables_name_a_model(self):
    # A prompt or a rule made for one model can hold back the others. What differs between them is a fact
    # about their limits and settings, and stands in these tables.
    tables = ("GEMINI_4", "MODEL_LIMITS", "CLAUDE_5_6", "GEMINI_LEVELS")
    names = re.compile(r"nemotron|gemini|gemma|claude|opus|sonnet|\bgpt|\bglm|llama|qwen|deepseek|mistral|kimi|minimax", re.I)
    for file in sorted([*ROOT.glob("*.py"), *ROOT.glob("parts/*.py"), *ROOT.glob("tools/*.py")]):
      tree = ast.parse(file.read_text(encoding="utf-8"))
      apart = set()
      for node in ast.walk(tree):
        if (isinstance(node, ast.Assign) and any(getattr(t, "id", "") in tables for t in node.targets)
            or isinstance(node, ast.FunctionDef) and node.name == "provider"  # the settings that hold an address
            or isinstance(node, ast.Expr)):  # what explains the code
          apart.update(ast.walk(node))
      texts = [n.value for n in ast.walk(tree) if n not in apart and isinstance(n, ast.Constant) and isinstance(n.value, str)]
      self.assertEqual([t for t in texts if names.search(t)], [], file.name)
    guide = re.sub(r"/\*.*?\*/|//[^\n]*", "", (ROOT / "guide.ts").read_text(encoding="utf-8"), flags=re.S)
    self.assertIsNone(names.search(guide))

  def test_starter_files_are_unchanged(self):
    starter = {
        "task-tools.ts": "d57fe9024b30b6cf",
        "taskbridge.py": "2f15766091ff1be4",
        "serve.py": "3835a5f2b0a49a25",
        "package-lock.json": "47f90f401e029537",
        "package.json": "8f7872ae7c9695b9",
    }
    self.assertEqual({name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()[:16] for name in starter}, starter)


class Proofreading(TaskCase):
  """Delivered files are compared with the documents of the task before they go out."""

  PLAN = "Bays B21, B22, B23, B31 and B32 are of [solid oak][or][solid pine], [as indicated]."

  def setUp(self):
    super().setUp()
    (self.workdir / "plan.md").write_text(self.PLAN)

  def loads(self, *names):
    return {"out/result.csv": "".join(["bay_id,load\n", *(f"{name},5\n" for name in names)])}

  async def check(self, *steps, instruction="Write out/result.csv.", **on):
    shutil.rmtree(self.workdir / "out", ignore_errors=True)
    _, session, starts = await self.play(list(steps), instruction, **{"gate": True, "proofread": True, **on})
    self.tally = json.loads((re.search(r"harness-ple: (.*)", session.logs) or [0, "{}"])[1])
    return [s["prompt"] for s in starts[1:]]

  async def test_a_wrong_name_is_mended(self):
    wrong, right = ({"write": self.loads(*names), "say": "done"} for names in (("21", "22", "23", "31"), ("B21", "B22", "B23", "B31")))
    prompt, = await self.check(wrong, right)
    self.assertIn("/out/result.csv: writes 21, 22, 23 in the column `bay_id`, where the task's files write B21, B22, B23.", prompt)
    self.assertEqual((self.tally["gate_names"], self.tally["fixes"]), (1, 1))
    self.assertEqual(await self.check(right), [])
    for more in ({"proofread": False}, {"gate": False}):
      self.assertEqual(await self.check(wrong, **more), [])

  async def test_a_point_is_raised_twice_at_most(self):
    blank = {"write": {"out/result.csv": "bay,load\noak,[____]\n"}, "say": "done"}
    first, second, check = await self.check(*[blank] * 9, self_check=True)
    self.assertIn("has 1 place(s) that look unfinished, such as `[____]`", first)
    self.assertIn("These points are still there", second)
    self.assertIn("PASS or FAIL", check)

  async def test_a_blank_that_is_meant_to_be_one(self):
    for path in ("out/result.csv", str(self.workdir / "out/result.csv")):
      with self.subTest(path):
        meant = {"say": f"- **NOT NEEDED**: `{path}` whoever builds it fills this in."}
        _, check = await self.check({"write": {"out/result.csv": "bay,load\noak,[____]\n"}, "say": "done"}, meant, {"say": "DONE"}, self_check=True)
        self.assertIn("PASS or FAIL", check)

  async def test_one_file_of_a_package_is_judged(self):
    for said, left in (("out/p.zip: a.md, for a signature", ["b.md"]), ("a.md is a form", ["b.md"]), ("out/p.zip/a.md and out/p.zip/b.md", []), ("out/p.zip", [])):
      with self.subTest(said):
        said = re.sub(r"\bout/p\.zip", str(self.workdir / "out/p.zip"), said)
        package = {"out/p.zip": {"hex": archive({"in/a.md": "[____]", "b.md": "[____]"}).hex()}}
        prompts = await self.check({"write": package, "say": "done"}, {"say": f"NOT NEEDED: {said}"}, {"say": "DONE"}, instruction="Hand in out/p.zip.")
        self.assertEqual([re.findall(r"holds (\S+?), which", p) for p in prompts[1:]], [left] if left else [])

  async def test_the_choices_of_a_template(self):
    text = "Shelves of [solid oak][or][solid pine], [as indicated]."
    prompt, *_ = await self.check({"write": {"out/spec.md": text}, "say": "done"}, instruction="Write out/spec.md.")
    self.assertIn("has 4 passages in brackets that stand in the same brackets in a file of the task", prompt)

  async def test_the_documents_are_opened_once(self):
    for name in ("a.md", "b.md"):
      (self.workdir / name).write_text("Aisles must be 120 cm wide.")
    opened, texts = [], harness.Supervisor.texts

    async def count(supervisor, *args):
      opened.append(args)
      return await texts(supervisor, *args)

    wrong = {"write": self.loads("21", "22", "23", "31"), "say": "done"}
    with mock.patch.object(harness.Supervisor, "texts", count):
      self.assertEqual(len(await self.check(wrong, wrong, wrong, seconds=20000)), 2)
      self.assertEqual(len(opened), 1)
      opened.clear()
      await self.check(GOOD, proofread=False)
      self.assertEqual(opened, [])

  async def test_names_in_a_long_book_are_those_of_others(self):
    wrong = {"write": self.loads("21", "22", "23", "31"), "say": "done"}
    for longest, found in ((10**6, 1), (60, 0)):
      with mock.patch.object(harness.cover, "LONG", longest):
        self.assertEqual(len(await self.check(wrong, GOOD)), found)

  async def test_a_container_that_cannot_open_them(self):
    script(self.bin / "python3", "import sys; sys.exit('no')")
    prompt, = await self.check({"write": self.loads("21", "22", "23", "[____]"), "say": "done"}, GOOD)
    self.assertIn("look unfinished", prompt)
    self.assertNotIn("letter for letter", prompt)

  async def test_an_error_in_an_extra_does_not_end_the_work(self):
    self.surprised = True
    for name in ("a.md", "b.md"):
      (self.workdir / name).write_text("Aisles must be 120 cm wide.")
    with mock.patch.object(harness.proofread, "Sources", side_effect=KeyError("x")):
      answer, session, starts = await self.play([GOOD, CHECKED], gate=True, proofread=True, self_check=True, seconds=20000)
    self.assertEqual((answer, len(starts)), (CHECKED["say"], 2))
    self.assertIn("the gate failed: KeyError", session.logs)


if __name__ == "__main__":
  unittest.main()
