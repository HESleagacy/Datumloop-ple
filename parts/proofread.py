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

"""Reads delivered files the way a proofreader does, without a model.

Three kinds of slips are small to make and large in effect. A name that is written
otherwise than in the task's files belongs to nothing, so everything said about it is
lost. A blank or a choice of a template that was left open makes a document unusable.
And a file that a program cannot open is no file.

This compares delivered files with the documents of the task. It knows nothing about any
particular task, and what it finds is a question for the agent: a blank can be meant
for a signature.
"""

from __future__ import annotations

import ast
import collections
import csv
import io
import json
import posixpath
import re
import warnings
import zipfile
from typing import Any, Iterator

import extract

TEXTS = "docx pptx xlsx xlsm csv tsv md txt pdf sec".split()  # searched for blanks
PICTURES = "png jpg jpeg gif".split()
MAX_MEMBERS = 200  # files looked at in one package
MAX_BOOK = 3_000_000  # bytes; a larger workbook takes minutes to open
# Bytes of a file that is opened here, except a PDF. In memory it can take 20 to 130
# times as much, and it shares that with the harness.
MAX_OPEN = 9_000_000
FEW_CHOICES = 3  # so many brackets of a template may be left by accident
FEW_NAMES = 4  # fewer numbers in a column say nothing
FEW_ALIKE = 3  # nor do fewer names that are written otherwise
SHOWN = 5  # examples in one finding
LAID_OUT = ("xlsx", "xlsm", "csv", "tsv", "json")  # have headings or keys to compare
TOP = 15  # rows in which the heading of a table is looked for

# What is written where something is still to come. Lines of underscores are left out:
# they are mostly for a signature.
_BLANK = re.compile(
    r"\[\s*_{2,}\s*\]|\[\s{0,5}\]|\{\{[^{}\n]{1,80}\}\}|\blorem ipsum\b"
    r"|[\[<]\s*(?:insert|enter|fill in|specify|your|tbd|tbc|to be (?:determined"
    r"|completed|confirmed|added)|x{2,}|\.{3}|company name|project name|name|date)\b"
    r"[^\]>\n]{0,80}[\]>]"
    r"|(?-i:\b(?:TBD|TODO|FIXME|XXX+)\b)|\?{3,}",
    re.I,
)
_TICKED = re.compile(r"\[[xX\u2713\u2714]\]|\u2612|\u2611")
_BRACKET = re.compile(r"\[([^\[\]\n]{1,200})\]")
# A unit in brackets, as in "length [mm]", or the number of a reference
_UNIT = re.compile(r"[\w\u00b0%\u00b5\u00b2\u00b3/\u00b7^.*-]{1,10}")
_NAME = re.compile(r"[A-Za-z0-9]+(?:[-_./][A-Za-z0-9]+){0,4}")
_WORD_NUMBER = re.compile(r"\b([A-Za-z]{1,8}) (\d{1,5}[A-Za-z]?)\b")
_SERIES = re.compile(r"([A-Za-z]{1,8}(?:[-_./][A-Za-z]{1,4})?[-_./]?)(\d{1,5}[A-Za-z]?)")
# Columns with a numbering that belongs to the delivered file itself
_OWN = re.compile(
    r"\b(?:req|requirement|constraint|finding|issue|risk|note|action|question"
    r"|assumption|check|comment|remark|conflict|entry|record|rev|revision|page|row"
    r"|step)s?\b",
    re.I,
)
# Words in the heading of a column of names
_NAMES = frozenset(
    "id ids no nr number mark tag name label ref reference code key".split()
)
# Columns whose bare numbers are amounts, or count the rows
_AMOUNT = re.compile(
    r"\b(?:qty|quantity|quantities|counts?|number of|totals?|sum|year|month|day|rank"
    r"|seq|sequence|index|pcs|pieces|items?)\b|#",
    re.I,
)


def plain(name: str) -> str:
  """Returns a name without what people write differently: case, marks and zeros.

  A mark between two numbers stays, since 1-12 and 11-2 are different things.
  """
  name = re.sub(r"(?<![\d.])0+(?=\d)", "", name)
  name = re.sub(r"(?<=\d)[-_./ ]+(?=\d)", "\0", name)
  return re.sub(r"[-_./ ]", "", name).replace("\0", "-").upper()


