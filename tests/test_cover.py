"""COVER, CRITIC and RUN_ALONE. Invented tasks, no model."""

import json
import pathlib
import re
import shutil
import unittest

from .support import TaskCase, archive

import cover
import harness

ORDER = {"write": {"out/plan.csv": "a\n1\n", "out/requirements.csv": "need,source\nx,rules.md\n"}, "say": "The plan is in out/plan.csv."}
MEMO = {"write": {"out/memo.docx": {"hex": archive({"[Content_Types].xml": b"<x/>", "word/document.xml": b"<x/>"}).hex()}}, "say": "The pump is accepted."}


class Names(unittest.TestCase):

  def test_mentioned(self):
    text = cover.plain("Spec 26 05 73 rev B, clause 2; RFI-014A; basis of design")
    for path, there in (("/a/Basis_of_Design.pdf", True), ("/a/260573_short_circuit.docx", True), ("/a/RFI-014A_reply.pdf", True),
                        ("/a/site_survey.pdf", False), ("/a/rev2_notes.txt", False)):
      self.assertEqual(cover.mentioned(path, text), there, path)

  def test_what_is_a_document(self):
    files = {f"/app/{n}": (10, 0) for n in ("b/spec.PDF", "a.xlsx", "photo.png", "run.py", "README", "cloud.ply")}
    files.update({"/data/plan.dxf": (10, 0), "/app/core": (10**7, 0), "/app/.keep": (0, 0)})
    self.assertEqual(cover.choose(files, "/app/"), {
        "/app/README": "README", "/app/a.xlsx": "a.xlsx", "/app/b/spec.PDF": "b/spec.PDF", "/data/plan.dxf": "data/plan.dxf"})

  def test_uncited(self):
    self.assertEqual(cover.uncited(["b.md", "a.md"], [""]), [])  # so few need no list
    self.assertEqual(cover.uncited(["site.md", "code.md", "load.md"], ["code.md", "see LOAD"]), ["site.md"])

  def test_letter(self):
    self.assertTrue(cover.is_letter(["out/m.docx", "make.py", "requirements.csv"]))
    for names in ([], ["a.md"], ["m.docx", "calc.xlsx"], ["m.docx", "p.zip"]):
      self.assertFalse(cover.is_letter(names))


