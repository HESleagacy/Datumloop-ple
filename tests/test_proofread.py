"""Blanks, names and files that do not open. The files are about a library that does not exist."""

import csv
import importlib.util
import io
import json
import unittest
import zipfile
from unittest import mock

from tests.support import archive
from tests.test_extract import docx, p, pdf, xlsx

import proofread

TASK = "Design the shelves. Bays are named as on the plan."
PLAN = "Bays B21, B22, B23, B31 and B32. Lamp L-07 hangs above door D101. See Table 4 and ASCE 7-22."


def table(*rows):
  out = io.StringIO()
  csv.writer(out).writerows(rows)
  return out.getvalue().encode()


def sheet(*rows):
  cell = '<c r="{}{}" t="inlineStr"><is><t>{}</t></is></c>'.format
  return xlsx({"A": "".join(f'<row r="{n}">{"".join(cell("ABCDEF"[i], n, v) for i, v in enumerate(row) if v)}</row>' for n, row in enumerate(rows, 1))})


class Proofread(unittest.TestCase):

  def setUp(self):
    self.sources = proofread.Sources([TASK, PLAN])

  def found(self, name, data):
    return proofread.inspect(name, data, self.sources)

  def kinds(self, name, data):
    return [kind for kind, _ in self.found(name, data)]


class Blanks(Proofread):

  def test_what_is_unfinished(self):
    for text in ("depth [_____] mm", "depth [ ] mm", "[insert name of the client]", "<your name>", "by {{ author }}", "load: TBD", "TODO check",
                 "Lorem ipsum dolor", "[to be confirmed]", "[Company Name]", "size ???", "[TBD]", "[XX]"):
      with self.subTest(text):
        self.assertEqual(self.kinds("a.md", text.encode()), ["unfinished"])
        self.assertEqual(self.kinds("a.docx", docx(p(text.replace("<", "&lt;").replace(">", "&gt;")))), ["unfinished"])

  def test_what_is_not(self):
    for text in ("Signature: ____________  Date: ________", "[x] yes [ ] no", "depth [mm], load [kN/m2]", "as shown in [1] and [12]", "todo el mundo",
                 "why? because!", "the tbd value", "a [note] here", "if a < b and c > d", "xxl", "[draft] is allowed, [draft] too"):
      with self.subTest(text):
        self.assertEqual(self.found("a.md", text.encode()), [])
    self.assertEqual(self.found("a.py", b"x = [ ]\n"), [])
    self.assertEqual(self.found("a.json", b'{"todo": "TODO"}'), [])

  def test_its_words(self):
    (kind, text), = self.found("a.md", b"a [____] b [____] c [ ]")
    self.assertTrue(text.startswith("has 3 place(s) that look unfinished, such as `[____]`, `[ ]`. Complete them."))

  def test_choices_of_a_template(self):
    template = "Shelves of [solid oak][or][solid pine], [as indicated], [40] cm deep [mm] [and] painted [pure white]."
    sources = proofread.Sources([TASK], [template])
    left = "Shelves of [solid oak][or][solid pine], [as indicated], 40 cm deep, painted [light grey], sizes in [mm]."
    (kind, text), = proofread.inspect("a.md", left.encode(), sources)
    self.assertEqual(kind, "unfinished")
    self.assertTrue(text.startswith("has 4 passages in brackets that stand in the same brackets in a file of the task, such as `[solid oak]`, `[or]`"), text)
    for other in ("[light grey]", "[mm]"):
      self.assertNotIn(other, text)
    # A few may stay on purpose, and brackets of its own are no matter here.
    self.assertEqual(proofread.inspect("a.md", b"Shelves of solid oak, [as indicated], 40 cm deep [and] painted [pure white].", sources), [])
    self.assertEqual(proofread.inspect("a.md", left.encode(), self.sources), [])

  def test_blanks_and_choices_in_one_file(self):
    sources = proofread.Sources([TASK], ["[solid oak][or][solid pine], [as indicated]"])
    (_, text), = proofread.inspect("a.md", b"[solid oak][or][solid pine], [as indicated], [____] cm deep", sources)
    self.assertIn("has 1 place(s) that look unfinished", text)
    self.assertIn(" It also has 4 passages in brackets", text)

  def test_marks_of_this_harness_are_no_choices(self):
    sources = proofread.Sources([TASK, "[sheet Loads, columns A to B]\n1: a\n\n[page 1]\n\n[page 2]\n\n[page 3]\n\n[page 4]\n[comment 1 by Kim] x"])
    self.assertEqual(sources.choices, set())
    self.assertEqual(proofread.inspect("a.xlsx", sheet(["bay", "x"], ["a", "b"]), sources), [])


