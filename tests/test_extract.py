"""Taking the text out of documents. All of them are made here, by hand."""

import email.message
import io
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

from tests.support import ROOT, archive

import extract

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
M = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'


def p(text, *settings):
  return f"<w:p><w:pPr>{''.join(settings)}</w:pPr><w:r><w:t>{text}</w:t></w:r></w:p>"


def level(depth, form, text, more=""):
  return f'<w:lvl w:ilvl="{depth}"><w:start w:val="1"/><w:numFmt w:val="{form}"/>{more}<w:lvlText w:val="{text}"/></w:lvl>'


PACKAGE, OFFICE = "http://schemas.openxmlformats.org/package/2006", "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def package(main, kind, others=()):
  """The parts of an Office document that say where its other parts are."""
  start = f'<Types xmlns="{PACKAGE}/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'
  parts = "".join(f'<Override PartName="/{name}" ContentType="application/vnd.openxmlformats-officedocument.{what}+xml"/>' for name, what in [(main, kind), *others])
  return {"[Content_Types].xml": f"{start}{parts}</Types>",
          "_rels/.rels": f'<Relationships xmlns="{PACKAGE}/relationships"><Relationship Id="r1" Type="{OFFICE}/officeDocument" Target="{main}"/></Relationships>'}


def docx(body, **parts):
  files = {**package("word/document.xml", "wordprocessingml.document.main"), "word/document.xml": f"<w:document {W}><w:body>{body}</w:body></w:document>"}
  for name, content in parts.items():
    files[f"word/{name}.xml"] = f"<w:{name.rstrip('0123456789')} {W}>{content}</w:{name.rstrip('0123456789')}>"
  return archive(files)


def xlsx(sheets, styles="", **parts):
  """Makes a workbook. `sheets` has the rows as XML, by name; one that starts with "-" is hidden."""
  names = list(sheets)
  book = "".join(f'<sheet name="{n.lstrip("-")}" sheetId="{i + 1}" {"state=" + chr(34) + "hidden" + chr(34) if n[0] == "-" else ""} r:id="r{i}"/>' for i, n in enumerate(names))
  files = {
      **package("xl/workbook.xml", "spreadsheetml.sheet.main", [(f"xl/worksheets/s{i}.xml", "spreadsheetml.worksheet") for i in range(len(names))]),
      "xl/workbook.xml": f"<workbook {M}><sheets>{book}</sheets></workbook>",
      "xl/_rels/workbook.xml.rels": f'<Relationships xmlns="{PACKAGE}/relationships">' + "".join(f'<Relationship Id="r{i}" Type="{OFFICE}/worksheet" Target="worksheets/s{i}.xml"/>' for i in range(len(names))) + "</Relationships>",
      "xl/styles.xml": f"<styleSheet {M}>{styles}</styleSheet>",
      **{f"xl/worksheets/s{i}.xml": f"<worksheet {M}><sheetData>{sheets[n]}</sheetData></worksheet>" for i, n in enumerate(names)},
      **{f"xl/{name}.xml": content for name, content in parts.items()}}
  return archive(files)