class Sources:
  """What the documents of a task write, to compare the delivered files with."""

  def __init__(self, texts: list[str], books: list[str] = ()):
    """Takes the task and its documents, and apart from them long reference books.

    Names in a book are those of other projects, but templates can be long.
    """
    self.choices: set[str] = set()
    for text in [*texts, *books]:
      found = _BRACKET.findall(extract.MARK.sub("", text))
      self.choices.update(" ".join(c.split()) for c in found)
    self.text = "\n".join(texts)
    self.names: set[str] = set()
    for text in texts:
      found = _NAME.findall(text)
      found += [part for n in found if "/" in n for part in n.split("/")]  # B21/B22
      self.names.update(
          n for n in found
          if len(n) < 30 and re.search(r"\d", n) and re.search(r"[A-Za-z]", n)
      )
      self.names.update(" ".join(pair) for pair in _WORD_NUMBER.findall(text))
    self.alike: dict[str, set[str]] = collections.defaultdict(set)
    # Numbers with the same letters in front, such as H: {"1": "H01", "2": "H02"}
    self.series: dict[str, dict[str, str]] = collections.defaultdict(dict)
    for name in sorted(self.names):
      self.alike[plain(name)].add(name)
      match = _SERIES.fullmatch(name)
      if match:
        self.series[match[1]][plain(match[2])] = name


def unfinished(text: str, choices: set[str]) -> str:
  """Says which blanks are left, and which choices of a template nobody has made."""
  text = extract.MARK.sub("", text)
  blanks = [" ".join(m[0].split()) for m in _BLANK.finditer(text)]
  if _TICKED.search(text):  # a form with boxes, some of them ticked
    blanks = [b for b in blanks if b not in ("[ ]", "[]")]
  left = [
      f"[{c}]"
      for c in (" ".join(c.split()) for c in _BRACKET.findall(text))
      if c in choices
      and re.search(r"[A-Za-z]{2}", c)
      and (c.lower() in ("and", "or", "and/or") or not _UNIT.fullmatch(c))
      and not _BLANK.fullmatch(f"[{c}]")
  ]
  found = []
  if blanks:
    found.append(
        f"has {len(blanks)} place(s) that look unfinished, such as {_shown(blanks)}."
        " Complete them. Only what others fill in later on purpose stays blank, such as"
        " a signature or a reading on a form."
    )
  if len(left) > FEW_CHOICES:
    found.append(
        f"has {len(left)} passages in brackets that stand in the same brackets in a file"
        f" of the task, such as {_shown(left)}. If these are the choices of a template,"
        " decide each one, delete what does not apply, and remove the brackets."
    )
  return " It also ".join(found)


def _shown(items: list[str]) -> str:
  """Lists a few different examples, the most frequent first."""
  kinds = [k for k, _ in collections.Counter(items).most_common(SHOWN)]
  return ", ".join(f"`{k[:60]}`" for k in kinds)


def misnamed(header: str, values: list[str], sources: Sources) -> str:
  """Says how the names in a column differ from those in the task's files."""
  values = [re.sub(r"^(\d+)\.0$", r"\1", v.strip()) for v in values]
  names = list(dict.fromkeys(v for v in values if v))
  words = header.replace("_", " ")
  if not names or _OWN.search(words):
    return ""
  if all(re.fullmatch(r"\d{1,5}[A-Za-z]?", n) for n in names):
    return "" if _AMOUNT.search(words) else _bare(header, names, sources)
  names = [
      n for n in names
      if len(n) < 30 and re.search(r"[A-Za-z]", n) and re.search(r"\d", n)
  ]
  other = {}
  for name in names:
    alike = sources.alike.get(plain(name))
    if alike and name not in sources.text:
      # "Table 4" and "TABLE 4" are the same to every reader.
      if " " not in name or name.lower() not in {a.lower() for a in alike}:
        other[name] = min(alike)
  known = sum(n in sources.names for n in names)
  # Either the whole column has another spelling, or one name among many right ones.
  if other and (
      len(other) >= max(FEW_ALIKE, 0.8 * len(names))
      or known >= max(FEW_ALIKE, 0.6 * len(names))
  ):
    some = ", ".join(f"{a} for {b}" for a, b in list(other.items())[:SHOWN])
    return (
        f"writes {len(other)} name(s) in the column `{header}` otherwise than the task's"
        f" files: {some}. Write them letter for letter, unless the task itself asks for"
        " this spelling"
    )
  return ""