class Passes(TaskCase):

  def documents(self, *names):
    for name in names:
      (self.workdir / name).write_text("The gap must be 30 mm.")

  def tally(self, session):
    return json.loads(re.search(r"harness-ple: (.*)", session.logs)[1])

  async def test_documents_that_no_list_names_go_back(self):
    self.documents("rules.md", "site.md", "loads.md")
    more = {"write": {"out/requirements.csv": "need,source\nx,rules.md\ny,site.md\nz,loads.md\n"}, "say": "The plan now meets all."}
    answer, session, starts = await self.play([ORDER, more], "Write out/plan.csv and out/requirements.csv.", cover=True, gate=True)
    self.assertEqual((answer.startswith(more["say"]), len(starts)), (True, 2))
    self.assertIn("site.md", starts[1]["prompt"])
    self.assertIn("loads.md", starts[1]["prompt"])
    self.assertNotIn("- " + str(self.workdir / "rules.md"), starts[1]["prompt"])
    self.assertEqual((self.tally(session)["covers"], self.tally(session)["uncited"]), (1, 0))

  async def test_no_progress_ends_it(self):
    self.documents("rules.md", "site.md", "loads.md")
    _, _, starts = await self.play([ORDER] + [{"say": "Nothing to add."}] * 5, "Write out/plan.csv.", cover=True, gate=True)
    self.assertEqual(len(starts), 2)

  async def test_a_list_in_a_package_counts(self):
    self.documents("rules.md", "site.md", "loads.md")
    package = archive({"register.csv": "x,rules.md\ny,site.md\nz,loads.md\n"}).hex()
    _, _, starts = await self.play([{"write": {"out/p.zip": {"hex": package}}, "say": "Packed."}], "Write out/p.zip.", cover=True)
    self.assertEqual(len(starts), 1)

  async def test_a_memo_is_read_by_a_fresh_session(self):
    self.documents("rules.md", "site.md", "loads.md")
    steps = [MEMO, {"say": "1. The gap of 30 mm in rules.md is not stated."}, {"say": "The pump is accepted with a gap of 30 mm."}]
    answer, session, starts = await self.play(steps, "Write out/memo.docx.", critic=True, self_check=True, recovery=True)
    self.assertEqual(len(starts), 3)
    names = [s["argv"][s["argv"].index("--session-id") + 1] for s in starts]
    self.assertEqual(names, ["work", "critic", "work"])
    self.assertIn("edit,write", starts[1]["argv"])
    self.assertIn("senior engineer who signs", starts[1]["argv"][-1])
    self.assertIn("gap of 30 mm in rules.md", starts[2]["prompt"])
    self.assertTrue(answer.startswith(steps[2]["say"]))
    self.assertEqual(self.tally(session)["critic_points"], 1)

  async def test_documents_come_before_the_reader_of_a_memo(self):
    self.documents("rules.md", "site.md", "loads.md")
    more = {"write": {"out/requirements.csv": "need,source\nx,rules.md\ny,site.md\nz,loads.md\n"}, "say": "The memo now has all."}
    _, session, starts = await self.play([MEMO, more, {"say": "PASS"}], "Write out/memo.docx.", cover=True, sweep=True, critic=True, self_check=True, recovery=True)
    self.assertEqual([s["argv"][s["argv"].index("--session-id") + 1] for s in starts], ["work", "work", "critic"])
    self.assertIn("Before the draft goes out", starts[1]["prompt"])
    self.assertIn("site.md", starts[1]["prompt"])
    self.assertNotIn("demand something with a number", starts[1]["prompt"])
    self.assertEqual((self.tally(session)["covers"], self.tally(session)["uncited"]), (1, 0))
    self.assertNotIn("left_out", self.tally(session))

  async def test_a_memo_without_faults_is_left_alone(self):
    answer, _, starts = await self.play([MEMO, {"say": "PASS"}], "Write out/memo.docx.", critic=True, self_check=True)
    self.assertEqual((answer, len(starts)), (MEMO["say"], 2))

  async def test_a_silent_reader_leaves_the_self_check(self):
    _, _, starts = await self.play([MEMO, {"fails": "503 down", "exit": 1}, {"say": "Checked."}], "Write out/memo.docx.", critic=True, self_check=True)
    self.assertIn("PASS or FAIL", starts[-1]["prompt"])

  async def test_a_reader_that_breaks_off_goes_on(self):
    cut, away = {"say": "Let me think", "stop": "length"}, {"say": "x", "stop": "error"}
    steps = [MEMO, cut, away, {"say": "1. The gap is not stated."}, {"say": "Complete."}]
    on = dict(recovery=True, restart=True, patience=True, gate=True, self_check=True, critic=True, keep_task=True)
    _, session, starts = await self.play(steps, "Write out/memo.docx.", seconds=20000, **on)
    self.assertEqual([pathlib.Path(s["env"]["HPLE_TASK_FILE"]).name for s in starts], ["work.task.md"] + ["critic.task.md"] * 3 + ["work.task.md"])
    self.assertIn("must be a tool call", starts[2]["prompt"])
    self.assertIn("Go on from there", starts[3]["prompt"])
    tally = self.tally(session)
    self.assertEqual((tally["critic_resumes"], tally["outages"], tally["critic_points"]), (2, 1, 1))
    self.assertFalse({"resumes", "restarts", "last_calls"} & set(tally))  # those are of the engineer

  async def test_a_reader_that_fails_does_not_end_the_work(self):
    for broken, probes in (({"say": "Hm", "stop": "length"}, ()), ({"exit": 1}, ()), ({"say": "x", "stop": "error"}, ["429"] * 99)):
      with self.subTest(broken):
        shutil.rmtree(self.workdir / "out", ignore_errors=True)
        passes = 1 + harness.MAX_RESUMES_IN_A_ROW
        on = dict(recovery=True, restart=True, patience=True, gate=True, self_check=True, critic=True)
        answer, _, starts = await self.play([MEMO] + [broken] * passes + [{"say": "Checked, and complete as it is."}], "Write out/memo.docx.", seconds=20000, probes=probes, **on)
        self.assertEqual(len(starts), passes + 2)
        self.assertIn("PASS or FAIL", starts[-1]["prompt"])
        self.assertIn("max", starts[-1]["argv"])  # the thinking level of the work
        self.assertTrue(answer.startswith("Checked"))

  async def test_what_the_reader_changes_is_put_back(self):
    meddles = {"say": "PASS", "write": {"out/memo.docx": "nonsense"}}
    _, session, _ = await self.play([MEMO, meddles], "Write out/memo.docx.", keep_files=True, critic=True)
    self.assertNotEqual((self.workdir / "out/memo.docx").read_bytes(), b"nonsense")
    self.assertEqual(self.tally(session)["critic_undone"], 1)

  async def test_a_program_is_started_on_a_fresh_copy(self):
    for name, there in (("solve.py", True), ("plan.csv", False)):
      _, _, starts = await self.play([{"write": {name: "x = 1\n"}, "say": "Done."}], f"Write {name}.", run_alone=True, self_check=True)
      self.assertEqual("fresh copy of" in starts[-1]["prompt"], there)
      self.assertIs(harness.Switches.from_environment().run_alone, True)


