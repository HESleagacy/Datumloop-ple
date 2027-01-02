"""The gate: which paths a text names, what counts as damaged, what is reported."""

import io
import os
import shutil
import time
import unittest
import zipfile
from unittest import mock

from tests.support import TaskCase, archive, script, workbook
from tests.test_extract import OFFICE, PACKAGE, docx, p, pdf, xlsx

import gate
import proofread
import taskbridge


def ifc(*records) -> bytes:
  return ("ISO-10303-21;\nDATA;\n" + "\n".join(records) + "\nENDSEC;\nEND-ISO-10303-21;\n").encode()


class Shapes(unittest.TestCase):
  SHAPE = "#9=IFCSHAPEREPRESENTATION(#1,'Body','SweptSolid',(#8));"
  PIPE = "#{0}=IFCPIPESEGMENT('id{0}',$,'Pipe; no. ''{0}'', (new)',$,$,{1},{2},$,.RIGIDSEGMENT.);"

  def test_elements_without_a_shape(self):
    sound, bare = self.PIPE.format(20, "#5", "#6"), self.PIPE.format(21, "#6", "$")
    self.assertEqual(gate.inspect("a.ifc", ifc(self.SHAPE, sound)), [])
    (kind, text), = gate.inspect("a.ifc", ifc(self.SHAPE, sound, bare))
    self.assertEqual(kind, "unreadable")
    self.assertIn("1 of 2 elements without a shape (1 IFCPIPESEGMENT)", text)

  def test_what_may_have_no_shape(self):
    bare = self.PIPE.format(21, "#5", "$")
    parts = "#30=IFCRELAGGREGATES('r',$,'Parts, all',$,#21,(#20,#22));"
    self.assertEqual(gate.inspect("a.ifc", ifc(self.SHAPE, self.PIPE.format(20, "#5", "#6"), bare, parts)), [])
    self.assertEqual(gate.inspect("a.ifc", ifc(self.SHAPE, "#3=IFCSPACE('s',$,'Hall',$,$,#5,$,$,.ELEMENT.,.INTERNAL.,$);")), [])
    self.assertEqual(gate.inspect("a.ifc", ifc(bare)), [])  # a model without any geometry

  def test_a_large_or_broken_model_is_read_quickly(self):
    began = time.monotonic()
    gate.inspect("a.ifc", ifc(self.SHAPE, *[self.PIPE.format(n, "#5", "#6") for n in range(10, 30000)], "#7=IFCWALL('" + "''" * 20000))
    self.assertLess(time.monotonic() - began, 5)


class NamedPaths(unittest.TestCase):

  def named(self, text, *expected):
    self.assertEqual(gate.named_paths(text), list(expected), text)

  def test_finds_paths(self):
    self.named("Save it to /app/out/report.pdf.", "/app/out/report.pdf")
    self.named("Put `summary.csv` and (calc/loads.xlsx) in /app/output/.", "summary.csv", "calc/loads.xlsx", "/app/output/")
    self.named('Fill in "Load Schedule rev B.xlsx", then stop.', "Load Schedule rev B.xlsx")
    self.named("Files: a.csv, b.json; and C.PDF", "a.csv", "b.json", "C.PDF")
    self.named("Write ./out/a.csv twice: ./out/a.csv", "./out/a.csv")
    self.named("Run `python3 /app/in/model.py`, then `python3 run.py`.", "/app/in/model.py", "run.py")
    self.named("Use /app/data/v1.2/set", "/app/data/v1.2/set")

  def test_ignores_what_only_looks_like_a_path(self):
    for text in ("Use kN/m and/or N/A, 3/4 in, 24/7.", "See https://example.org/a/b.pdf for it.", "e.g. fig. 2, i.e. v1.5",
                 "Name each one <tag>.pdf or *.csv or {id}.json", "/app/<name>/x.csv", "a ratio of 1/2.5 at 60 km/h",
                 "It said 'read the csv and the pdf'."):
      self.named(text)

  def test_roots(self):
    self.assertEqual(gate.roots("/app", ["/app/out/a.csv", "/srv/x/b.pdf", "/tmp/c.csv", "d.csv"]), ["/app", "/srv/x", "/tmp/c.csv"])
    self.assertEqual(gate.roots("/", ["/app/a.csv"]), ["/"])  # its system folders are skipped
    self.assertEqual(gate.roots("/", ["/tmp/out/a.csv", "/usr/lib/x.json"]), ["/", "/tmp/out"])
    self.assertEqual(gate.roots("/root", ["/root/out/a.csv", "/tmp"]), ["/root"])
    self.assertTrue(gate.covered("/tmp/out/a.csv", ["/", "/tmp/out"]))
    self.assertFalse(gate.covered("/tmp/b.csv", ["/", "/tmp/out"]))


