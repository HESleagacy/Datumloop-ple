# Copyright 2026 Google LLC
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

"""Finds the documents of a task that no list of requirements mentions.

An engineer that has found a few rules in one document tends to stop there. Whether a
list is complete cannot be told by a program, but whether it names a document can.
"""

import csv
import io
import posixpath
import re

from collections.abc import Iterable
from typing import Any

import extract

MAX_FILES = 400
MAX_BARE = 100_000  # bytes; a larger file without an extension is no document
READABLE = (
    "pdf docx docm doc rtf odt xlsx xlsm xls ods csv tsv pptx txt md rst tex html"
    " htm sec eml xml json yaml yml dxf ifc zip"
).split()
LEAST = 3  # documents; with fewer nobody needs a reminder
MAX_LISTED = 120  # documents named in one prompt
# What a list of requirements tends to be called, as a deliverable or a working file
LIST = re.compile(r"constraint|requirement|register|compliance|criteria|acceptance", re.I)
TABLES = ("csv", "tsv", "xlsx", "xlsm", "json", "md", "txt", "docx")
WRITTEN = ("docx", "pdf", "pptx")  # what a memo or a letter is handed in as
DESIGNED = ("zip", "ifc", "dxf", "xlsx", "xlsm")  # and what it is not
MAX_WRONG = 12  # cited places named in one prompt
_SOURCE = re.compile(r"document|source|file|reference|standard|spec", re.I)
_PLACE = re.compile(r"clause|section|article|paragraph|place|location", re.I)
# A number of a clause such as 4.2 or 26.5.3, and no version, date or amount
_CLAUSE = re.compile(
    r"(?<![\w.,-])(?<!rev )(?<!ver )(?<!version )(?<!revision )"
    r"\d{1,3}(?:\.\d{1,3}){1,5}(?![\d%]|\.\d| ?(?:[mck]?m|in|ft|k[NWVA]|psi|MPa)\b)",
    re.I,
)
_HEADING = re.compile(r"^\W*(?:(?:clause|section|article)\s+)?\d{1,3}(?:\.\d{1,3})+\b", re.I | re.M)
MIN_HEADINGS = 3  # with fewer, the text does not show how the document is numbered
_CODE = re.compile(r"[a-z]*\d[a-z0-9]{2,}")


def _extension(path: str) -> str:
  return posixpath.splitext(path)[1][1:].lower()


def plain(text: str) -> str:
  """Returns only the letters and digits of a text, in lower case."""
  return re.sub(r"[^a-z0-9]+", "", text.lower())


def is_list(name: str) -> bool:
  """Whether a file with this name may be a list of requirements."""
  return _extension(name) in TABLES and bool(LIST.search(posixpath.basename(name)))


def is_letter(names: Iterable[str]) -> bool:
  """Whether these deliverables are a memo or a letter, and not a design."""
  kinds = {_extension(name) for name in names}
  return bool(kinds & set(WRITTEN)) and not kinds & set(DESIGNED)


def mentioned(path: str, text: str) -> bool:
  """Whether a text, already `plain`, names a document by its file or its number."""
  stem = posixpath.splitext(posixpath.basename(path))[0]
  if plain(stem) and plain(stem) in text:
    return True
  # A list may write "Spec 26 05 73" or "RFI-014" for a file with a longer name.
  words = [plain(w) for w in re.split(r"_|\s+", stem)]
  return any(len(w) >= 5 and _CODE.fullmatch(w) and w in text for w in words)


def uncited(documents: Iterable[str], lists: Iterable[str]) -> list[str]:
  """Returns the documents that none of the lists mentions.

  Args:
    documents: Paths of the documents that came with the task.
    lists: The text of each list.
  """
  documents = sorted(documents)
  if len(documents) < LEAST:
    return []
  text = "\n".join(plain(each) for each in lists)
  return [path for path in documents if not mentioned(path, text)]


def _tables(name: str, data: bytes) -> list[list[tuple[int, list[str]]]]:
  """Returns the tables in a file, each a list of its rows with their numbers."""
  kind = _extension(name)
  if kind in ("xlsx", "xlsm"):
    return [
        [
            (number, [cells.get(n, "") for n in range(1, max(cells) + 1)])
            for number, cells in sorted(rows.items())
        ]
        for _, _, rows in extract.workbook(data)
    ]
  if kind in ("csv", "tsv"):
    text = extract.decode(data).lstrip("\ufeff")
    lines = csv.reader(io.StringIO(text), delimiter="\t" if kind == "tsv" else ",")
    return [[(number, row) for number, row in enumerate(lines, 1) if any(row)]]
  return []