def _bare(header: str, names: list[str], sources: Sources) -> str:
  """Says whether the task's files write these numbers with letters in front."""
  own = {plain(name) for name in names}
  prefix, known = max(
      sources.series.items(),
      key=lambda s: (len(s[1].keys() & own) / len(s[1].keys() | own), s[0]),
      default=("", {}),
  )
  both = len(known.keys() & own)
  # The files have to know nearly all of them, and hardly any others.
  every = len(known.keys() | own)
  if len(own) < FEW_NAMES or both < 0.8 * len(own) or both < 0.5 * every:
    return ""
  words = re.findall(r"[a-z]+", header.lower())
  letters = re.sub(r"[^a-z]", "", prefix.lower())
  initials = "".join(word[0] for word in words)
  if not ("".join(words).startswith(letters) or initials.startswith(letters)):
    # Any list can be numbered 1, 2, 3, and small numbers are mostly amounts.
    if own == {str(n) for n in range(1, len(own) + 1)}:
      return ""
    if any(len(n) == 1 for n in own) and not _NAMES.intersection(words):
      return ""
  some = [n for n in names if plain(n) in known][:3]
  return (
      f"writes {', '.join(some)} in the column `{header}`, where the task's files write"
      f" {', '.join(known[plain(n)] for n in some)}. Unless the task itself asks for bare"
      " numbers, write the names letter for letter, or nobody can tell what a row is"
      " about"
  )


def columns(name: str, data: bytes) -> Iterator[tuple[str, list[str]]]:
  """Yields the columns of the tables in a file, each with its heading."""
  ext = posixpath.splitext(name)[1][1:].lower()
  tables: list[list[list[str]]] = []
  if ext in ("xlsx", "xlsm"):
    for _, _, rows in extract.workbook(data):
      width = max((max(cells) for cells in rows.values()), default=0)
      tables.append([
          [cells.get(n, "") for n in range(1, width + 1)]
          for _, cells in sorted(rows.items())
      ])
  elif ext in ("csv", "tsv"):
    tables.append(_rows(ext, data))
  elif ext == "json":
    yield from _keys(json.loads(data.decode("utf-8-sig")))
  for rows in tables:
    top = _top(rows)
    if top is None:
      continue
    for n, header in enumerate(rows[top]):
      if header.strip():
        yield header.strip(), [row[n] for row in rows[top + 1 :] if n < len(row)]


def _top(rows: list[list[str]]) -> int | None:
  """Returns which row is the heading of a table, or None if there is none.

  A title may stand above it, so it is the fullest row of words on top.
  """
  words = [sum(bool(re.search(r"[A-Za-z]", c)) for c in row) for row in rows[:TOP]]
  return words.index(max(words)) if words and max(words) else None


def _paths(value: Any, place: str = "") -> Iterator[str]:
  """Yields where each key of a JSON file stands, such as `zones[].flow`."""
  if isinstance(value, dict):
    for key, item in value.items():
      yield (path := f"{place}.{key}" if place else str(key))
      yield from _paths(item, path)
  elif isinstance(value, list):
    for item in value:
      yield from _paths(item, f"{place}[]")