class Inspect(unittest.TestCase):

  def kinds(self, name, data):
    return [kind for kind, _ in gate.inspect(name, data)]

  def test_sound_files(self):
    good = workbook('<c r="A1"><v>1</v></c><c r="A2"><f>A1*2</f><v>2</v></c><c r="A3" t="str"><f>"a"</f><v></v></c><c r="A4"/>')
    for name, data in {"a.json": b'{"a": 1}', "a.csv": b"a,b", "a.pdf": b"%PDF-1.7\n...\n%%EOF\n", "a.xlsx": good,
                       "a.zip": archive({"in/a.csv": "1", "in/b.xlsx": good}), "a.bin": b"", "script.sh": b"",
                       "a.docx": archive({"[Content_Types].xml": "<x/>", "word/document.xml": "<x/>"})}.items():
      self.assertEqual(self.kinds(name, data), [], name)

  def test_faulty_files(self):
    for name, data, kind in (
        ("a.csv", b" \n", "empty"), ("a.json", b"{'a': 1}", "damaged"), ("a.pdf", b"%PDF-1.7\ncut", "damaged"),
        ("a.xlsx", b"not a zip", "damaged"), ("a.docx", archive({"word/document.xml": "<x/>"}), "damaged"), ("a.zip", archive({}), "empty"),
        ("a.zip", archive({"a.csv": ""}), "empty"), ("a.zip", archive({"a.csv": "1" * 99})[:-30], "damaged"),
        ("a.xlsx", workbook('<c r="A1" t="e"><f>1/0</f><v>#DIV/0!</v></c>'), "unreadable"),
        ("a.xlsx", workbook('<c r="A1"><f>SUM(B1:B2)</f><v></v></c>'), "unreadable"),
        ("a.xlsx", workbook('<c r="A1"><f>SUM(B1:B2)</f></c>'), "unreadable"),
        ("a.zip", archive({"b.xlsx": workbook('<c r="A1"><f>B1</f></c>')}), "unreadable")):
      self.assertEqual(self.kinds(name, data), [kind], name)

  def test_a_damaged_package(self):
    out, text = io.BytesIO(), " ".join(str(n * n * 7919 % 100_003) for n in range(3000))
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
      z.writestr("word/document.xml", f"<x>{text}</x>")
      z.writestr("[Content_Types].xml", "<x/>")
    kinds = set()
    for at in range(100, 2000, 100):  # wherever it is, Python must not stop here
      broken = bytearray(out.getvalue())
      broken[at : at + 40] = bytes(40)
      kinds |= {(name, *self.kinds(name, bytes(broken))) for name in ("a.zip", "a.docx")}
    self.assertEqual(kinds, {("a.zip", "damaged"), ("a.docx", "damaged")})

  def without(self, data, *names, **more):
    """The same archive without some of its files, and with others."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
      return archive({**{n: z.read(n) for n in z.namelist() if n not in names}, **more})

  def test_a_part_that_is_not_there(self):
    row = '<row r="1"><c r="A1"><v>1</v></c></row>'
    book = xlsx({"One": row, "Two": row})
    self.assertEqual(self.kinds("a.xlsx", book), [])
    ((kind, text),) = gate.inspect("a.xlsx", self.without(book, "xl/worksheets/s1.xml"))  # libraries just leave the sheet out
    self.assertEqual((kind, text[:86]), ("damaged", "does not open: its part xl/worksheets/s1.xml is not in it, though another refers to it"))
    memo = docx(p("Shelves"))
    links = {
        "": False, "media/photo.png": False, "/word/media/photo.png": False, "media/a%20b.png": False, "MEDIA/Photo.PNG": False, "../word/media/photo.png": False,
        "#place": False, "media/other.png": True, "/media/photo.png": True, "document.xml#place": False, "gone.xml#place": True}
    pictures = {"word/media/photo.png": "x", "word/media/a b.png": "x"}
    for target, bad in links.items():
      for mode in ("", ' TargetMode="External"'):
        link = f'<Relationships xmlns="{PACKAGE}/relationships"><Relationship Id="r9" Type="{OFFICE}/image" Target="{target}"{mode}/></Relationships>'
        data = self.without(memo, **pictures, **{"word/_rels/document.xml.rels": link})
        self.assertEqual(self.kinds("a.docx", data), ["damaged"] * (bad and not mode), (target, mode))

  def test_a_damaged_picture(self):
    data = bytearray(self.without(docx(p("Shelves")), **{"word/media/photo.png": "0123456789" * 9}))
    self.assertEqual(self.kinds("a.docx", bytes(data)), [])
    data[data.index(b"0123456789") + 5] = 0  # not compressed, so that only its checksum tells
    ((kind, text),) = gate.inspect("a.docx", bytes(data))
    self.assertEqual((kind, text[:59]), ("damaged", "does not open: its part word/media/photo.png is damaged; wr"))

  def test_files_that_do_not_parse(self):
    twice = '<w:document xmlns:w="u"><w:p a="1" a="2"/></w:document>'
    for name, data, bad in (
        ("a.docx", archive({"[Content_Types].xml": "<x/>", "word/document.xml": twice}), True),
        ("a.docx", archive({"[Content_Types].xml": "<x/>", "word/document.xml": "<x/>", "word/_rels/document.xml.rels": "<x>"}), True),
        ("a.svg", b"<svg><g></svg>", True), ("a.svg", b"<svg/>", False), ("a.xml", "<?xml version='1.0' encoding='UTF-16'?><a/>".encode("utf-16"), False),
        ("a.dxf", b"0\nSECTION\n0\nENDSEC\n", True), ("a.dxf", b"  0\r\nENDSEC\r\n  0\r\nEOF\r\n", False), ("a.dxf", b"AutoCAD Binary DXF\r\n\x1a\0", False)):
      self.assertEqual(self.kinds(name, data), ["damaged"] * bad, (name, data[:40]))

  def test_empty_cell_does_not_swallow_the_next_one(self):
    sheet = workbook('<c r="A1" s="1"/><c r="A2"><f>B1</f><v>3</v></c><c r="A3" s="2"/><c r="A4"><v>4</v></c>')
    self.assertEqual(self.kinds("a.xlsx", sheet), [])


class Check(TaskCase):

  async def findings(self, instruction, write, before=()):
    for name in before:
      self.put(name, "source")
    session = self.session(instruction)
    named = gate.named_paths(instruction)
    watched = gate.roots(session.workdir, named)
    start = await gate.snapshot(session, watched)
    self.assertEqual({p.rpartition("/app/")[2] for p in start}, set(before))
    for name, data in write.items():
      self.put(name, data)
    return [(f.kind, f.path.rpartition("/app/")[2]) for f in await gate.check(session, named, watched, start)]

  def put(self, name, data):
    path = self.workdir / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode())

  async def test_complete_delivery(self):
    text = "Read inputs/a.csv. Write 'my report.pdf' and result.csv to the out folder."
    self.assertEqual(await self.findings(text, {"out/my report.pdf": pdf("All is well"), "out/result.csv": "1"}, ["inputs/a.csv"]), [])

  async def test_reports(self):
    self.assertEqual(await self.findings("Read in.csv, write out.csv.", {}, ["in.csv"]), [("nothing", ""), ("missing", "out.csv")])

  async def test_reports_faulty_content(self):
    self.assertEqual(await self.findings("Write a.csv and b.json.", {"a.csv": "", "b.json": "{"}), [("empty", "a.csv"), ("damaged", "b.json")])

  async def test_does_not_blame_the_inputs(self):
    self.assertEqual(await self.findings("Read bad.json, write out.csv.", {"out.csv": "1"}, ["bad.json"]), [])

  async def test_a_file_inside_a_delivered_package_is_not_missing(self):
    write = {"out/p.zip": archive({"calc/a.csv": "1"})}
    self.assertEqual(await self.findings("Hand in out/p.zip with a.csv and b.csv.", write), [("missing", "b.csv")])

  async def test_work_in_an_application(self):
    session = self.session("Reply to the mail.")
    session.mcp_servers = [{"name": "mail", "url": "http://x"}]
    self.assertEqual(await gate.check(session, [], [session.workdir], {}), [])

  async def test_half_a_listing_is_no_listing(self):
    session = self.session("x")
    session.timed_out = True
    with self.assertRaises(taskbridge.TaskError):
      await gate.snapshot(session, [session.workdir])
    self.assertFalse([p for p in os.listdir("/tmp") if p.startswith(".listing-")])

  def test_many_files_are_shown_as_folders(self):
    files = {f"/app/in/a/b/c/{n}.pdf": (1, 1) for n in range(70)}
    self.assertEqual(gate.describe({**files, "/app/x": (1, 1), "/data/y.csv": (1, 1)}, "/app/"),
                     "/app/: 1 other\n/app/in/a/b/: 70 pdf\n/data/: 1 csv")
    self.assertTrue(gate.describe({f"/d{n}/a.csv": (1, 1) for n in range(70)}, "/").endswith("and 10 more folders"))

  async def packed(self, instruction, files):
    for name, data in files.items():
      self.put(name, data)
    os.utime(self.workdir / next(iter(files)), (1, 1))  # the first one is old
    session = self.session(instruction)
    named = gate.named_paths(instruction)
    written = await gate.pack(session, named, gate.roots(session.workdir, named), {})
    if not written:
      return None
    with zipfile.ZipFile(self.workdir / written[0]) as z:
      return {n: z.read(n).decode() for n in z.namelist()}

  async def test_pack(self):
    text = "Hand in out/p.zip with calc/a.csv."
    self.assertEqual(await self.packed(text, {"old/calc/a.csv": "draft", "new/calc/a.csv": "final"}), {"calc/a.csv": "final"})

  async def test_pack_from_the_folder(self):
    self.assertEqual(await self.packed("Hand in out/p.zip.", {"out/a.csv": "1", "out/in/b.csv": "2", "c.csv": "3"}), {"a.csv": "1", "in/b.csv": "2"})

  async def test_pack_leaves_an_archive_alone(self):
    self.assertIsNone(await self.packed("Hand in out/p.zip with a.csv.", {"a.csv": "1", "out/p.zip": "broken"}))
    self.assertIsNone(await self.packed("Hand in q.zip.", {"a.csv": "1"}))  # nothing says what belongs in it

  async def test_deleted_input_and_clutter(self):
    session = self.session("Read a.csv.")
    self.put("a.csv", "1")
    self.put(".git/b.json", "{")
    start = await gate.snapshot(session, [session.workdir])
    self.assertEqual([p.rpartition("/")[2] for p in start], ["a.csv"])
    os.remove(self.workdir / "a.csv")
    found = await gate.check(session, ["a.csv"], [session.workdir], start)
    self.assertIn("is gone", " ".join(map(str, found)))
    self.assertFalse([p for p in os.listdir("/tmp") if p.startswith(".listing-")])



class Layout(Check):
  OLD, NEW = "tag,flow_l_s\nP1,2\n", "Tag,Flow L/s\nP1,2\n"

  async def found(self, before, write, layout=True):
    shutil.rmtree(self.workdir)
    self.workdir.mkdir()
    for name, data in before.items():
      self.put(name, data)
    session = self.session(f"Bring the files in inputs up to date. Write them to {self.workdir}/out/.")
    named = gate.named_paths(session.instruction)
    start = await gate.snapshot(session, [session.workdir])
    for name, data in write.items():
      self.put(name, data)
    found = await gate.check(session, named, [session.workdir], start, layout=layout)
    return [f for f in found if f.kind == "layout"]

  async def test_a_new_version_keeps_its_layout(self):
    old = {"inputs/P1/pumps.csv": self.OLD}
    finding, = await self.found(old, {"out/pumps.csv": self.NEW})
    self.assertIn("inputs/P1/pumps.csv, but lacks 2 of 2", finding.text)
    self.assertEqual(await self.found(old, {"out/pumps.csv": self.NEW}, layout=False), [])
    self.assertEqual(await self.found(old, {"out/pumps.csv": self.OLD.replace("2", "3")}), [])
    self.assertEqual(await self.found(old, {"out/valves.csv": self.NEW}), [])
    finding, = await self.found(old, {"out/new.zip": archive({"a/pumps.csv": self.NEW})})
    self.assertIn("holds a/pumps.csv, which seems to be", finding.text)

  async def test_which_version_counts(self):
    both = {"inputs/P0/pumps.csv": "a,b\n1,2\n", "inputs/P1/pumps.csv": self.OLD}
    self.assertEqual(await self.found(both, {"out/pumps.csv": self.OLD}), [])
    renamed = {"inputs/pumps_rev1.csv": "tag,flow_l_s\nP1,2\n"}
    self.assertEqual(len(await self.found(renamed, {"out/pumps_rev2.csv": "tag,Flow\nP1,2\n"})), 1)
    self.assertEqual(await self.found(renamed, {"out/pumps_rev2.csv": "x,y\nP1,2\n"}), [])  # nothing in common
    self.assertEqual(await self.found({"inputs/1.csv": self.OLD}, {"out/2.csv": "tag,y\n1,2\n"}), [])
    self.assertEqual(await self.found({"inputs/a.json": "{broken"}, {"out/a.json": "{}"}), [])


class Proofread(Check):
  """The same, with the names and blanks in the task's documents."""

  async def findings(self, instruction, write, before=()):
    shutil.rmtree(self.workdir)
    self.workdir.mkdir()
    real, sources = gate.check, proofread.Sources([instruction, "Bays B21, B22, B23 and B31."])

    async def check(*args):
      return await real(*args, sources)

    with mock.patch.object(gate, "check", check):
      return await super().findings(instruction, write, before)

  async def test_what_is_handed_in(self):
    blank, out = "load: [____]", self.workdir / "out"
    for instruction, files, found in (
        ("Write out/a.md.", ("out/a.md", "notes.md", "work/b.md"), ["out/a.md"]),  # the others are working files
        (f"Put the files in {out}/ please.", ("out/a.md", "out/in/b.md", "notes.md"), ["out/a.md", "out/in/b.md"]),
        (f"The files are in {self.workdir}. Write a.md.", ("a.md", "notes.md"), ["a.md"]),
        (f"The files are in {self.workdir}/ now. Write a.md.", ("a.md", "notes.md"), ["a.md"]),
        (f"The files are in {self.workdir}/. Tell me what to do.", ("a.md", "notes.md"), ["a.md", "notes.md"]),  # it names none
    ):
      with self.subTest(instruction):
        self.assertEqual(await self.findings(instruction, dict.fromkeys(files, blank)), [("unfinished", name) for name in found])
    package = {"p.zip": archive({"a.md": blank}), "notes.md": blank}
    self.assertEqual(await self.findings("Write out/a.md.", package), [("missing", "out/a.md"), ("unfinished", "p.zip")])

  async def test_large_files_are_read_in_parts(self):
    files = {"a.json": '{"rows": [' + "1, " * 60 + "1]}", "b.json": '{"rows": [' + "1, " * 60}
    for part, large, room, found in ((40, 9999, 9999, True), (9999, 9999, 9999, True), (40, 150, 9999, False), (40, 9999, 300, False)):
      with mock.patch.multiple(gate, MAX_BYTES=part, MAX_LARGE=large, MAX_ROOM=room), mock.patch.object(gate.uuid, "uuid4", return_value=mock.Mock(hex=f"test-{os.getpid()}")):
        self.assertEqual(await self.findings("Write a.json and b.json.", files), [("damaged", "b.json")] * found, (part, large, room))
        copies = await gate.keep(self.session("x"), list(files), [str(self.workdir)], {})  # it keeps no broken one
        self.assertEqual([os.path.basename(p) for p in copies], ["a.json"] if large > 150 else ["a.json", "b.json"])
      self.assertEqual([p for p in os.listdir("/tmp") if p.startswith(f".part-test-{os.getpid()}")], [])

  async def test_a_file_under_another_name(self):
    session = self.session("Write out/pump-list.csv.")
    self.put("out/Pump_List.xlsx", workbook(""))
    for sources, text in ((None, "does not exist"), (proofread.Sources([]), f"does not exist; there is {self.workdir}/out/Pump_List.xlsx, so is its name right?")):
      found = await gate.check(session, ["out/pump-list.csv"], [str(self.workdir)], {}, sources)
      self.assertTrue(found[0].text.endswith(text), found[0].text)

  async def test_a_broken_file_is_reported_once(self):
    self.assertEqual(await self.findings("Write a.json, b.csv and c.docx.", {"a.json": "{", "b.csv": "", "c.docx": archive({"x": "y"})}),
                     [("damaged", "a.json"), ("empty", "b.csv"), ("damaged", "c.docx")])

  async def test_a_model_that_makes_programs_crash(self):
    data = ifc("IFCWALL('g',$,'w',$,$,$,#5,$,$)")
    for body, found in (("os.kill(os.getpid(), signal.SIGSEGV)", ["makes a program that opens building models crash"]), ("os.kill(os.getpid(), signal.SIGKILL)", []),  # no memory
                        ("sys.exit('no library')", []), ("time.sleep(30)", []), ("print(json.dumps(['has 1 fault']), sys.stdin.read().count('IFCWALL'))", []),
                        ("sys.stdin.read(); print(json.dumps(['has 1 fault']))", ["has 1 fault"])):
      with self.subTest(body):
        script(self.bin / "opens", f"import json, os, signal, sys, time\n{body}")
        with mock.patch.object(gate.sys, "executable", str(self.bin / "opens")), mock.patch.object(gate, "MODEL_SEC", 5 if found else 2):
          began = time.monotonic()
          self.assertEqual(await gate.model_faults(data), [("damaged", text) for text in found])
          self.assertLess(time.monotonic() - began, 15)

  async def test_models_in_a_package(self):
    asked = []

    async def faults(data):
      asked.append(data)
      return [("damaged", "has 1 fault")]

    data = ifc("IFCSITE('g',$,'w',$,$,$,#5,$,$)")
    with mock.patch.object(gate, "model_faults", faults):
      self.assertEqual(await self.findings("Write p.zip.", {"p.zip": archive({"in/a.ifc": data, "b.txt": "x"}), "work.ifc": data}), [("damaged", "p.zip")])
      self.assertEqual(asked, [data])
      self.assertEqual(await self.findings("Write p.ifc.", {"p.ifc": data}), [("damaged", "p.ifc")])
      self.assertEqual(await self.findings("Write q.ifc.", {"q.ifc": "nonsense"}), [("damaged", "q.ifc")])
    self.assertEqual(asked, [data] * 2)  # what is no model at all is not opened


if __name__ == "__main__":
  unittest.main()