class Names(Proofread):

  def test_numbers_without_their_letters(self):
    rows = [["bay_id", "load"], ["21", "5"], ["22", "7"], ["23", "9"], ["31", "9"], ["31", "9"]]
    (kind, text), = self.found("a.csv", table(*rows))
    self.assertEqual(kind, "names")
    self.assertIn("writes 21, 22, 23 in the column `bay_id`, where the task's files write B21, B22, B23.", text)
    records = json.dumps({"bays": [{"bay": int(row[0]), "load": 5.5} for row in rows[1:]]}).encode()
    for name, data in (("a.xlsx", sheet(["Loads of the bays"], [], *rows)), ("a.json", records), ("p.zip", archive({"x/a.csv": table(*rows)}))):
      self.assertEqual(self.kinds(name, data), ["names"])

  def test_a_few_that_nobody_knows(self):
    # New ones are possible, as long as nearly all the others are known.
    (_, text), = self.found("a.csv", table(["bay", "z"], *([n, ""] for n in ("21", "22", "23", "31", "99"))))
    self.assertIn("writes 21, 22, 23 in", text)

  def test_large_files_are_not_opened(self):
    # Except a PDF: in memory the others can take a hundred times their size.
    none, blank = proofread.Sources([]), b"load: [____] kN" + b" and more" * 9
    with mock.patch.object(proofread, "MAX_OPEN", 50):
      self.assertEqual(proofread.inspect("a.md", blank, none), [])
      self.assertEqual(proofread.inspect("p.zip", archive({"a.md": blank.decode(), "b.md": "load: [____]"}), none), [("unfinished", mock.ANY)])
      if importlib.util.find_spec("pypdfium2"):
        self.assertEqual(proofread.inspect("a.pdf", b"%PDF-1.7\n" + b"rubbish " * 20 + b"\n%%EOF", none)[0][0], "damaged")
    self.assertEqual(proofread.inspect("a.md", blank, none)[0][0], "unfinished")

  def test_a_table_that_is_none(self):
    none = proofread.Sources([])
    for data, words in (
        ('shelf,load\nA,1\nB,"2\nC,3\n', "a quote that is not closed"), ('shelf,load\n"A"1,2\n', "not where its cell ends"),
        ("<!DOCTYPE html><html>no shelves</html>", "a web page"), ("<html>\n</html>", "a web page"), ('[{"shelf": "A"}]', "JSON"), ('{"A": [1, 2]}\n', "JSON")):
      ((kind, text),) = proofread.inspect("a.csv", data.encode(), none)
      self.assertEqual((kind, words in text), ("unreadable", True), text)
    for data in ('shelf,size\nA,12" deep\n', '"the ""tall"" one",2\nA,1\n', "[m],[kg]\n1,2\n", "{A},{B}\n1,2\n", 'a;b\n"1;5";2\n', "<5,>9\n1,2\n", ""):
      self.assertEqual(proofread.inspect("a.csv", data.encode(), none), [], data)
    self.assertEqual(proofread.inspect("a.tsv", b'shelf\tload\nA, "tall"\t1\n', none), [])

  def test_numbers_with_a_zero_in_front(self):
    sources = proofread.Sources([TASK, "Halls H01, H02, H03, H04, H05 and H06."])
    for values in (("1", "2", "3", "4", "5", "6"), ("01", "02", "03", "04", "05")):
      self.assertIn(f"writes {', '.join(values[:3])} in the column `hall`, where the task's files write H01, H02, H03.", proofread.misnamed("hall", list(values), sources))
    self.assertEqual(proofread.misnamed("bay", ["1", "2", "3", "4", "5", "6"], sources), "")  # only numbered
    few = proofread.Sources([TASK, "Lamps KD-02, KD-03, KD-05 and KD-12."])
    for header, found in (("shelves", False), ("shelf no.", True), ("KD", True), ("place id", True), ("kitchen door", True)):
      self.assertEqual(bool(proofread.misnamed(header, ["2", "3", "5", "12"], few)), found, header)
    many = proofread.Sources([TASK, "Rooms R101, R102, R103 and R104."])  # not by chance
    self.assertIn("R101", proofread.misnamed("place", ["101", "102", "103", "104"], many))

  def test_names_in_a_row_of_names(self):
    sources = proofread.Sources([TASK, "Bays B21/B22/B23 and B31/B32."])
    self.assertIn("B21, B22, B23.", proofread.misnamed("bay", ["21", "22", "23", "31"], sources))

  def test_the_right_names_and_other_numbers(self):
    ids = ("B21", "B22", "B23", "B31", "B32")
    for header, values in (("bay", ids), ("bay", ids[:4] + ("B99",)), ("load", ("5", "60", "700", "8000")), ("quantity", ("21", "22", "23", "31")),
                           ("bay", ("21", "22", "23")), ("x", ("21", "22", "23", "31", "44", "45", "46")), ("x", ("21", "22", "23", "98", "99")),
                           ("name", ("oak", "pine", "ash", "elm")), ("No. of lamps (total)", ("21", "22", "23", "31")), ("item", ("21", "22", "23", "31"))):
      with self.subTest(header, values=values):
        self.assertEqual(self.found("a.csv", table([header, "z"], *([v, "a"] for v in values))), [])

  def test_a_running_number_is_a_name_only_under_its_own_heading(self):
    sources = proofread.Sources([TASK, "Kitchen doors KD-1, KD-2, KD-3 and KD-4."])
    for header, kinds in (("segment", []), ("segment no.", []), ("kitchen door", ["names"]), ("KD no.", ["names"]), ("item", [])):
      with self.subTest(header):
        found = proofread.inspect("a.csv", table([header, "z"], *([str(n), "a"] for n in range(1, 5))), sources)
        self.assertEqual([k for k, _ in found], kinds)

  def test_another_spelling(self):
    (_, text), = self.found("a.csv", table(["bay", "z"], ["b-21", ""], ["b-22", ""], ["b-23", ""], ["b-31", ""]))
    self.assertIn("writes 4 name(s) in the column `bay` otherwise than the task's files: b-21 for B21, b-22 for B22", text)
    # One slip among many right names
    (_, text), = self.found("a.csv", table(["bay", "z"], *([n, ""] for n in ("B21", "B22", "B-23", "B31", "B32"))))
    self.assertIn("writes 1 name(s) in the column `bay` otherwise than the task's files: B-23 for B23", text)
    (_, text), = self.found("a.csv", table(["mark", "z"], *([n, ""] for n in ("L-7", "D101", "B21", "B22"))))
    self.assertIn("L-7 for L-07", text)

  def test_names_that_are_only_alike(self):
    for values in (("b21", "oak"), ("ASCE 7-22", "B21", "B22", "B23"), ("Table 4", "B21", "B22", "B23"), ("KD-01", "KD-02", "KD-03", "KD-04")):
      with self.subTest(values):
        self.assertEqual(self.found("a.csv", table(["source", "z"], *([v, ""] for v in values))), [])
    self.assertEqual(self.found("a.csv", table(["source", "z"], *([v, ""] for v in ("TABLE 4", "B21", "B22", "B23")))), [])  # capitals alone
    both = proofread.Sources([TASK, PLAN, "Later drawings say B-21, B-22, B-23."])  # each way is written in some file
    self.assertEqual(proofread.misnamed("bay", ["B21", "B22", "B-23", "B31", "B32"], both), "")
    both = proofread.Sources([TASK, "Bays B-21, B-22 and B-23. The B21-lamp, the B22-lamp and the B23-lamp are new."])
    self.assertEqual(proofread.misnamed("bay", ["B21", "B22", "B23"], both), "")
    self.assertEqual(self.found("a.csv", table(["finding", "z"], *([v, ""] for v in ("B-21", "B-22", "B-23", "B-31")))), [])

  def test_names_in_long_books_are_those_of_others(self):
    sources = proofread.Sources([TASK], [PLAN])
    self.assertEqual(proofread.inspect("a.csv", table(["bay", "z"], ["b-21", ""], ["b-22", ""], ["b-23", ""]), sources), [])

  def test_the_same_name(self):
    self.assertEqual({proofread.plain(n) for n in ("B-021", "b21", "B 21", "B_21", "B.21")}, {"B21"})
    self.assertEqual({proofread.plain(n) for n in ("KDU-1-03", "kdu 1.3", "KDU1-3")}, {"KDU1-3"})
    different = ("KDU-1-3", "KDU-13", "KDU-10-3", "KDU-1-30", "B-201", "B-21", "B-0", "1.05D", "1.5D")
    self.assertEqual(len({proofread.plain(n) for n in different}), len(different))