def pdf(*pages):
  """Makes a PDF with one line of text on each page, or none."""
  kids = " ".join(f"{3 + 2 * n} 0 R" for n in range(len(pages)))
  things = ["<< /Type /Catalog /Pages 2 0 R >>", f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>"]
  font = "/Resources << /Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >> >>"
  for n, text in enumerate(pages):
    stream = f"BT /F1 12 Tf 50 700 Td ({text}) Tj ET" if text else ""
    things.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] {font} /Contents {4 + 2 * n} 0 R >>")
    things.append(f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream")
  out, places = "%PDF-1.4\n", []
  for n, thing in enumerate(things, 1):
    places.append(len(out))
    out += f"{n} 0 obj\n{thing}\nendobj\n"
  table = "".join(f"{place:010} 00000 n \n" for place in places)
  out += f"xref\n0 {len(things) + 1}\n0000000000 65535 f \n{table}trailer\n<< /Size {len(things) + 1} /Root 1 0 R >>\nstartxref\n{len(out)}\n%%EOF\n"
  return out.encode()


def drawing(*entities, unit=4):
  pairs = [(0, "SECTION"), (2, "HEADER"), (9, "$INSUNITS"), (70, unit), (0, "ENDSEC"), (0, "SECTION"), (2, "ENTITIES")]
  for kind, *more in entities:
    pairs += [(0, kind), *more]
  return "".join(f"{code}\n{value}\n" for code, value in [*pairs, (0, "ENDSEC"), (0, "EOF")]).encode()


def has_pdf_reader():
  try:
    extract.pdf(pdf("Hello"))
    return True
  except extract.Unreadable:
    return False


class Word(unittest.TestCase):

  def test_clauses_get_the_numbers_that_word_shows(self):
    # They are not in the text of the file, but "see clause 2.1" refers to them.
    head = '<w:pStyle w:val="Heading1"/>'
    under = '<w:numPr><w:ilvl w:val="1"/><w:numId w:val="7"/></w:numPr>'
    letter = '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="8"/></w:numPr>'
    numbering = (f'<w:abstractNum w:abstractNumId="1">{level(0, "decimal", "%1.")}{level(1, "decimal", "%1.%2")}</w:abstractNum>'
                 f'<w:abstractNum w:abstractNumId="2">{level(0, "lowerLetter", "(%1)")}</w:abstractNum>'
                 '<w:num w:numId="7"><w:abstractNumId w:val="1"/></w:num><w:num w:numId="8"><w:abstractNumId w:val="2"/></w:num>')
    styles = '<w:style w:styleId="Heading1"><w:pPr><w:numPr><w:numId w:val="7"/></w:numPr></w:pPr></w:style>'
    body = p("Scope", head) + p("Shelves", under) + p("Lamps", under) + p("Loads", head) + p("Books", under) + p("wood", letter) + p("steel", letter)
    self.assertEqual(extract.docx(docx(body, numbering=numbering, styles=styles)).splitlines(),
                     ["1. Scope", "1.1 Shelves", "1.2 Lamps", "2. Loads", "2.1 Books", "(a) wood", "(b) steel"])

  def test_tables_notes_comments_and_edges(self):
    cell = "<w:tc>{}</w:tc>".format
    row = "<w:tr>{}</w:tr>".format
    body = (p("See") + "<w:p><w:r><w:t>Depth 40 cm</w:t><w:footnoteReference w:id='2'/></w:r><w:del><w:r><w:delText>30 cm</w:delText></w:r></w:del></w:p>"
            + "<w:tbl>" + row(cell(p("room")) + cell(p("lux"))) + row(cell(p("A")) + cell(p("500") + p("at the desk"))) + "</w:tbl>")
    text = extract.docx(docx(body, footnotes=f"<w:footnote w:id='2'>{p('clear depth')}</w:footnote>",
                             comments=f"<w:comment w:id='0' w:author='Kim' w:date='2026-02-03T10:00:00Z'>{p('is this right?')}</w:comment>",
                             header1=p("Spec 7, rev C"), footer1=p("Spec 7, rev C"))).splitlines()
    self.assertEqual(text, ["[header and footer] Spec 7, rev C", "See", "Depth 40 cm[note 2][deleted: 30 cm]", "room | lux", "A | 500 / at the desk",
                            "[note 2] clear depth", "[comment 0 by Kim, 2026-02-03] is this right?"])

  def test_not_a_document(self):
    for data in (b"PK\x03\x04 cut off", archive({"a.txt": "x"})):
      with self.assertRaises(extract.Unreadable):
        extract.text_of("a.docx", data)


class Excel(unittest.TestCase):

  def test_cells(self):
    styles = '<numFmts count="1"><numFmt numFmtId="170" formatCode="dd\\-mmm"/></numFmts><cellXfs><xf numFmtId="0"/><xf numFmtId="14"/><xf numFmtId="170"/></cellXfs>'
    rows = ('<row r="2"><c r="A2" t="s"><v>0</v></c><c r="C2" t="inlineStr"><is><t>in </t><t>place</t></is></c></row>'
            '<row r="5"><c r="A5"><v>0.30000000000000004</v></c><c r="B5" s="1"><v>46000</v></c><c r="C5" s="2"><v>46000.5</v></c>'
            '<c r="D5" t="b"><v>1</v></c><c r="E5"><f>A5*2</f></c><c r="F5"><f>A5*3</f><v>0.9</v></c><c r="AB5" t="str"><v>far</v></c></row>')
    shared = f'<sst {M}><si><r><t>two </t></r><r><t>runs</t></r><rPh><t>no</t></rPh></si></sst>'
    text = extract.xlsx(xlsx({"Loads": rows, "-Old": '<row r="1"><c r="A1"><v>7</v></c></row>'}, styles, sharedStrings=shared,
                             comments1=f'<comments {M}><commentList><comment ref="A5"><text><r><t>check</t></r></text></comment></commentList></comments>'))
    self.assertEqual(text.splitlines(), [
        "[sheet Loads, columns A to AB]", "2: two runs |  | in place",
        "5: 0.3 | 2025-12-09 | 2025-12-09 12:00 | TRUE | =A5*2 | 0.9" + " | " * 22 + "far",
        "", "[sheet Old, hidden, columns A to A]", "1: 7", "", "[comment in cell A5] check"])

  def test_long_tables_are_shortened_for_the_reader_only(self):
    numbers = "".join(f'<row r="{n}"><c r="A{n}"><v>{n}</v></c></row>' for n in range(1, 1001))
    words = "".join(f'<row r="{n}"><c r="A{n}" t="inlineStr"><is><t>rule {n} of the many rules here</t></is></c></row>' for n in range(1, 1001))
    text = extract.xlsx(xlsx({"Data": numbers, "Rules": words}))
    short = extract.digest("a.xlsx", text)
    self.assertEqual(len(text.splitlines()), 2003)
    self.assertIn("... 801 more rows ...", short)  # its heading is a line too
    self.assertIn("\n1000: 1000\n", short)
    self.assertIn("rule 777 of", short)  # sentences are read in full
    self.assertEqual(extract.digest("a.pdf", text), text)


class Others(unittest.TestCase):

  def test_drawing(self):
    text = extract.text_of("a.dxf", drawing(
        ("LINE", (8, "WALL")), ("LINE", (8, "WALL")), ("TEXT", (8, "NOTES"), (10, "5.0"), (20, "2.5"), (1, "%%c12 at 3%%d")),
        ("MTEXT", (8, "NOTES"), (10, 1), (20, 9), (3, "{\\fArial|b0;First "), (1, "half\\Psecond}")),
        ("ATTRIB", (8, "TAGS"), (1, "KD-101"), (2, "TAG")), ("DIMENSION", (8, "DIM"), (1, "<>"), (42, "1200.0"))))[0]
    self.assertEqual(text.splitlines(), [
        "[drawing, units: mm]", "[layer DIM] 1 DIMENSION", "[layer NOTES] 1 TEXT, 1 MTEXT", "[layer TAGS] 1 ATTRIB", "[layer WALL] 2 LINE",
        "DIM | DIMENSION at 0, 0 | 1200", "NOTES | MTEXT at 1, 9 | First half second", "NOTES | TEXT at 5, 2.5 | Ø12 at 3°", "TAGS | ATTRIB of TAG at 0, 0 | KD-101"])

  def test_mail_with_attachments(self):
    message = email.message.EmailMessage()
    message["From"], message["Subject"], message["Date"] = "a@example.com", "Shelf depth", "Tue, 03 Feb 2026 10:00:00 +0000"
    message.set_content("The depth is now 45 cm.")
    message.add_attachment(b"room,lux\nA,500\n", maintype="text", subtype="csv", filename="lux.csv")
    message.add_attachment(b"\x00\x01\x02" * 50, maintype="image", subtype="png", filename="photo.png")
    text = extract.text_of("a.eml", message.as_bytes())[0]
    for part in ("From: a@example.com", "Subject: Shelf depth", "The depth is now 45 cm.", "[attached: lux.csv]", "2: A,500", "[is a picture]"):
      self.assertIn(part, text)

  def test_plain_formats(self):
    of = lambda name, data: extract.text_of(name, data)[0]
    self.assertEqual(of("a.html", b"<style>x{}</style><h1>Rules</h1><p>1 &lt; 2<br>next</p><table><tr><td>a</td><td>b</td></tr></table>"), "Rules\n1 < 2\nnext\na | b |")
    self.assertEqual(of("a.txt", "Größe\r\n\r\n\r\n\r\nx".encode("cp1252")), "Größe\n\nx")
    self.assertEqual(of("a.txt", "Größe".encode("utf-16")), "Größe")
    self.assertEqual(of("README", b"\xef\xbb\xbfhello"), "hello")
    self.assertEqual(of("a.csv", b"a,b\n\n1,2\n"), "1: a,b\n3: 1,2")
    self.assertIn("2 IFCWALL", of("a.ifc", b"FILE_SCHEMA(('IFC4'));\n#1=IFCWALL('a');\n#2=IFCWALL('b');"))
    slide = '<p:sld xmlns:p="p" xmlns:a="a"><a:p><a:r><a:t>Loads</a:t></a:r></a:p></p:sld>'
    self.assertEqual(of("a.pptx", archive({"ppt/slides/slide10.xml": slide.replace("Loads", "Ten"), "ppt/slides/slide2.xml": slide, "ppt/notesSlides/notesSlide2.xml": slide.replace("Loads", "say it")})),
                     "[slide 2]\nLoads\n[notes of slide 2]\nsay it\n[slide 10]\nTen")
    for name, data in (("a.bin", bytes(range(256)) * 9), ("a.png", b"x"), ("a.dxf", b"AutoCAD Binary DXF")):
      with self.assertRaises(extract.Unreadable):
        extract.text_of(name, data)

  def test_an_old_format_needs_a_program(self):
    if shutil.which("soffice") or shutil.which("libreoffice"):
      self.skipTest("LibreOffice is here")
    with self.assertRaisesRegex(extract.Unreadable, "old format"):
      extract.text_of("a.xls", b"x")

  def test_spans(self):
    self.assertEqual(extract.spans([1, 2, 3, 7, 9, 10]), "1-3, 7, 9-10")


@unittest.skipUnless(has_pdf_reader(), "nothing here can read a PDF")
class Pdf(unittest.TestCase):

  def test_pages(self):
    text, pages, note = extract.pdf(pdf("The first page says this and more of it", "", "The third page says that and more of it"))
    self.assertEqual(pages, 3)
    self.assertRegex(text, r"^\[page 1\]\nThe first page.*\n\n\[page 3\]\nThe third page")
    self.assertEqual(note, "no text on page 2 of 3: a scan or a drawing")

  def test_a_slow_reader_is_stopped(self):
    self.addCleanup(setattr, extract, "PDF_SECONDS", extract.PDF_SECONDS)
    self.addCleanup(setattr, extract.shutil, "which", shutil.which)
    extract.PDF_SECONDS, extract.shutil.which = -1, lambda name: None
    text, pages, note = extract.pdf(pdf("The first page says this and more of it", "The second page says that and more"))
    self.assertEqual((pages, "second" in text), (2, False))
    self.assertIn("only the first 1 of 2 pages were read", note)


class Program(unittest.TestCase):
  """The way harness.py runs it."""

  def run_it(self, files, seconds="60"):
    folder = pathlib.Path(tempfile.mkdtemp())
    self.addCleanup(shutil.rmtree, folder)
    for name, data in files.items():
      (folder / "in" / name).parent.mkdir(parents=True, exist_ok=True)
      (folder / "in" / name).write_bytes(data)
    (folder / "paths.json").write_text(json.dumps({str(folder / "in" / name): name for name in files}))
    subprocess.run([sys.executable, "-I", str(ROOT / "parts/extract.py"), "paths.json", "out.json", "texts", seconds], cwd=folder, check=True)
    records = json.loads((folder / "out.json").read_text())
    return folder, {r["path"].split("/in/", 1)[1]: r for r in records}

  def test_whatever_is_wrong_with_a_file(self):
    bundle = archive({"in/side.txt": "inside", "../../escape.txt": "outside", "deep.zip": archive({"x.txt": "x"})})
    folder, got = self.run_it({"a b/ok.txt": b"fine", "bad.docx": b"PK nothing", "bad.xlsx": archive({"xl/workbook.xml": "<x"}), "bad.pdf": b"%PDF-1.4 nothing",
                               "empty.txt": b"", "pic.png": b"x", "all.zip": bundle, "odd.dxf": b"0\n"})
    self.assertEqual({n for n, r in got.items() if r["text"]}, {"a b/ok.txt", "all.zip/in/side.txt", "all.zip/escape.txt", "all.zip/deep.zip"})
    self.assertTrue(all(r["note"] for r in got.values() if not r["text"]))
    self.assertEqual((folder / "texts/a b/ok.txt.txt").read_text(), "fine")
    written = {str(f.relative_to(folder)) for f in folder.rglob("*.txt")} - {"in/a b/ok.txt", "in/empty.txt"}
    self.assertEqual(written, {"texts/a b/ok.txt.txt", "texts/all.zip/in/side.txt.txt", "texts/all.zip/escape.txt.txt", "texts/all.zip/deep.zip.txt"})

  def test_one_damaged_file_in_an_archive(self):
    text, out = " ".join(str(n * n * 7919 % 100_003) for n in range(3000)), io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
      for name in ("a.txt", "b.txt", "c.txt"):
        z.writestr(name, text)
      middle = z.getinfo("b.txt").header_offset + 2000
    broken = bytearray(out.getvalue())
    broken[middle : middle + 40] = bytes(40)
    _, got = self.run_it({"all.zip": bytes(broken)})
    self.assertEqual({n: (r["text"] == text, r["note"]) for n, r in got.items()},
                     {"all.zip/a.txt": (True, ""), "all.zip/b.txt": (False, "is damaged in the archive"), "all.zip/c.txt": (True, "")})

  def test_no_time_left(self):
    _, got = self.run_it({"a.txt": b"fine"}, seconds="-1")
    self.assertEqual(got["a.txt"]["note"], "no time to open it")

  def test_all_together_fit_into_one_answer(self):
    records = [{"text": "short", "note": ""}, {"text": "é" * 5000, "note": ""}, {"text": "b" * 9000, "note": "x"}]
    extract.fit(records, 9000)
    self.assertLessEqual(sum(len(r["text"].encode()) for r in records), 9000)
    self.assertEqual(records[0], {"text": "short", "note": ""})
    self.assertEqual(records[2]["note"], "x; only a part of it was read")
    self.assertIn("characters are left out here", records[1]["text"])


if __name__ == "__main__":
  unittest.main()