def relaid(name: str, data: bytes, old: bytes, alike: bool = False) -> str:
  """Says which headings, sheets or keys of an older version a file has lost.

  What a program or a person looks for under a name is not found under another one,
  even if that reads better. What was added is not reported.

  Args:
    name: File name; its extension says what both files are.
    data: The delivered file.
    old: The file it seems to be a new version of.
    alike: Whether the two must have something in common, or are not compared.
  """
  ext = posixpath.splitext(name)[1][1:].lower()
  if ext == "json":
    was, now = (
        list(dict.fromkeys(_paths(json.loads(d.decode("utf-8-sig")))))
        for d in (old, data)
    )
    lost = [p for p in was if p not in now]
    if not lost or (alike and len(lost) == len(was)):
      return ""
    # With a key goes all that is below it.
    lost = [p for p in lost if not any(p.startswith((f"{q}.", f"{q}[")) for q in lost)]
    return f"lacks {len(lost)} key(s) that it has there: {_shown(lost)}"
  if ext in ("csv", "tsv"):
    tables = [{"": _rows(ext, d)} for d in (old, data)]
  else:
    tables = [
        {
            sheet: [list(cells.values()) for _, cells in sorted(rows.items())]
            for sheet, _, rows in extract.workbook(d)
        }
        for d in (old, data)
    ]
  was, now = tables
  if alike and "" not in was and not was.keys() & now.keys():
    return ""
  found = []
  gone = [sheet for sheet in was if sheet not in now]
  if gone:
    found.append(f"lacks the sheet(s) {_shown(gone)}")
  for sheet, rows in was.items():
    top = _top(rows)
    if sheet not in now or top is None:
      continue
    headings = [c.strip() for c in rows[top] if c.strip()]
    there = {c.strip() for row in now[sheet][:TOP] for c in row}
    lost = [h for h in headings if h not in there]
    if len(headings) < 2 or not lost:
      continue
    if alike and not sheet and len(lost) == len(headings):
      continue
    found.append(
        f"lacks {len(lost)} of {len(headings)} column heading(s)"
        + (f" of the sheet `{sheet}`" if sheet else "")
        + f": {_shown(lost)}"
    )
  return ", and ".join(found)


def _rows(ext: str, data: bytes, strict: bool = False) -> list[list[str]]:
  """Returns the rows of a CSV file that are not empty.

  Raises:
    csv.Error: If a program cannot read it, or, with `strict`, not as it is meant.
  """
  text = extract.decode(data)
  mark = "\t" if ext == "tsv" else ","
  first = next((line for line in text.splitlines() if line.strip()), "")
  if ext == "csv" and first.count(";") > first.count(","):
    mark = ";"
  rows = csv.reader(io.StringIO(text), delimiter=mark, strict=strict)
  return [row for row in rows if any(row)]


def no_table(ext: str, data: bytes) -> str:
  """Says why a program does not get the table that a CSV file should hold."""
  text = extract.decode(data).strip()
  if re.match(r"<(?:!doctype|html|\?xml)\b", text, re.I):
    return "holds a web page or XML instead of a table"
  if text[:1] in ("[", "{"):
    try:
      json.loads(text)
      return "holds JSON instead of a table"
    except (ValueError, RecursionError):
      pass  # a table that only begins like that
  try:
    _rows(ext, data, strict=True)
  except csv.Error as exc:
    return (
        f"has a quote that is not closed, or not where its cell ends ({exc}), so"
        " programs run cells and rows together. Write it with a library"
    )
  return ""


def _keys(value: Any) -> Iterator[tuple[str, list[str]]]:
  """Yields the values that a list of records has under each key, as a column."""
  if isinstance(value, dict):
    for item in value.values():
      yield from _keys(item)
  elif isinstance(value, list):
    found: dict[str, list[str]] = collections.defaultdict(list)
    for item in value:
      if isinstance(item, dict):
        for key, entry in item.items():
          if isinstance(entry, (str, int)) and not isinstance(entry, bool):
            found[key].append(str(entry))
      yield from _keys(item)
    yield from found.items()


def uneven(ext: str, data: bytes) -> str:
  """Says whether some rows of a CSV file have more cells than its heading.

  A comma in a text without quotes does that, and moves all that follows it.
  """
  rows = _rows(ext, data)
  if len(rows) < 3:
    return ""
  width = len(rows[0])
  longer = [n for n, row in enumerate(rows, 1) if len(row) > width]
  if width < 2 or not longer or len(longer) > len(rows) / 2:
    return ""  # one with a title on top, or with several tables
  return (
      f"has {len(longer)} row(s) with more cells than its heading, the first is row"
      f" {longer[0]}: a text with a comma in it needs quotes. Write it with a library"
  )