def missing(*libraries):
  """Whether one of these libraries is not installed on this machine."""
  return any(importlib.util.find_spec(name) is None for name in libraries)


class Layout(unittest.TestCase):
  """What a new version of a file has lost of the old one."""

  def test_headings_of_a_table(self):
    old = b"Pumps of hall 3\ntag,flow_l_s,dn\nP1,2.5,50\nP2,3.1,65\n"
    self.assertEqual(proofread.relaid("a.csv", old.replace(b"2.5", b"2.9"), old), "")
    self.assertEqual(proofread.relaid("a.csv", b"tag,flow_l_s,dn,note\nP1,2,50,new\n", old), "")  # more is no loss
    text = proofread.relaid("a.csv", b"tag,Flow L/s,DN\nP1,2.5,50\n", old)
    self.assertIn("2 of 3 column heading(s): `flow_l_s`, `dn`", text)
    other = b"room,area_m2\n101,20\n"
    self.assertTrue(proofread.relaid("a.csv", other, old))
    self.assertEqual(proofread.relaid("a.csv", other, old, alike=True), "")  # another subject
    self.assertEqual(proofread.relaid("a.csv", b"1,2\n", b"1,2\n3,4\n"), "")  # no heading at all

  def test_sheets_of_a_workbook(self):
    def book(**sheets):
      return xlsx({name: "".join("<row>" + "".join(f'<c t="inlineStr"><is><t>{c}</t></is></c>' for c in row) + "</row>" for row in rows) for name, rows in sheets.items()})
    old = book(Loads=[["tag", "load_kw"], ["P1", "5"]], Totals=[["item", "value"]])
    self.assertEqual(proofread.relaid("a.xlsx", book(Loads=[["tag", "load_kw"], ["P9", "7"]], Totals=[["item", "value"]], More=[["x", "y"]]), old), "")
    text = proofread.relaid("a.xlsx", book(Loads=[["Tag", "Load kW"]]), old)
    self.assertIn("lacks the sheet(s) `Totals`", text)
    self.assertIn("2 of 2 column heading(s) of the sheet `Loads`: `tag`, `load_kw`", text)
    self.assertEqual(proofread.relaid("a.xlsx", book(Other=[["a", "b"]]), old, alike=True), "")

  def test_keys_of_data(self):
    old = b'{"issue": "P1", "zones": [{"id": "Z1", "flow": {"value": 2}}]}'
    self.assertEqual(proofread.relaid("a.json", b'{"issue": "P2", "zones": [{"id": "Z1", "flow": {"value": 3}, "x": 1}]}', old), "")
    self.assertIn("1 key(s) that it has there: `zones[].flow`", proofread.relaid("a.json", b'{"issue": "P2", "zones": [{"id": "Z1"}]}', old))
    self.assertEqual(proofread.relaid("a.json", b'{"other": 1}', old, alike=True), "")


