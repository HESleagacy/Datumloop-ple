# Copyright 2026 The Harness-PLE authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Takes the text out of documents, with marks for pages, sheets and rows.

    python3 -I extract.py PATHS.json RESULT.json FOLDER SECONDS

harness.py runs this in the task container, on the files that a task comes with.
PATHS.json maps each path to the name of its text below FOLDER, which gets the whole
text, for whoever wants to search it. RESULT.json gets one record for each file: its
text with long tables shortened, how many pages it has, and what could not be read.
After SECONDS it opens no further file.
A PDF needs a program or library that the container may have. All else is done with
Python's own library, so that the result does not depend on the container. The gate
reads delivered files with the same functions.
"""

from __future__ import annotations

import collections
import datetime
import email
import email.policy
import html
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
import zlib
from typing import Any, Iterator
from xml.etree import ElementTree

MAX_TEXT = 1_500_000  # characters of one document in a record
MAX_ALL = 7_000_000  # bytes of all records; one read of the harness returns 10 MB
MAX_TABLE = 60_000  # characters of one table in a record, if it holds sentences
MAX_DATA = 20_000  # characters of a table of numbers, of a log or of a program
MAX_ROWS = 200  # rows of a table of numbers
MAX_PART = 60_000_000  # bytes unpacked from one part of an archive
MAX_FILE = 200_000_000  # bytes; a larger file is not opened
MAX_MEMBERS = 100  # files read from one ZIP archive
FEW = 30  # a page with fewer characters is a scan or a drawing
PDF_SECONDS = 90  # for one file

PICTURES = "png jpg jpeg gif tif tiff bmp webp svg".split()
PROSE = "pdf docx docm doc rtf odt pptx txt md rst tex html htm sec eml".split()
# Records of a drawing that hold others and are nothing themselves
FRAME = "SECTION ENDSEC EOF BLOCK ENDBLK SEQEND".split()
CONVERT = {"doc": "docx", "rtf": "docx", "odt": "docx", "xls": "xlsx", "ods": "xlsx"}
EPOCH = datetime.datetime(1899, 12, 30)
NO_READER = "no program here can read it"  # harness.py then tries it with its own
# What Python raises for a damaged ZIP archive, such as an Office document
BROKEN = (
    zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError, EOFError,
    OSError, ValueError,
)

# What this module writes between the words of a document
MARK = re.compile(
    r"\[(?:page|sheet|slide|notes of slide|layer|drawing|header and footer|note|comment"
    r"|remark|deleted|attached|archive|building model|\.\.\.)(?=[ \],:])[^\]\n]*\]"
)

Sheet = tuple[str, bool, "dict[int, dict[int, str]]"]  # name, hidden, {row: {column}}


class Unreadable(Exception):
  """Why a file gives no text."""


def tidy(text: str) -> str:
  """Removes the empty space that a page layout leaves in a text."""
  text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
  text = re.sub(r"[ \t\xa0]{3,}", "   ", text)
  text = re.sub(r"[ \t]+\n", "\n", text)
  return re.sub(r"\n{3,}", "\n\n", text).strip()


def shorten(text: str, limit: int) -> str:
  """Keeps the beginning and the end of a text that is too long."""
  if len(text) <= limit:
    return text
  head, tail = limit * 9 // 10, limit // 10
  return (
      f"{text[:head]}\n[... {len(text) - limit:,} characters are left out here ...]\n"
      f"{text[-tail:]}"
  )


def decode(data: bytes) -> str:
  """Returns the bytes as text, or raises Unreadable if they are none."""
  if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
    return data.decode("utf-16", "replace")
  sample = data[:20000]
  if sum(b < 32 and b not in (9, 10, 12, 13, 27) for b in sample) > len(sample) / 100:
    raise Unreadable("is not a text")
  try:
    return data.decode("utf-8-sig")
  except UnicodeDecodeError:
    return data.decode("cp1252", "replace")


def _name(element: Any) -> str:
  """Returns an XML element's name without its namespace."""
  return element.tag.rpartition("}")[2] if isinstance(element.tag, str) else ""