def _open(ext: str, data: bytes) -> str:
  """Opens a file with the library that most programs use for its format.

  Returns:
    What is wrong with it if the library opens it all the same, or nothing.

  Raises:
    ImportError: If the library is not installed.
    Exception: Whatever it raises for a file that it cannot open.
  """
  # pylint: disable=import-outside-toplevel
  file = io.BytesIO(data)
  if ext == "py":
    ast.parse(data)
  elif ext in PICTURES:
    from PIL import Image

    with Image.open(file) as picture:
      picture.load()
  elif ext == "pdf":
    import pypdfium2

    if not len(pypdfium2.PdfDocument(file)):
      return "has no page"
  elif ext in ("xlsx", "xlsm") and len(data) <= MAX_BOOK:
    import openpyxl

    openpyxl.load_workbook(file)
  elif ext == "docx":
    import docx

    docx.Document(file)
  elif ext == "dxf" and not data.startswith(b"AutoCAD Binary DXF"):
    import ezdxf

    ezdxf.read(io.StringIO(extract.decode(data)))
  return ""


def imports(data: bytes) -> set[str]:
  """Returns the first names of the modules that a Python program imports."""
  try:
    with warnings.catch_warnings():
      warnings.simplefilter("ignore")
      tree = ast.parse(data)
  except (SyntaxError, ValueError, RecursionError, MemoryError):
    return set()
  names = set()
  for node in ast.walk(tree):
    if isinstance(node, ast.Import):
      names |= {alias.name.split(".")[0] for alias in node.names}
    elif isinstance(node, ast.ImportFrom):
      names |= {node.module.split(".")[0]} if node.module else {a.name for a in node.names}
  return names


def closed(ext: str, data: bytes) -> str:
  """Says why a program cannot open a file, if it tried and could not."""
  try:
    with warnings.catch_warnings():
      warnings.simplefilter("ignore")
      return _open(ext, data)
  except ImportError:
    return ""
  except Exception as exc:  # pylint: disable=broad-except
    line = getattr(exc, "lineno", None)
    text = " ".join(str(exc.args[0] if exc.args else "").split())[:120]
    return (
        f"cannot be opened as {ext.upper()}: {type(exc).__name__}"
        + (f" in line {line}" if line else "")
        + (f", {text}" if text else "")
    )


def inspect(
    name: str, data: bytes, sources: Sources, depth: int = 0
) -> list[tuple[str, str]]:
  """Proofreads one file and returns `(kind, problem)` pairs, as `gate.inspect` does.

  Args:
    name: File name; its extension says what the content should be.
    data: The file's bytes.
    sources: What the task's documents write.
    depth: How many archives this file was unpacked from.
  """
  ext = posixpath.splitext(name)[1][1:].lower()
  if ext == "zip" and not depth:
    found = []
    try:
      with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for member in archive.infolist()[:MAX_MEMBERS]:
          if not member.is_dir() and member.file_size <= extract.MAX_PART:
            found += [
                (kind, f"holds {member.filename}, which {text}")
                for kind, text in inspect(
                    member.filename, archive.read(member), sources, 1
                )
            ]
    except extract.BROKEN:
      pass  # the gate says that it is damaged
    return found
  if len(data) > MAX_OPEN and ext != "pdf":
    return []
  if not data.strip():
    return []  # the gate says that it is empty
  problem = closed(ext, data)
  if problem:
    return [("damaged", problem)]
  found = []
  try:
    if ext in TEXTS:
      text = extract.text_of(name, data)[0]
      if ext in ("docx", "pptx") and not text.strip():
        found.append(("empty", "has no text in it"))
      problem = unfinished(text, sources.choices)
      found += [("unfinished", problem)] if problem else []
    if ext in ("csv", "tsv"):
      problem = no_table(ext, data)
      if problem:
        return found + [("unreadable", problem)]
      problem = uneven(ext, data)
      found += [("unreadable", problem)] if problem else []
    problems = [misnamed(h, values, sources) for h, values in columns(name, data)]
    found += [("names", problem) for problem in dict.fromkeys(problems) if problem]
  except Exception:  # pylint: disable=broad-except
    pass  # whatever cannot be read here is the gate's business
  return found