class Files(Proofread):

  def test_programs_that_do_not_start(self):
    for data in (b"def f(:\n  pass", b"x = 'open", b"x = 1\x00"):
      (kind, text), = self.found("a.py", data)
      self.assertEqual(kind, "damaged")
      self.assertTrue(text.startswith("cannot be opened as PY: "), text)
    self.assertIn("in line 2", self.found("a.py", b"x = 1\ny = (\n")[0][1])
    self.assertEqual(self.found("a.py", b"print(f'{1}')\n"), [])

  @unittest.skipIf(missing("PIL", "pypdfium2", "openpyxl", "docx", "ezdxf"), "needs requirements.txt")
  def test_files_that_do_not_open(self):
    good = {"a.docx": docx(p("Shelves of oak.")), "a.xlsx": sheet(["bay", "load"], ["B21", "5"])}
    self.assertEqual([self.found(name, data) for name, data in good.items()], [[], []])
    for name, data, word in (("a.png", b"\x89PNG broken", "cannot identify"), ("a.pdf", b"%PDF-1.4\n%%EOF", "PDF: "), ("a.dxf", b"0\nSECTION\n2\nENTITIES\nLINE\n0\n0\nEOF\n", "DXF: "),
                             ("a.docx", archive({"[Content_Types].xml": "<Types/>", "word/document.xml": "<w/>"}), "DOCX: "), ("a.xlsx", archive({"x": "y"}), "XLSX: ")):
      with self.subTest(name):
        (kind, text), = self.found(name, data)
        self.assertEqual(kind, "damaged")
        self.assertIn("cannot be opened as ", text)
        self.assertIn(word, text)

  @unittest.skipIf(missing("ezdxf"), "needs ezdxf")
  def test_drawings_that_do(self):
    import ezdxf
    for version in ("R12", "R2010", "R2018"):
      drawing, out = ezdxf.new(version), io.StringIO()
      drawing.modelspace().add_line((0, 0), (1, 1), dxfattribs={"layer": "B21"})
      drawing.write(out)
      self.assertEqual(self.found("a.dxf", out.getvalue().encode()), [])
    self.assertEqual(self.found("a.dxf", b"0\nSECTION\n2\nENTITIES\n0\nLINE\n8\n0\n10\n0\n20\n0\n11\n1\n21\n1\n0\nENDSEC\n0\nEOF\n"), [])

  def test_files_that_do(self):
    self.assertEqual(self.found("a.pdf", pdf("Shelves of oak, all of them 40 cm deep")), [])
    self.assertEqual(self.found("a.bin", b"\x00\x01"), [])

  def test_a_library_that_is_not_there(self):
    with mock.patch.object(proofread, "_open", side_effect=ImportError):
      self.assertEqual(proofread.closed("dxf", b"x"), "")

  def test_a_document_without_a_word(self):
    self.assertEqual(self.kinds("a.docx", docx("<w:p/>")), ["empty"])

  def test_a_table_from_another_program(self):
    data = b"\xef\xbb\xbfbay;load\r\n21;5,5\r\n22;6\r\n23;7\r\n31;8\r\n"
    self.assertIn("in the column `bay`", self.found("a.csv", data)[0][1])
    self.assertIn("in the column `bay`", self.found("a.csv", table(["bay"], ["21.0"], ["22.0"], ["23.0"], ["31.0"]))[0][1])

  def test_a_comma_that_moves_the_rest_of_a_row(self):
    (kind, text), = self.found("a.csv", b"bay,wood,load\nB21,oak,5\nB22,oak, dark,7\nB23,pine,6\n")
    self.assertEqual(kind, "unreadable")
    self.assertIn("has 1 row(s) with more cells than its heading, the first is row 3", text)
    for data in (b"a,b\n1,2\n3\n", b"Loads\na,b\n1,2\n", b"a;b\n1,5;2\n2,5;3\n", b"a,b\n1,\"2,3\"\n4,5\n"):
      self.assertEqual(self.found("a.csv", data), [])

  def test_what_another_check_reports(self):
    for name, data in (("a.zip", b"no archive"), ("a.csv", b""), ("a.json", b"{"), ("a.csv", bytes(range(256)))):
      self.assertEqual(self.found(name, data), [])

  def test_a_damaged_package(self):
    # Two files, each of which is hard to compress, so that a changed byte does harm.
    text = " ".join(str(n * n * 7919 % 100_003) for n in range(3000))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
      z.writestr("a.csv", text)
      z.writestr("b.md", text)
    for at in range(60, len(out.getvalue()), 97):
      broken = bytearray(out.getvalue())
      broken[at] ^= 0xFF
      self.found("a.zip", bytes(broken))  # raises nothing
      self.found("a.docx", bytes(broken))

  def test_a_package_names_the_file(self):
    found = self.found("p.zip", archive({"in/a.md": "[____]", "in/b.py": "(", "c.md": "fine", "deep.zip": archive({"d.md": "[____]"})}))
    self.assertEqual([(k, t.split(", which ")[0]) for k, t in found], [("unfinished", "holds in/a.md"), ("damaged", "holds in/b.py")])


if __name__ == "__main__":
  unittest.main()