SPEC = "1.1 Scope\nAll pipes.\n4.2 Gaps\nThe gap must be 30 mm.\n4.2.3 Sleeves\nNone.\n26.05 Tests\nOne.\n"


class Clauses(TaskCase):

  def cited(self, *rows, name="register.csv", head="need,document,clause"):
    return [c[2] for c in cover.citations(name, "\n".join([head, *rows]).encode(), ["/a/spec.md", "/a/site_plan.md"])]

  def test_citations(self):
    for row, clauses in (("gap,spec.md,4.2", ["4.2"]), ("gap,spec.md,cl. 4.2 and 4.2.3(a)", ["4.2", "4.2.3"]), ("gap,other.md,4.2", []),
                         ("gap,spec.md and site_plan.md,4.2", []), ("gap,spec.md,rev 1.2 page 3", []), ("gap,spec.md,12.05.2026", []),
                         ("gap,spec.md,10.5 mm", []), ("gap,spec.md,A.3.1", []), ("gap", [])):
      self.assertEqual(self.cited(row), clauses, row)
    self.assertEqual(self.cited("4.2,spec.md,x", head="need,document,remark"), [])  # no column for places
    self.assertEqual(cover.citations("register.md", b"need,document,clause\n", ["/a/spec.md"]), [])

  def test_unfounded(self):
    rows = [(2, "/a/spec.md", c) for c in ("4.2", "1.1", "26.5", "4.7", "4.2.4", "6.05")]
    self.assertEqual(cover.unfounded(rows, {"/a/spec.md": SPEC}), [f"row 2: {c} in spec.md" for c in ("4.7", "4.2.4", "6.05")])
    self.assertEqual(cover.unfounded(rows, {"/a/spec.md": "The gap must be 30 mm."}), [])  # shows no numbers at all

  async def test_a_clause_that_does_not_exist_goes_back_once(self):
    (self.workdir / "spec.md").write_text(SPEC)
    bad, good = ("need,document,clause\ngap,spec.md,%s\n" % c for c in ("4.7", "4.2"))
    for zipped in (False, True):
      name = "out/p.zip" if zipped else "out/register.csv"
      wrap = lambda t: {"hex": archive({"register.csv": t}).hex()} if zipped else t  # pylint: disable=cell-var-from-loop
      steps = [{"write": {name: wrap(bad)}, "say": "Done."}, {"write": {name: wrap(good)}, "say": "Corrected."}]
      _, session, starts = await self.play(steps, f"Write {name}.", gate=True, proofread=True, clauses=True)
      self.assertEqual(len(starts), 2, name)
      self.assertIn("row 2: 4.7 in spec.md", starts[1]["prompt"])
      self.assertIn('"gate_clauses": 1', session.logs)
      shutil.rmtree(self.workdir / "out")  # or it would be a file that the task came with
      _, _, starts = await self.play(steps, f"Write {name}.", gate=True, proofread=True, clauses=False)
      self.assertEqual(len(starts), 1)

  async def test_the_agent_may_insist(self):
    (self.workdir / "spec.md").write_text(SPEC)
    steps = [{"write": {"out/register.csv": "need,document,clause\ngap,spec.md,4.7\n"}, "say": "Done."}, {"say": "NOT NEEDED: out/register.csv, the clause is in the scan."}]
    _, _, starts = await self.play(steps, "Write out/register.csv.", gate=True, proofread=True, clauses=True)
    self.assertEqual(len(starts), 2)