def citations(
    name: str, data: bytes, documents: Iterable[str]
) -> list[tuple[int, str, str]]:
  """Returns the clauses a list cites: the row, the document's path, the number.

  Only rows that name exactly one of the documents count, and only columns whose
  heading says that they hold a place in it.
  """
  found, documents = [], list(documents)
  for rows in _tables(name, data):
    sources: list[int] = []
    for number, row in rows:
      if not sources:
        places = [n for n, cell in enumerate(row) if _PLACE.search(cell)]
        sources = [n for n, cell in enumerate(row) if _SOURCE.search(cell)]
        if not places or len(row) < 2 or max(map(len, row)) > 60:
          sources = []  # a title or a sentence, not the headings
        continue
      cited = plain(" ".join(row[n] for n in sources if n < len(row)))
      named = [path for path in documents if mentioned(path, cited)]
      if len(named) == 1:
        for n in places:
          cell = row[n] if n < len(row) else ""
          found += [(number, named[0], c) for c in _CLAUSE.findall(cell)]
  return found


def unfounded(rows: list[tuple[int, str, str]], texts: dict[str, str]) -> list[str]:
  """Returns the cited clauses that are nowhere in the text of their document.

  Args:
    rows: What `citations` returned.
    texts: The whole text of each document, by its path. One whose text shows no
      numbered headings is left out, since its numbers may have been lost.
  """
  wrong = []
  numbered = {p for p, t in texts.items() if len(_HEADING.findall(t)) >= MIN_HEADINGS}
  for number, path, clause in dict.fromkeys(rows):
    if path not in numbered:
      continue
    # "3.1" may be written 3.01, and it exists if 3.1.2 does.
    form = r"\.".join(f"0*{int(part)}" for part in clause.split("."))
    if not re.search(rf"(?<![\d.]){form}(?!\d)", texts[path]):
      wrong.append(f"row {number}: {clause} in {posixpath.basename(path)}")
  return wrong


MAX_LEFT = 40  # clauses shown in one prompt
MAX_WORDS = 220  # characters of each
LONG = 100_000  # a longer document is a standard; only what the others cite counts
_HEAD = re.compile(
    r"^[\W_]*(?:(?:section|clause|article|part|table)\s+)?"
    r"(\d{1,3}(?:[.-]\d{1,3}){1,5}|[A-Z]{1,3}-?\d{1,3}(?:\.\d{1,3})*|\d{1,2}(?=[.)]\s))(?![\w%])",
    re.I,
)
_DUTY = re.compile(
    r"\b(?:shall|must|required|minimum|maximum|at (?:least|most)|limited to|not exceed"
    r"|(?:no|not) (?:less|more|greater|fewer|larger|smaller|later) than)\b|[≤≥]",
    re.I,
)
_NUMBER = re.compile(r"(?<![\w.])\d+(?:[.,]\d+)*")
# An amount and its unit, and not a page, a row or a part of a name
_VALUE = re.compile(
    r"(?<![\w.§#-])(?<!\d,)(?<!p )(?<!p\. )(?<!page )(?<!row )(?<!sheet )(\d+(?:[.,]\d+)*)(?!-\d)"
    r"[\s,;|]*([a-z%°µ]*)", re.I
)
_FILE = re.compile(r"[\w./ -]*\.(?:" + "|".join(READABLE) + r")\b", re.I)
_ROW = re.compile(r"^\d+: ")  # what `extract` puts in front of each row of a table
# Not "supersedes" or "superseded: rev 2", which the document that governs may say
_OLD = re.compile(
    r"^\W*(?:superseded|withdrawn)\W*$|\b(?:is|been|status:?)\W+(?:superseded|withdrawn)\b", re.I | re.M
)
_OLD_NAME = re.compile(r"(?<![a-z])(?:superseded|withdrawn|obsolete)(?![a-z])", re.I)