def _get(element: Any, name: str) -> str | None:
  """Returns an XML attribute, whatever its namespace."""
  for key, value in element.attrib.items():
    if key.rpartition("}")[2] == name:
      return value
  return None


def _child(element: Any, *names: str) -> Any:
  """Follows a path of element names, or returns None."""
  for name in names:
    if element is None:
      return None
    element = next((e for e in element if _name(e) == name), None)
  return element


def _children(element: Any, name: str) -> list[Any]:
  """Returns what is inside the child of this name, if there is one."""
  child = _child(element, name)
  return [] if child is None else list(child)


def _part(archive: zipfile.ZipFile, name: str) -> Any:
  """Parses one XML part of an Office file; an empty element if there is none."""
  try:
    if archive.getinfo(name).file_size <= MAX_PART:
      return ElementTree.fromstring(archive.read(name))
  except (KeyError, ElementTree.ParseError):
    pass
  return ElementTree.Element("none")


def _letters(number: int) -> str:
  text = ""
  while number > 0:
    number, rest = divmod(number - 1, 26)
    text = chr(65 + rest) + text
  return text


def _roman(number: int) -> str:
  text = ""
  for value, sign in (
      (1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"), (90, "XC"),
      (50, "L"), (40, "XL"), (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I"),
  ):
    while number >= value:
      text, number = text + sign, number - value
  return text


class _Numbering:
  """Works out the numbers that Word shows in front of paragraphs.

  They are not part of a document's text, but clauses are cited by them.
  """

  def __init__(self, archive: zipfile.ZipFile):
    self.levels: dict[str, dict[int, tuple[int, str, str, str]]] = {}
    self.lists: dict[str, tuple[str, dict[int, int]]] = {}
    self.styles: dict[str, tuple[str | None, str | None, str | None]] = {}
    self.counts: dict[str, dict[int, int]] = collections.defaultdict(dict)
    self.begun: set[str] = set()
    for item in _part(archive, "word/numbering.xml"):
      if _name(item) == "abstractNum":
        self.levels[_get(item, "abstractNumId") or ""] = {
            int(_get(level, "ilvl") or 0): self._level(level)
            for level in item
            if _name(level) == "lvl"
        }
      elif _name(item) == "num":
        base = _child(item, "abstractNumId")
        starts = {}
        for change in item:
          start = _child(change, "startOverride")
          if start is not None:
            starts[int(_get(change, "ilvl") or 0)] = int(_get(start, "val") or 1)
        if base is not None:
          self.lists[_get(item, "numId") or ""] = _get(base, "val") or "", starts
    for style in _part(archive, "word/styles.xml"):
      if _name(style) == "style":
        numbers = _child(style, "pPr", "numPr")
        parent = _child(style, "basedOn")
        self.styles[_get(style, "styleId") or ""] = (
            *self._numbers(numbers),
            None if parent is None else _get(parent, "val"),
        )

  @staticmethod
  def _level(level: Any) -> tuple[int, str, str, str]:
    def value(name: str, default: str) -> str:
      found = _child(level, name)
      return default if found is None else _get(found, "val") or default

    return (
        int(value("start", "1")), value("numFmt", "decimal"), value("lvlText", ""),
        value("pStyle", ""),
    )

  @staticmethod
  def _numbers(numbers: Any) -> tuple[str | None, str | None]:
    if numbers is None:
      return None, None
    found = _child(numbers, "numId"), _child(numbers, "ilvl")
    return tuple(None if e is None else _get(e, "val") for e in found)

  def label(self, paragraph: Any) -> str:
    """Returns the number of the next paragraph, or an empty string."""
    settings = _child(paragraph, "pPr")
    style = _child(settings, "pStyle") if settings is not None else None
    style = "" if style is None else _get(style, "val") or ""
    number, depth = self._numbers(_child(paragraph, "pPr", "numPr"))
    name, seen = style, set()
    while number is None and name in self.styles and name not in seen:
      seen.add(name)
      number, inherited, parent = self.styles[name]
      depth = depth or inherited
      if number is None:
        name = parent or ""
    if number not in self.lists:
      return ""
    base, starts = self.lists[number]
    levels = self.levels.get(base, {})
    if depth is None:
      linked = [n for n, level in levels.items() if name and level[3] == name]
      depth = str(linked[0]) if linked else "0"
    level = int(depth)
    if level not in levels:
      return ""
    counts = self.counts[base]
    if number not in self.begun:
      self.begun.add(number)
      counts.update({n: start - 1 for n, start in starts.items()})
    counts[level] = counts.get(level, levels[level][0] - 1) + 1
    for deeper in [n for n in counts if n > level]:
      del counts[deeper]
    if levels[level][1] == "bullet":
      return "-"

    def shown(match: Any) -> str:
      n = int(match[1]) - 1
      start, form = levels.get(n, (1, "decimal", "", ""))[:2]
      count = counts.get(n, start)
      return {
          "upperLetter": _letters(count), "lowerLetter": _letters(count).lower(),
          "upperRoman": _roman(count), "lowerRoman": _roman(count).lower(),
          "decimalZero": f"{count:02}", "none": "",
      }.get(form, str(count))

    return re.sub(r"%(\d)", shown, levels[level][2])


def _runs(element: Any) -> Iterator[str]:
  """Yields the pieces of a Word paragraph in reading order."""
  for child in element:
    name = _name(child)
    if name == "t":
      yield child.text or ""
    elif name == "delText":
      yield f"[deleted: {child.text or ''}]"
    elif name in ("tab", "ptab"):
      yield " "
    elif name in ("br", "cr"):
      yield "\n"
    elif name == "noBreakHyphen":
      yield "-"
    elif name in ("footnoteReference", "endnoteReference"):
      yield f"[note {_get(child, 'id')}]"
    elif name == "commentReference":
      yield f"[comment {_get(child, 'id')}]"
    elif name not in ("Fallback", "pPr", "rPr", "instrText"):  # the same text twice
      yield from _runs(child)


def _blocks(parent: Any, numbering: _Numbering | None) -> Iterator[str]:
  """Yields the paragraphs and table rows of a part of a Word file."""
  for block in parent:
    name = _name(block)
    if name == "p":
      label = numbering.label(block) if numbering else ""
      text = "".join(_runs(block)).strip()
      if text:
        yield f"{label} {text}".strip()
    elif name == "tbl":
      for row in block.iter():
        if _name(row) == "tr":
          cells = [
              " / ".join(_blocks(cell, numbering)).replace("\n", " ")
              for cell in row
              if _name(cell) == "tc"
          ]
          yield " | ".join(cells)
    elif name in ("sdt", "sdtContent", "customXml", "ins", "smartTag"):
      yield from _blocks(block, numbering)


def docx(data: bytes) -> str:
  """Returns a Word file's text: numbered clauses, tables, notes and comments."""
  with zipfile.ZipFile(io.BytesIO(data)) as archive:
    body = _child(_part(archive, "word/document.xml"), "body")
    if body is None:
      raise Unreadable("is not a Word document inside")
    lines = list(_blocks(body, _Numbering(archive)))
    edges: dict[str, None] = {}  # each header or footer once
    for name in sorted(archive.namelist()):
      if re.fullmatch(r"word/(?:header|footer)\d*\.xml", name):
        edges.update(dict.fromkeys(_blocks(_part(archive, name), None)))
    if edges:
      lines = ["[header and footer] " + " / ".join(edges), *lines]
    kinds = {"footnotes": "note", "endnotes": "note", "comments": "comment"}
    for part, kind in kinds.items():
      for item in _part(archive, f"word/{part}.xml"):
        text = " ".join(_blocks(item, None))
        if text:
          who = f" by {_get(item, 'author')}" if _get(item, "author") else ""
          when = f", {(_get(item, 'date') or '')[:10]}" if _get(item, "date") else ""
          lines.append(f"[{kind} {_get(item, 'id')}{who}{when}] {text}")
  return tidy("\n".join(lines))


def _column(reference: str) -> int:
  number = 0
  for letter in re.match(r"[A-Z]*", reference)[0]:
    number = number * 26 + ord(letter) - 64
  return number


def _date_styles(archive: zipfile.ZipFile) -> set[int]:
  """Returns the cell styles of a workbook that show a number as a date."""
  styles = _part(archive, "xl/styles.xml")
  dates = {*range(14, 23), *range(27, 37), *range(45, 48), *range(50, 59)}
  for form in _children(styles, "numFmts"):
    code = re.sub(r'"[^"]*"|\[[^\]]*\]|\\.', "", _get(form, "formatCode") or "")
    if re.search(r"[ymdhs]", code, re.I) and "general" not in code.lower():
      dates.add(int(_get(form, "numFmtId") or 0))
  return {
      n
      for n, style in enumerate(_children(styles, "cellXfs"))
      if int(_get(style, "numFmtId") or 0) in dates
  }


def _shown(value: str, date: bool, shift: int) -> str:
  """Returns a number the way a reader of the sheet sees it, about."""
  try:
    number = float(value)
  except ValueError:
    return value
  if date and 0 < number < 2_958_466:
    moment = EPOCH + datetime.timedelta(days=number + shift)
    form = "%H:%M" if number < 1 else "%Y-%m-%d" if number % 1 == 0 else "%Y-%m-%d %H:%M"
    return moment.strftime(form)
  return f"{number:.12g}"


def workbook(data: bytes) -> list[Sheet]:
  """Reads the cells of an Excel file. A formula without a stored result is shown."""
  with zipfile.ZipFile(io.BytesIO(data)) as archive:
    book = _part(archive, "xl/workbook.xml")
    if _child(book, "sheets") is None:
      raise Unreadable("is not an Excel workbook inside")
    targets = {
        _get(r, "Id"): _get(r, "Target") or ""
        for r in _part(archive, "xl/_rels/workbook.xml.rels")
    }
    shared = [
        "".join(
            t.text or ""
            for s in item
            for t in (s.iter() if _name(s) == "r" else (s,))
            if _name(t) == "t"
        )
        for item in _part(archive, "xl/sharedStrings.xml")
    ]
    dates = _date_styles(archive)
    settings = _child(book, "workbookPr")
    late = settings is not None and _get(settings, "date1904") in ("1", "true")
    shift = 1462 if late else 0  # days
    sheets = []
    for sheet in _children(book, "sheets"):
      target = targets.get(_get(sheet, "id"), "")
      place = target.lstrip("/") if target.startswith("/") else f"xl/{target}"
      rows: dict[int, dict[int, str]] = {}
      for row in _children(_part(archive, place), "sheetData"):
        cells, last = {}, 0
        for cell in row:
          last = _column(_get(cell, "r") or "") or last + 1
          kind, value = _get(cell, "t") or "n", _child(cell, "v")
          text = "" if value is None else value.text or ""
          formula = _child(cell, "f")
          if kind == "inlineStr":
            text = "".join(t.text or "" for t in cell.iter() if _name(t) == "t")
          elif kind == "s" and text.isdigit():
            text = shared[int(text)] if int(text) < len(shared) else ""
          elif kind == "b":
            text = "TRUE" if text == "1" else "FALSE"
          elif kind == "n" and text:
            text = _shown(text, int(_get(cell, "s") or 0) in dates, shift)
          if not text and formula is not None and formula.text:
            text = f"={formula.text}"
          if text.strip():
            cells[last] = " ".join(text.split())
        if cells:
          rows[int(_get(row, "r") or len(rows) + 1)] = cells
      name = _get(sheet, "name") or f"sheet {len(sheets) + 1}"
      sheets.append((name, _get(sheet, "state") not in (None, "visible"), rows))
    return sheets


def _cell_comments(data: bytes) -> list[str]:
  """Returns the comments in the cells of an Excel file."""
  lines = []
  with zipfile.ZipFile(io.BytesIO(data)) as archive:
    for name in sorted(archive.namelist()):
      if re.fullmatch(r"xl/(?:comments/)?comment\w*\.xml", name):
        for item in _part(archive, name).iter():
          if _name(item) == "comment":
            text = " ".join(t.text or "" for t in item.iter() if _name(t) == "t")
            words = " ".join(text.split())
            lines.append(f"[comment in cell {_get(item, 'ref')}] {words}")
  return lines


def xlsx(data: bytes) -> str:
  """Returns an Excel file's text, a line per row, with the row's number."""
  parts = []
  for name, hidden, rows in workbook(data):
    width = max((max(cells) for cells in rows.values()), default=0)
    name += ", hidden" if hidden else ""
    head = f"[sheet {name}, columns A to {_letters(width) or 'A'}]"
    lines = [
        f"{number}: " + " | ".join(cells.get(n, "") for n in range(1, max(cells) + 1))
        for number, cells in sorted(rows.items())
    ]
    parts.append("\n".join([head, *lines]))
  return "\n\n".join(parts + _cell_comments(data)).strip()


def pptx(data: bytes) -> str:
  """Returns the text of slides and of the notes below them."""
  with zipfile.ZipFile(io.BytesIO(data)) as archive:
    found = []
    for name in archive.namelist():
      match = re.fullmatch(r"ppt/(slides|notesSlides)/\w+?(\d+)\.xml", name)
      if match:
        found.append((int(match[2]), match[1] != "slides", name))
    lines = []
    for number, notes, name in sorted(found):
      lines.append(f"[{'notes of ' if notes else ''}slide {number}]")
      for item in _part(archive, name).iter():
        if _name(item) == "p":
          lines.append("".join(t.text or "" for t in item.iter() if _name(t) == "t"))
  return tidy("\n".join(lines))


def _pdf_libraries(path: str) -> tuple[list[str], int]:
  """Returns a PDF's pages from the first library that can read it.

  They can be a hundred times slower than pdftotext, so this stops after a while.

  Returns:
    The texts of the pages it had time for, and how many pages there are.
  """
  def mupdf() -> Any:
    import pymupdf  # pylint: disable=import-outside-toplevel
    file = pymupdf.open(path)
    return len(file), (page.get_text("text", sort=True) for page in file)

  def plumber() -> Any:
    import pdfplumber  # pylint: disable=import-outside-toplevel
    file = pdfplumber.open(path)
    return len(file.pages), (p.extract_text(layout=True) or "" for p in file.pages)

  def pypdf_() -> Any:
    import pypdf  # pylint: disable=import-outside-toplevel
    file = pypdf.PdfReader(path)
    return len(file.pages), (page.extract_text() or "" for page in file.pages)

  def pdfium() -> Any:
    import pypdfium2  # pylint: disable=import-outside-toplevel
    file = pypdfium2.PdfDocument(path)
    return len(file), (page.get_textpage().get_text_range() for page in file)

  for reader in (mupdf, plumber, pypdf_, pdfium):
    try:
      total, texts = reader()
      pages, end = [], time.monotonic() + PDF_SECONDS
      for text in texts:
        pages.append(text)
        if time.monotonic() > end:
          break
      return pages, total
    except Exception:  # pylint: disable=broad-except
      continue  # not installed, or it cannot read this file
  raise Unreadable(NO_READER)


def _pdf_notes(path: str) -> list[str]:
  """Returns the remarks that somebody has put on the pages of a PDF."""
  try:
    import pymupdf  # pylint: disable=import-outside-toplevel
    lines = []
    for number, page in enumerate(pymupdf.open(path), 1):
      for note in page.annots() or ():
        text = " ".join((note.info.get("content") or "").split())
        if text:
          lines.append(f"[remark on page {number}, {note.type[1]}] {text}")
    return lines
  except Exception:  # pylint: disable=broad-except
    return []


def pdf(data: bytes, path: str | None = None) -> tuple[str, int, str]:
  """Returns a PDF's text, its number of pages, and which of them have no text."""
  if path is None:
    with tempfile.NamedTemporaryFile(suffix=".pdf") as file:
      file.write(data)
      file.flush()
      return pdf(data, file.name)
  pages: list[str] = []
  if shutil.which("pdftotext"):
    try:
      ran = subprocess.run(
          ["pdftotext", "-layout", "-enc", "UTF-8", "-q", path, "-"],
          capture_output=True, timeout=PDF_SECONDS, check=False,
      )
      if ran.returncode == 0:
        pages = ran.stdout.decode("utf-8", "replace").split("\f")
        pages = pages[:-1] if len(pages) > 1 else pages  # it ends each page with one
    except (subprocess.TimeoutExpired, OSError):
      pass
  total = len(pages)
  if not pages:
    pages, total = _pdf_libraries(path)
  pages = [tidy(page) for page in pages]
  text = "\n\n".join(f"[page {n}]\n{p}" for n, p in enumerate(pages, 1) if p)
  bare = [n for n, page in enumerate(pages, 1) if len(page) < FEW]
  notes = []
  if bare:
    notes.append(f"no text on page {spans(bare)} of {total}: a scan or a drawing")
  if len(pages) < total:
    notes.append(f"only the first {len(pages)} of {total} pages were read")
  return "\n\n".join([text, *_pdf_notes(path)]).strip(), total, "; ".join(notes)


def spans(numbers: list[int]) -> str:
  """Writes 1, 2, 3, 7 as "1-3, 7"."""
  groups: list[list[int]] = []
  for n in numbers:
    if groups and n == groups[-1][1] + 1:
      groups[-1][1] = n
    else:
      groups.append([n, n])
  return ", ".join(f"{a}" if a == b else f"{a}-{b}" for a, b in groups)


def markup(text: str) -> str:
  """Returns the words of an HTML or a similar text without its tags."""
  text = re.sub(r"(?is)<(script|style)\b.*?</\1\s*>", " ", text)
  text = re.sub(r"(?i)<(?:br|/p|/tr|/li|/h\d|/div|/title)\b[^>]*>", "\n", text)
  text = re.sub(r"(?i)</t[dh]\s*>", " | ", text)
  text = html.unescape(re.sub(r"<[^<>]{1,400}>", " ", text))
  return tidy("\n".join(" ".join(line.split()) for line in text.splitlines()))


def mail(data: bytes) -> str:
  """Returns an e-mail: who, when, what, and the text of what is attached."""
  message = email.message_from_bytes(data, policy=email.policy.default)
  lines = [
      f"{name}: {message[name]}"
      for name in ("From", "To", "Cc", "Date", "Subject")
      if message[name]
  ]
  body = message.get_body(("plain", "html"))
  if body is not None:
    text = body.get_content()
    lines += ["", markup(text) if body.get_content_subtype() == "html" else text]
  for item in message.iter_attachments():
    name = item.get_filename() or "without a name"
    lines.append(f"\n[attached: {name}]")
    try:
      lines.append(text_of(name, item.get_payload(decode=True) or b"")[0])
    except Unreadable as exc:
      lines.append(f"[{exc}]")
  return tidy("\n".join(lines))


def dxf(data: bytes) -> str:
  """Returns the layers of a drawing and the texts on them."""
  if data.startswith(b"AutoCAD Binary DXF"):
    raise Unreadable("is a binary drawing")
  lines = decode(data).splitlines()
  counts: dict[str, collections.Counter[str]] = {}
  texts, entity, unit, section = [], {}, "", ""

  def close() -> None:
    kind = entity.get("0", "")
    if section not in ("ENTITIES", "BLOCKS") or not kind or kind in FRAME:
      return
    layer = entity.get("8", "0")
    counts.setdefault(layer, collections.Counter())[kind] += 1
    text = entity.get("3", "") + entity.get("1", "")
    if kind == "DIMENSION" and entity.get("42") and text in ("", "<>"):
      text = f"{float(entity['42']):.6g}"
    if text and kind in ("TEXT", "MTEXT", "ATTRIB", "ATTDEF", "DIMENSION", "MULTILEADER"):
      text = re.sub(r"\\P", " ", text)
      text = re.sub(r"\\[A-Za-z][^;\\{}]*;|[{}]", "", text)
      text = re.sub(r"\\U\+([0-9A-Fa-f]{4})", lambda m: chr(int(m[1], 16)), text)
      for code, sign in (("%%c", "\u00d8"), ("%%d", "\u00b0"), ("%%p", "\u00b1")):
        text = re.sub(code, sign, text, flags=re.I)
      try:
        x, y = float(entity.get("10", 0)), float(entity.get("20", 0))
      except ValueError:
        x = y = 0.0
      own = kind in ("ATTRIB", "ATTDEF") and "2" in entity
      name = " of " + entity["2"] if own else ""
      texts.append((layer, -y, x, f"{kind}{name}", " ".join(text.split())))

  for n in range(0, len(lines) - 1, 2):
    code, value = lines[n].strip(), lines[n + 1]
    if code not in ("1", "3"):  # a long text is cut into pieces, often at a space
      value = value.strip()
    if code == "0":
      close()
      if value == "SECTION":
        section = lines[n + 3].strip() if n + 3 < len(lines) else ""
      entity = {"0": value}
    elif code == "3":
      entity["3"] = entity.get("3", "") + value  # a long text comes in pieces
    elif code == "70" and lines[max(n - 1, 0)].strip() == "$INSUNITS":
      unit = {"1": "inches", "2": "feet", "4": "mm", "5": "cm", "6": "m"}.get(value, "")
    else:
      entity.setdefault(code, value)
  close()
  if not counts:
    raise Unreadable("has no entities")
  head = [f"[drawing{', units: ' + unit if unit else ''}]"]
  for layer, kinds in sorted(counts.items()):
    shown = ", ".join(f"{count} {kind}" for kind, count in kinds.most_common(6))
    head.append(f"[layer {layer}] {shown}")
  body = [
      f"{layer} | {kind} at {x:.6g}, {-y:.6g} | {text}"
      for layer, y, x, kind, text in sorted(texts)
  ]
  return "\n".join(head + body)


def step(data: bytes) -> str:
  """Returns what kinds of things a building model holds."""
  text = data.decode("latin-1")
  schema = re.search(r"FILE_SCHEMA\s*\(\s*\(\s*'([^']*)'", text)
  kinds = collections.Counter(re.findall(r"=\s*(IFC[A-Z0-9]+)\s*\(", text.upper()))
  shown = ", ".join(f"{n} {kind}" for kind, n in kinds.most_common(40))
  return f"[building model, schema {schema[1] if schema else 'unknown'}] {shown}"


def text_of(name: str, data: bytes, path: str | None = None) -> tuple[str, int, str]:
  """Returns a file's text, its number of pages or 0, and what is missing from it.

  Raises:
    Unreadable: If it has no text that can be read here.
  """
  ext = os.path.splitext(name)[1][1:].lower()
  if ext in PICTURES:
    raise Unreadable("is a picture")
  if ext in CONVERT:
    ext, data, path = CONVERT[ext], _converted(name, data), None
  try:
    if ext == "pdf":
      return pdf(data, path)
    if ext in ("docx", "docm"):
      return docx(data), 0, ""
    if ext in ("xlsx", "xlsm"):
      return xlsx(data), 0, ""
    if ext == "pptx":
      return pptx(data), 0, ""
    if ext == "zip":
      with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return "[archive] " + ", ".join(archive.namelist()[:200]), 0, ""
  except BROKEN as exc:
    raise Unreadable(f"cannot be opened ({type(exc).__name__})") from None
  if ext == "eml":
    return mail(data), 0, ""
  if ext == "dxf":
    return dxf(data), 0, ""
  if ext == "ifc":
    return step(data), 0, ""
  text = decode(data)
  if ext in ("htm", "html", "sec"):
    return markup(text), 0, ""
  if ext in ("txt", "md", "rst", "tex", ""):
    return tidy(text), 0, ""
  if ext in ("csv", "tsv"):
    rows = enumerate(text.splitlines(), 1)
    return "\n".join(f"{n}: {line}" for n, line in rows if line.strip()), 0, ""
  return tidy(text), 0, ""  # program code, logs, settings, raw data


def _converted(name: str, data: bytes) -> bytes:
  """Turns an old Office format into its present one, if LibreOffice is there."""
  program = shutil.which("soffice") or shutil.which("libreoffice")
  if not program:
    raise Unreadable("has an old format that nothing here can read")
  ext = os.path.splitext(name)[1][1:].lower()
  with tempfile.TemporaryDirectory() as folder:
    source = os.path.join(folder, f"source.{ext}")
    with open(source, "wb") as file:
      file.write(data)
    try:
      subprocess.run(
          [program, f"-env:UserInstallation=file://{folder}/home", "--headless",
           "--convert-to", CONVERT[ext], "--outdir", folder, source],
          capture_output=True, timeout=PDF_SECONDS, check=False,
      )
      with open(os.path.join(folder, f"source.{CONVERT[ext]}"), "rb") as file:
        return file.read()
    except (OSError, subprocess.TimeoutExpired):
      raise Unreadable("could not be converted") from None


def digest(name: str, text: str) -> str:
  """Shortens what a reader need not see in full: long tables and raw data."""
  if os.path.splitext(name)[1][1:].lower() in PROSE:
    return shorten(text, MAX_TEXT)
  parts = []
  for part in re.split(r"\n\n(?=\[sheet )", text):
    lines = part.splitlines()
    sentences = sum(
        any(len(cell.split()) > 4 for cell in line.split("|")) for line in lines
    )
    if sentences * 4 >= len(lines):
      parts.append(shorten(part, MAX_TABLE))
      continue
    if len(lines) > MAX_ROWS:
      more = len(lines) - MAX_ROWS
      lines = [*lines[: MAX_ROWS - 10], f"[... {more} more rows ...]", *lines[-10:]]
    parts.append(shorten("\n".join(lines), MAX_DATA))
  return shorten("\n\n".join(parts), MAX_TEXT)


def record(path: str, target: str, data: bytes | None = None) -> list[dict[str, Any]]:
  """Reads one file, or the files in an archive.

  Args:
    path: The file; for one from an archive, with the archive's path in front.
    target: Where to write its whole text, without the ending `.txt`.
    data: Its content if it is from an archive.

  Returns:
    A record for each. Whatever goes wrong is in the record, not raised.
  """
  result: dict[str, Any] = {"path": path, "text": "", "pages": 0, "note": ""}
  try:
    inside = data is not None
    if data is None:
      if os.path.getsize(path) > MAX_FILE:
        raise Unreadable("is too large to open here")
      with open(path, "rb") as file:
        data = file.read()
    if path.lower().endswith(".zip") and not inside:
      records = []
      with zipfile.ZipFile(io.BytesIO(data)) as archive:
        files = [m for m in archive.infolist() if not m.is_dir()]
        for member in files[:MAX_MEMBERS]:
          place = os.path.normpath("/" + member.filename)  # never above the folder
          if member.file_size > MAX_PART:
            continue
          try:
            content = archive.read(member)
          except BROKEN:
            note = "is damaged in the archive"
            records.append({"path": path + place, "text": "", "pages": 0, "note": note})
          else:
            records += record(path + place, target + place, content)
      return records
    text, result["pages"], result["note"] = text_of(
        path, data, None if inside else path
    )
    if text:
      os.makedirs(os.path.dirname(target), exist_ok=True)
      with open(f"{target}.txt", "w", encoding="utf-8", errors="replace") as file:
        file.write(text)
      result["text"] = digest(path, text)
    else:
      result["note"] = result["note"] or "has no text"
  except Unreadable as exc:
    result["note"] = str(exc)
  except Exception as exc:  # pylint: disable=broad-except
    result["note"] = f"could not be read ({type(exc).__name__})"
  return [result]


def fit(records: list[dict[str, Any]], limit: int = MAX_ALL) -> None:
  """Shortens the longest texts until all of them together fit."""
  left, sizes = limit, sorted(
      records, key=lambda r: len(r["text"].encode("utf-8", "replace"))
  )
  for n, item in enumerate(sizes):
    share, size = left // (len(sizes) - n), len(item["text"].encode("utf-8", "replace"))
    if size > share:
      # A character can take more than one byte.
      item["text"] = shorten(item["text"], len(item["text"]) * share // size - 100)
      item["note"] = "; ".join(filter(None, [item["note"], "only a part of it was read"]))
      size = len(item["text"].encode("utf-8", "replace"))
    left -= size


def main(paths: str, result: str, folder: str, seconds: str) -> None:
  with open(paths, encoding="utf-8") as file:
    names = json.load(file)
  end, records = time.monotonic() + float(seconds), []
  for path, name in names.items():
    if time.monotonic() > end:
      records.append({"path": path, "text": "", "pages": 0, "note": "no time to open it"})
    else:
      records += record(path, os.path.join(folder, name))
  fit(records)
  with open(result, "w", encoding="utf-8", errors="replace") as file:
    json.dump(records, file, ensure_ascii=False)


if __name__ == "__main__":
  main(*sys.argv[1:5])