class Limits(TaskCase):

  def limits(self, work, every):
    for name, value in (("TOKENS_WORK", work), ("TOKENS_ALL", every)):
      self.addCleanup(setattr, harness, name, getattr(harness, name))
      setattr(harness, name, value)
    for function in (harness.Agent.run, harness.Supervisor.time_for):  # defaults are fixed when it is defined
      self.addCleanup(setattr, function, "__defaults__", function.__defaults__)
      function.__defaults__ = (*function.__defaults__[:-1], work)

  async def test_the_work_ends_and_a_last_call_follows(self):  # 22 tokens a reply
    self.limits(40, 100)
    steps = [{**ORDER, "say": ["one", "two"], "sleep": 20}, {"say": "The plan is finished."}]
    answer, session, starts = await self.play(steps, "Write out/plan.csv.", seconds=9000, token_limit=True, gate=True, self_check=True, recovery=True)
    self.assertEqual(len(starts), 2)
    self.assertLess(self.seconds, 15)
    self.assertTrue(answer.startswith("The plan is finished."))
    self.assertIn('"token_stops": 1', session.logs)

  async def test_nothing_follows_above_the_second_limit(self):
    self.limits(20, 21)
    _, _, starts = await self.play([{**ORDER, "sleep": 20}], "Write out/plan.csv.", seconds=9000, token_limit=True, gate=True, self_check=True, recovery=True)
    self.assertEqual(len(starts), 1)

  async def test_far_from_the_limit_nothing_changes(self):
    _, _, starts = await self.play([ORDER], "Write out/plan.csv.", seconds=9000, token_limit=True, gate=True, self_check=True)
    self.assertEqual(len(starts), 2)

  def test_reports_that_do_not_apply(self):
    session = self.session("Write a memo.")
    for on in (True, False):
      self.assertEqual("belongs to what is really there" in harness.note(session, harness.Switches(applies=on)), on)


RULES = "1 General\nThis is a note of 3 pages.\n4.2 Gaps\nThe gap must be at least 30 mm.\n4.3 Loads\nThe load shall not exceed\n12 kN. Paint is blue.\n"