def duties(text: str) -> list[tuple[str, str]]:
  """Returns the sentences of a document that demand something with a number.

  Each comes with the number of the clause it stands in, or "" if there is none.
  """
  clause, found, words = "", [], ""

  def take() -> None:
    for sentence in re.split(r"(?<=[A-Za-z\d)%][.;])\s+(?=[A-Z(])", words):
      if _DUTY.search(sentence) and _NUMBER.search(_HEAD.sub("", sentence)):
        found.append((clause, " ".join(sentence.split())))

  for line in text.splitlines():
    head = _HEAD.match(line)
    if head or not line.strip():
      take()
      words = ""
    clause = head[1] if head else clause
    words += " " + line.strip()
  take()
  return list(dict.fromkeys(found))


def _same(one: tuple[str, str], other: tuple[str, str]) -> bool:
  """Whether two amounts can be the same: 0.15 m and 150 mm are, 15 mm and 150 mm not."""
  (a, unit), (b, another) = one, other
  if a.replace(",", "") == b.replace(",", ""):
    return True
  a, b = (re.sub(r"[.,]0+$", "", n) for n in (a, b))  # 50.0 is 50
  if a == b:
    return True
  digits = [re.sub(r"[.,]", "", n).strip("0") for n in (a, b)]
  return digits[0] == digits[1] and unit.lower() != another.lower()


def _holds(line: str, clause: str, sentence: str) -> bool:
  """Whether a row that names the document also has this demand of it.

  A row with the clause and none of its numbers, but others, has a wrong value.
  """
  limits = _NUMBER.findall(_HEAD.sub("", sentence))
  if clause:
    rest, cited = re.subn(rf"(?<![\d.-]){re.escape(clause)}(?![\d-])", " ", line, flags=re.I)
    if cited:
      values = _VALUE.findall(_FILE.sub(" ", _ROW.sub("", rest)))
      wanted = _VALUE.findall(_HEAD.sub("", sentence))
      return not values or any(_same(v, w) for v in values for w in wanted)
  return set(limits) <= set(_NUMBER.findall(line))


def left_out(texts: dict[str, str], lists: Iterable[str]) -> list[tuple[str, str, str]]:
  """Finds the demands of the documents that no row of a list has.

  Args:
    texts: The whole text of each document, by its path.
    lists: The text of each list, with a line for each row.

  Returns:
    The document, the clause and the sentence, the documents taking turns so that a
    long one does not push out the others.
  """
  rows = [(line, plain(line)) for text in lists for line in text.splitlines()]
  queues = []
  for path, text in sorted(texts.items()):
    if _OLD_NAME.search(path) or _OLD.search(text[:600]):
      continue
    title = plain(posixpath.basename(path))
    # A document often has its own number in its heading; that is no clause.
    wanted = [("" if plain(c) in title and not c[:1].isdigit() else c, s) for c, s in duties(text)]
    if len(text) > LONG:
      others = "\n".join(t for p, t in texts.items() if p != path and len(t) <= LONG)
      cited = set(re.findall(r"\d{1,3}(?:[.-]\d{1,3}){1,5}", others))
      wanted = [w for w in wanted if w[0] in cited]
    own = [line for line, bare in rows if mentioned(path, bare)]
    queue = [(path, *w) for w in wanted if not any(_holds(line, *w) for line in own)]
    if queue:
      queues.append(queue)
  return [q[n] for n in range(max(map(len, queues), default=0)) for q in queues if n < len(q)]


def choose(files: dict[str, Any], workdir: str) -> dict[str, str]:
  """Picks the documents among a task's files.

  Args:
    files: The paths, with their size in bytes first.
    workdir: The folder of the task.

  Returns:
    For each document, the name that its text gets.
  """
  chosen = {}
  for path in sorted(files):
    ext = posixpath.splitext(path)[1][1:].lower()
    if ext in READABLE or not ext and 0 < files[path][0] <= MAX_BARE:
      chosen[path] = short(path, workdir).lstrip("/")
  return dict(list(chosen.items())[:MAX_FILES])


def short(path: str, workdir: str) -> str:
  """Returns a path as seen from the workdir, if it is in there."""
  place = posixpath.normpath(workdir or "/").rstrip("/") + "/"
  return path[len(place) :] if path.startswith(place) else path