class Sweep(TaskCase):

  def test_duties(self):
    self.assertEqual(cover.duties(RULES), [("4.2", "4.2 Gaps The gap must be at least 30 mm."), ("4.3", "4.3 Loads The load shall not exceed 12 kN.")])
    self.assertEqual(cover.duties("The pipe must be clean.\n\n5.1 It is 3 m long."), [])

  def test_left_out(self):
    texts = {"/a/rules.md": RULES, "/a/old_rules_superseded.md": RULES}
    found = lambda *lists: [(c, p) for p, c, _ in cover.left_out(texts, lists)]
    both = [("4.2", "/a/rules.md"), ("4.3", "/a/rules.md")]
    self.assertEqual(found(), both)
    self.assertEqual(found("gap,30 mm,rules.md,4.2\nload,12 kN,rules.md,"), [])  # by clause, and by value
    self.assertEqual(found("gap,30 mm,other.md,4.2"), both)  # of another document
    self.assertEqual(found("gap,rules.md,4.2.1"), both[:0] + both[1:])  # a part of it is a row of its own

  def test_a_demand_before_the_first_clause(self):
    texts = {"/a/rules.md": "All pipes shall be 20 mm apart.\n\n" + RULES}
    self.assertEqual([c for _, c, _ in cover.left_out(texts, [])], ["", "4.2", "4.3"])

  def test_a_clause_with_another_value(self):
    found = lambda row: [c for _, c, _ in cover.left_out({"/a/rules.md": RULES}, ["load,12 kN,rules.md,4.3\n" + row])]
    for row in ("gap,50 mm,rules.md,4.2", "gap,50,mm,rules.md,4.2", "gap >= 3 mm,rules.md,clause 4.2", "gap,300,mm,rules.md,4.2,row 30"):
      self.assertEqual(found(row), ["4.2"], row)
    for row in ("gap,30.0,mm,rules.md,4.2", "gap,0.030 m,rules.md,4.2", "gap,3 cm,rules.md,4.2", "gap,see there,rules.md,4.2", "gap,see page 7,rules.md,4.2",
                "R-07,gap,see there,rules.md,4.2", "gap,see there,rules_2.md; rules.md,4.2"):
      self.assertEqual(found(row), [], row)
    self.assertEqual(found("gap,50 mm,rules.md,4.2\ngap,30 mm,rules.md,4.2"), [])  # another row has it

  def test_only_what_is_superseded_itself_is_left_out(self):
    for head, count in (("SUPERSEDED\n", 0), ("Status: superseded\n", 0), ("Rev 3, superseded: rev 2\n", 2), ("Supersedes rev 2.\n", 2)):
      self.assertEqual(len(cover.left_out({"/a/rules.md": head + RULES}, [])), count, head)

  def test_a_long_standard_counts_only_where_it_is_cited(self):
    texts = {"/a/rules.md": "See STD-9, 4.3.", "/a/std-9.md": RULES + "x\n" * cover.LONG}
    self.assertEqual([c for _, c, _ in cover.left_out(texts, [])], ["4.3"])

  async def test_what_no_list_has_goes_back(self):
    for name in ("rules.md", "site.md", "loads.md"):
      (self.workdir / name).write_text(RULES if name == "rules.md" else "Nothing.")
    first = {"write": {"out/plan.csv": "a\n1\n", "out/requirements.csv": "need,source,clause\ngap,rules.md,4.2\nnone,site.md,\nnone,loads.md,\n"}, "say": "Done."}
    more = {"write": {"out/requirements.csv": "need,source,clause\ngap,rules.md,4.2\nload,rules.md,4.3\nnone,site.md,\nnone,loads.md,\n"}, "say": "Now complete."}
    for on, passes in ((True, 2), (False, 1)):
      shutil.rmtree(self.workdir / "out", ignore_errors=True)
      _, session, starts = await self.play([first, more], "Write out/plan.csv and out/requirements.csv.", cover=True, sweep=on, gate=True, proofread=True)
      self.assertEqual(len(starts), passes)
      if on:
        self.assertIn("4.3: 4.3 Loads The load shall not exceed 12 kN.", starts[1]["prompt"])
        self.assertNotIn("30 mm", starts[1]["prompt"])
        self.assertNotIn("named nowhere", starts[1]["prompt"])
        self.assertIn('"left_out": 0', session.logs)
