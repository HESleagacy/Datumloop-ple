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

"""The delivery gate: checks what an agent left behind, without a model.

The evaluator does not tell a harness which files it will collect, so the gate
works from two things it can observe: the paths the instruction names, and the
files that appeared or changed since the task began. It reports files that are
missing, empty, damaged, or hard for a grader to read, and what `proofread.py`
finds in those that are handed in.

It knows nothing about any particular task. Its findings go back to the agent,
which decides what to do about them. A path in an instruction can be optional or
an example, so a finding is a question, not a verdict. The gate never edits what
an agent wrote. It can create a package that the task names and the agent never
built (`pack`), and put back the agent's own earlier copy of a file that a later
pass lost or broke (`keep`, `restore`).
"""

from __future__ import annotations

import asyncio
import base64
import collections
import dataclasses
import io
import json
import pathlib
import posixpath
import re
import shlex
import signal
import sys
import urllib.parse
import uuid
import zipfile
from typing import Any, Callable, Iterator, NamedTuple
from xml.etree import ElementTree
from xml.parsers import expat

import extract
import proofread
import taskbridge

# Formats that are worth recognising as a bare file name in running text.
DOCUMENTS = (
    "csv docx dwg dxf gif htm html ifc ipynb jpeg jpg json md pdf png pptx py"
    " rtf step stl svg tsv txt xls xlsm xlsx xml yaml yml zip"
).split()
OFFICE = {
    "docx": "word/document.xml",
    "pptx": "ppt/presentation.xml",
    "xlsx": "xl/workbook.xml",
    "xlsm": "xl/workbook.xml",
}
# Directories the task does not live in, or whose files nobody hands in.
SYSTEM = "bin boot dev etc lib lib64 proc root run sbin sys tmp usr var".split()
# The ones a task may still name as the place for its results.
SHARED = ("root", "tmp", "var")
CLUTTER = (
    ".git", "node_modules", "__pycache__", ".venv", ".cache", ".config",
    ".local", ".npm",
)
MAX_LISTING = 9_000_000  # bytes; a read_file answer holds 10 MB
MAX_OPENED = 40  # files the gate opens in one check
MAX_BYTES = 9_000_000  # a larger file is read in parts of this size
MAX_LARGE = 60_000_000  # and one above this is judged by its size alone, as are
MAX_ROOM = 150_000_000  # the large ones after this much of them in one check
MAX_MEMBER = 50_000_000  # bytes unpacked from one archive member
MAX_XML = 20_000_000  # bytes of one XML part that is parsed
MAX_FINDINGS = 20
MAX_MAPPED = 60  # lines in the map of the files
MAX_PACKED = 60_000_000  # bytes put into a package by `pack`
MODEL_SEC = 120  # for opening one building model
MAX_MODELS = 3  # in one package, and of those that came with the task
MAX_VERSIONS = 3  # older versions that a file is compared with
MAX_COMPARED = 6_000_000  # bytes of a model whose shapes are compared with others
# How a program ends that a broken file made crash, and not a lack of memory
CRASHES = (signal.SIGSEGV, signal.SIGABRT, signal.SIGBUS, signal.SIGFPE, signal.SIGILL)
# What is worth telling an agent about its container, if it is there.
LIBRARIES = (
    "openpyxl docx pptx ifcopenshell ezdxf pymupdf pdfplumber pypdf pypdfium2"
    " reportlab PIL cv2 numpy scipy pandas sympy shapely networkx matplotlib"
    " trimesh cadquery ortools pulp cvxpy"
).split()
PROGRAMS = (
    "libreoffice soffice pdftotext pdftoppm qpdf gs tesseract pandoc freecadcmd"
    " openscad octave Rscript node gcc jq zip"
).split()

_EXT = "|".join(sorted(DOCUMENTS, key=len, reverse=True))
_QUOTED = re.compile(r"[`\"']([^`\"'\n]{1,240})[`\"']")
_ABSOLUTE = re.compile(r"(?<![\w.:/~<>}*-])(/[\w.+-]+(?:/[\w.+-]+)+/?)(?![\w<{*])")
_RELATIVE = re.compile(
    rf"(?<![\w./:~<>}}*-])((?:\./)?(?:[\w+-][\w.+-]*/)*[\w+-][\w.+-]*\.(?:{_EXT}))"
    r"(?![\w/<{*-])",
    re.I,
)
_URL = re.compile(r"\b[a-z][a-z0-9+.-]*://\S+", re.I)
# "python3 /app/model.py" in backticks is a command, not a name with a space.
_COMMAND = re.compile(
    r"^(?:python[\d.]*|bash|sh|node|cat|ls|cp|mv|cd|unzip|zip|pip|uv|\./\S+)\s"
    r"|\s(?:\.{0,2}/|-|>|\|)"
)
_PLACEHOLDER = re.compile(r"[<>{}*$?|]|\.\.\.")

# What a name has for its revision
_REVISION = re.compile(
    r"(?:revision|rev|issue|version|ver|v|p|r)?\d{1,3}[a-z]?|rev[a-z]?"
    r"|revision|issue|version|old|new|updated|current|final|original"
)
# Elements of a building model that a reader expects to see. Spaces, storeys,
# openings and ports may do without a shape of their own.
_SOLID = re.compile(
    r"IFC(?:BEAM|COLUMN|FOOTING|MEMBER|PILE|PLATE|SLAB|WALL|WALLSTANDARDCASE"
    r"|BUILDINGELEMENTPROXY|\w+(?:SEGMENT|FITTING|TERMINAL))"
)
_STEP = re.compile(
    r"#(\d+)\s*=\s*(IFC[A-Z0-9]+)\s*\(((?:[^';]|'[^']*')*)\)\s*;", re.I
)
_FIELD = re.compile(r"'[^']*'|[(),]|[^'(),]+")

Listing = dict[str, "tuple[int, int]"]  # path: (bytes, modification time)


@dataclasses.dataclass(frozen=True)
class Finding:
  """One thing about the delivered files that looks wrong."""

  kind: str  # missing, empty, damaged, unreadable, nothing, unfinished, names, clash...
  path: str
  text: str

  def __str__(self) -> str:
    return f"{self.path}: {self.text}" if self.path else self.text


def extension(path: str) -> str:
  """Returns a path's extension in lower case, without its dot."""
  return posixpath.splitext(path)[1][1:].lower()


def named_paths(instruction: str) -> list[str]:
  """Finds the files and folders an instruction names, in order.

  Absolute paths count whatever they end in. Relative ones count only with an
  extension from `DOCUMENTS`, because "and/or" and "kN/m" look like paths too.
  Patterns such as `<name>.pdf` or `*.csv` are left out.

  Args:
    instruction: The task's text.

  Returns:
    The paths as written, without duplicates.
  """
  text = _URL.sub(" ", instruction)
  found: dict[int, str] = {}
  for match in _QUOTED.finditer(text):
    # Only quoting shows where a name with spaces starts and ends.
    path = match[1].strip()
    if (
        " " in path
        and extension(path) in DOCUMENTS
        and not _PLACEHOLDER.search(path)
        and not _COMMAND.search(path)
        and len(re.findall(rf"\.(?:{_EXT})\b", path, re.I)) == 1
        and ("/" in path or len(path.split()) <= 8)
    ):
      found[match.start(1)] = path
      text = (
          text[: match.start()]
          + " " * (match.end() - match.start())
          + text[match.end() :]
      )
  for pattern in (_ABSOLUTE, _RELATIVE):
    for match in pattern.finditer(text):
      found.setdefault(match.start(1), match[1].rstrip("."))
  return list(dict.fromkeys(found[n] for n in sorted(found)))


def roots(workdir: str, named: list[str]) -> list[str]:
  """Returns what to watch: the workdir, and where absolute paths point.

  A shared folder such as `/tmp` is not watched as a whole, because agents work
  there too. If the task names a file directly in one, only that file is.
  """
  workdir = posixpath.normpath(workdir or "/")
  candidates = [workdir]
  for path in named:
    if not path.startswith("/"):
      continue
    path = posixpath.normpath(path)
    parts = path.split("/")[1:]
    folder = posixpath.dirname(path) if extension(path) else path
    if parts[0] not in SYSTEM:
      candidates.append(folder)
    elif parts[0] in SHARED and len(parts) > 1:
      candidates.append(folder if folder.count("/") > 1 else path)
  kept: list[str] = []
  for path in sorted(set(candidates), key=len):
    if not covered(path, kept):
      kept.append(path)
  return kept


def covered(path: str, watched: list[str]) -> bool:
  """Whether a file at `path` would appear in a listing of `watched`."""
  for root in watched:
    if root == "/":
      if path == "/" or path.split("/")[1] not in SYSTEM:
        return True
    elif path == root or path.startswith(root + "/"):
      return True
  return False


async def snapshot(session: taskbridge.Session, watched: list[str]) -> Listing:
  """Lists every file under `watched` with its size and modification time.

  The listing goes through a temporary file because the output of a command is
  cut at 100 KB.

  Args:
    session: Active task session.
    watched: Folders from `roots`; one that does not exist is skipped.

  Returns:
    `{path: (bytes, mtime)}`.

  Raises:
    taskbridge.TaskError: If the listing cannot be made or read, or is not
      complete. A file missing from half a listing is not a missing file.
  """
  if not watched:
    return {}
  skip = [f"-name {shlex.quote(name)}" for name in CLUTTER]
  if "/" in watched:
    skip += [f"-path /{name}" for name in SYSTEM]
  listing = f"/tmp/.listing-{uuid.uuid4().hex}"
  result = await session.exec(
      f"find {' '.join(map(shlex.quote, watched))} -xdev"
      rf" \( {' -o '.join(skip)} \) -prune"
      f" -o -type f -exec stat -c '%s %Y %n' {{}} + 2>/dev/null"
      f" | head -c {MAX_LISTING} > {listing}",
      timeout_sec=120,
  )
  try:
    if result.get("timed_out"):
      raise taskbridge.TaskError("listing the files took too long")
    text = (await session.read_file(listing)).decode("utf-8", "replace")
    if len(text) >= MAX_LISTING * 0.99:
      raise taskbridge.TaskError("there are too many files to list")
  finally:
    await session.exec(f"rm -f {listing}", timeout_sec=30)
  files: Listing = {}
  for line in text.splitlines():
    size, _, rest = line.partition(" ")
    mtime, _, path = rest.partition(" ")
    if size.isdigit() and mtime.isdigit() and path.startswith("/"):
      files[path] = (int(size), int(mtime))
  return files


def locate(path: str, workdir: str, files: Listing) -> str | None:
  """Returns where a named path is, or `None`.

  A relative name is looked up from the workdir first and then anywhere, since
  an instruction often names the folder in one sentence and the file in another.
  """
  full = posixpath.normpath(posixpath.join(workdir, path))
  if full in files:
    return full
  if any(f.startswith(full.rstrip("/") + "/") for f in files):
    return full
  if path.startswith("/"):
    return None
  tail = "/" + posixpath.normpath(path)
  return next((f for f in files if f.endswith(tail)), None)


def newest(path: str, workdir: str, files: Listing) -> str | None:
  """Like `locate`, but picks the latest of several files with that name."""
  full = posixpath.normpath(posixpath.join(workdir, path))
  tail = "/" + posixpath.normpath(path)
  hits = [f for f in files if f == full or f.endswith(tail)]
  return max(hits, key=lambda f: (files[f][1], f == full), default=None)


def inspect(name: str, data: bytes, depth: int = 0) -> list[tuple[str, str]]:
  """Checks one file's content and returns `(kind, problem)` pairs.

  Args:
    name: File name; its extension says what the content should be.
    data: The file's bytes.
    depth: How many archives this file was unpacked from.

  Returns:
    What is wrong with it; empty if nothing is, or the format is not known.
  """
  ext = extension(name)
  if ext not in DOCUMENTS:
    return []
  if not data.strip():
    return [("empty", "is empty")]
  if ext in ("json", "ipynb"):
    try:
      json.loads(data.decode("utf-8-sig"))
    except (ValueError, RecursionError) as exc:
      return [("damaged", f"is not valid JSON ({str(exc)[:120]})")]
  elif ext == "pdf":
    if b"%PDF-" not in data[:1024] or b"%%EOF" not in data[-2048:]:
      return [("damaged", "is not a complete PDF")]
  elif ext == "ifc":
    if b"ISO-10303-21" not in data[:4096] or b"END-ISO-10303-21" not in data[-4096:]:
      return [("damaged", "is not a complete IFC file")]
    return _shapeless(data.decode("latin-1"))
  elif ext == "dxf":
    # A binary DXF has no such text.
    if not data.startswith(b"AutoCAD Binary DXF") and not re.search(
        rb"(?:^|\n)\s*0\s*\r?\n\s*EOF\s*$", data[-200:]
    ):
      return [("damaged", "is not a complete DXF, its EOF mark is missing")]
  elif ext in ("xml", "svg"):
    error = _xml_error(data)
    if error:
      return [("damaged", f"is not valid XML ({error})")]
  elif ext == "zip" or ext in OFFICE:
    return _archive(ext, data, depth)
  return []


def _fields(text: str) -> list[str]:
  """Splits the arguments of a STEP record at its outer commas."""
  fields, depth = [""], 0
  for token in _FIELD.findall(text):
    depth += (token == "(") - (token == ")")
    if token == "," and not depth:
      fields.append("")
    else:
      fields[-1] += token
  return [f.strip() for f in fields]


def step_records(text: str) -> Iterator[tuple[str, list[str]]]:
  """Yields the records of a STEP file such as IFC: the type and its fields."""
  for _, kind, body in _STEP.findall(text):
    yield kind.upper(), _fields(body) if body.strip() else []


def _shapeless(text: str) -> list[tuple[str, str]]:
  """Finds elements of an IFC model that have no geometry.

  An element made of parts has its shape in the parts. A model in which no
  element at all has a shape may be meant as a list, so that is left alone.
  """
  parents: set[str] = set()
  elements: dict[str, tuple[str, bool]] = {}
  for number, kind, body in _STEP.findall(text):
    kind = kind.upper()
    if kind in ("IFCRELAGGREGATES", "IFCRELNESTS"):
      fields = _fields(body)
      if len(fields) > 4:
        parents.add(fields[4].lstrip("#"))
    elif _SOLID.fullmatch(kind):
      fields = _fields(body)
      if len(fields) > 6:
        # GlobalId, OwnerHistory, Name, Description, ObjectType,
        # ObjectPlacement, Representation
        elements[number] = kind, fields[6] != "$"
  bare = [k for n, (k, shape) in elements.items() if not shape and n not in parents]
  if not bare:
    return []
  if len(bare) == len(elements) and "IFCSHAPEREPRESENTATION" not in text.upper():
    return []
  kinds = ", ".join(f"{n} {k}" for k, n in collections.Counter(bare).most_common(4))
  return [(
      "unreadable",
      f"has {len(bare)} of {len(elements)} elements without a shape ({kinds}):"
      " their Representation is empty, so nobody can see or measure them",
  )]


def _xml_error(data: bytes) -> str:
  """Returns why an XML text does not parse, or an empty string."""
  if len(data) > MAX_XML:
    return ""
  try:
    expat.ParserCreate().Parse(data, True)
  except expat.ExpatError as exc:
    return str(exc)[:120]
  except (ValueError, LookupError):
    pass  # an encoding this parser does not know; others may
  return ""


def _archive(ext: str, data: bytes, depth: int) -> list[tuple[str, str]]:
  """Checks a ZIP file, or an Office document, which is one inside."""
  try:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
      members = [m for m in archive.infolist() if not m.is_dir()]
      if any(m.file_size > MAX_MEMBER for m in members):
        return []  # too large to unpack here
      if sum(m.file_size for m in members) > 4 * MAX_MEMBER:
        return []
      if ext in OFFICE:
        if not {OFFICE[ext], "[Content_Types].xml"} <= set(archive.namelist()):
          return [("damaged", f"is not a {ext} document inside")]
        # An office program refuses the whole file for one broken part.
        part, fault = archive.testzip(), "is damaged"
        for name in archive.namelist():
          if not part and name.endswith((".xml", ".rels")):
            error = _xml_error(archive.read(name))
            if error:
              part, fault = name, f"is not valid XML ({error})"
        if not part:
          part, fault = _absent(archive), "is not in it, though another refers to it"
        if part:
          text = f"does not open: its part {part} {fault}; write it with a library"
          return [("damaged", text)]
        return _workbook(archive) if ext.startswith("xls") else []
      if not members:
        return [("empty", "is an archive with no files in it")]
      problems = []
      for member in members[:200]:
        content = archive.read(member)  # checks its CRC too
        if depth == 0:
          problems += [
              (kind, f"holds {member.filename}, which {text}")
              for kind, text in inspect(member.filename, content, depth + 1)
          ]
      return problems
  except extract.BROKEN as exc:
    return [("damaged", f"cannot be opened ({type(exc).__name__})")]


def _absent(archive: zipfile.ZipFile) -> str:
  """Names a part that an Office document refers to and does not hold, if any.

  Such as the sheet of a workbook. Some libraries open the rest without a word.
  """
  held = {name.lower() for name in archive.namelist()}
  for rels in archive.namelist():
    if not rels.endswith(".rels"):
      continue
    folder = posixpath.dirname(posixpath.dirname(rels))
    try:
      links = list(ElementTree.fromstring(archive.read(rels)))
    except (ElementTree.ParseError, LookupError, ValueError):
      continue  # too large to have been checked, or in a rare encoding
    for link in links:
      target = urllib.parse.unquote(link.get("Target", "").partition("#")[0])
      part = posixpath.normpath(posixpath.join("/", folder, target)).lstrip("/")
      inside = target and link.get("TargetMode") != "External"
      if inside and part.lower() not in held:
        return part
  return ""


def _workbook(archive: zipfile.ZipFile) -> list[tuple[str, str]]:
  """Finds cells that a reader sees as an error, or does not see at all.

  Libraries that write workbooks store a formula without its result. A program
  that only reads the file, as a grader may, then finds the cell blank.
  """
  errors = blank = 0
  for name in archive.namelist():
    if not re.fullmatch(r"xl/worksheets/[^/]+\.xml", name):
      continue
    sheet = archive.read(name).decode("utf-8", "replace")
    for cell in re.finditer(r"<c\b([^>]*[^/>])?>(.*?)</c>", sheet, re.S):
      attributes, content = cell[1] or "", cell[2]
      if re.search(r"\bt=[\"']e[\"']", attributes):
        errors += 1
      elif re.search(r"<f[\s>/]", content) and not re.search(
          r"<v>[^<]|<v [^>]*>[^<]|\bt=[\"']str[\"']", attributes + content
      ):
        blank += 1
  problems = []
  if errors:
    problems.append(
        ("unreadable", f"has {errors} cell(s) showing a spreadsheet error")
    )
  if blank:
    problems.append((
        "unreadable",
        f"has {blank} formula cell(s) with no stored result, which look blank"
        " to a program that does not recalculate; recalculate and save the"
        " workbook, for example with LibreOffice if it is installed",
    ))
  return problems


async def _model_check(option: str, data: bytes) -> tuple[int | None, list[str]]:
  """Has another process open building models, because a broken one can crash it.

  Returns:
    How it ended, or None if it took too long, and what it found.
  """
  program = pathlib.Path(__file__).resolve().parent / "model_check.py"
  pipe, nowhere = asyncio.subprocess.PIPE, asyncio.subprocess.DEVNULL
  process = await asyncio.create_subprocess_exec(
      sys.executable, str(program), option, stdin=pipe, stdout=pipe, stderr=nowhere
  )
  try:
    out, _ = await asyncio.wait_for(process.communicate(data), MODEL_SEC)
  except asyncio.TimeoutError:
    return None, []
  finally:
    if process.returncode is None:
      process.kill()
      await process.wait()
  try:
    return process.returncode, json.loads(out)
  except ValueError:
    return process.returncode, []  # such as without the library


async def model_faults(data: bytes) -> list[tuple[str, str]]:
  """Finds what keeps programs from reading a building model.

  A record with one value too few is easy to overlook in the file, and then no
  program can tell where a shape is or in which unit.
  """
  code, found = await _model_check("--faults", data)
  if code is not None and -code in CRASHES:
    return [("damaged", "makes a program that opens building models crash")]
  return [("damaged", text) for text in found]


async def model_bare(data: bytes) -> list[tuple[str, str]]:
  """Finds building models that hold hardly anything."""
  _, found = await _model_check("--bare", data)
  return [("bare", text) for text in found]


async def model_clashes(
    data: bytes, others: dict[str, bytes]
) -> list[tuple[str, str]]:
  """Finds services of a model that go through each other or through `others`."""
  if len(data) > MAX_COMPARED:
    return []
  given = {
      "model": base64.b64encode(data).decode(),
      "others": {name: base64.b64encode(d).decode() for name, d in others.items()},
  }
  _, found = await _model_check("--clashes", json.dumps(given).encode())
  return [("clash", text) for text in found]


def _parts(
    path: str, data: bytes, kinds: tuple[str, ...], most: int
) -> list[tuple[str, bytes]]:
  """Returns the files of some kinds in a file: itself, or those inside a package."""
  if extension(path) in kinds:
    return [("", data)]
  if extension(path) != "zip":
    return []
  try:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
      return [
          (m.filename, archive.read(m))
          for m in archive.infolist()
          if extension(m.filename) in kinds and m.file_size <= MAX_MEMBER
      ][:most]
  except extract.BROKEN:
    return []


def archived(
    path: str, data: bytes, kinds: tuple[str, ...]
) -> list[tuple[str, bytes]]:
  """Returns the files of some kinds inside a package, with their names."""
  return _parts(path, data, kinds, MAX_OPENED)


def _models(path: str, data: bytes) -> list[tuple[str, bytes]]:
  """Returns the building models in a file: itself, or those inside a package."""
  return _parts(path, data, ("ifc",), MAX_MODELS)


def _left_behind(
    path: str, data: bytes, changed: list[str], handed: Callable[[str], bool]
) -> str:
  """Names the agent's own modules that a program needs and that are not handed in."""
  own = {}
  for other in changed:
    folder, name = posixpath.split(other)
    if extension(name) == "py" and other != path and not handed(other):
      own[name[:-3]] = other
      own.setdefault(posixpath.basename(folder), other)  # a package
  lost = sorted({own[name] for name in proofread.imports(data) if name in own})
  if not lost:
    return ""
  return (
      f"imports from {', '.join(lost[:5])}, which the task does not ask for. If only"
      " the files that it names are kept, the program cannot start: put that code into"
      " the program itself"
  )


def _title(path: str) -> str:
  """Returns a file's name without its revision: `Loads_rev2.csv` and `loads-P1.csv`."""
  stem = posixpath.splitext(posixpath.basename(path))[0].lower()
  return " ".join(w for w in re.split(r"[\W_]+", stem) if not _REVISION.fullmatch(w))


async def _relaid(
    session: taskbridge.Session, name: str, data: bytes, before: Listing, now: Listing
) -> str:
  """Says what a file has lost of the layout of an older version in the task's files.

  Returns:
    Nothing if there is no older version, or if it has the layout of one of them.
  """
  title, base = _title(name), posixpath.basename(name).lower()
  olds = [
      path
      for path, stamp in sorted(before.items())
      if extension(path) == extension(name)
      and now.get(path) == stamp
      and 0 < stamp[0] <= proofread.MAX_BOOK
      and (posixpath.basename(path).lower() == base or (title and _title(path) == title))
  ]
  same = [p for p in olds if posixpath.basename(p).lower() == base]
  text = ""
  for path in (same or olds)[-MAX_VERSIONS:]:
    try:
      old = await session.read_file(path)
      lost = await asyncio.to_thread(proofread.relaid, name, data, old, not same)
    except taskbridge.Cancelled:
      raise
    except Exception:  # pylint: disable=broad-except
      continue  # not a file of that kind inside, which is reported elsewhere
    if not lost:
      return ""
    text = (
        f"seems to be a new version of {path}, but {lost}. If the task wants the layout"
        " or the structure kept, write these names letter for letter as they are there"
    )
  return text


def _likely(path: str, changed: list[str]) -> str:
  """Returns a new file whose name is nearly that of a missing one, or nothing."""
  def bare(name: str) -> str:
    stem = posixpath.splitext(posixpath.basename(name))[0]
    return re.sub(r"[\W_]", "", stem).lower()

  return next((p for p in sorted(changed) if bare(p) == bare(path)), "")


async def load(session: taskbridge.Session, path: str, size: int) -> bytes:
  """Reads a file of the task, in parts if one answer cannot hold it.

  Raises:
    taskbridge.TaskError: If it cannot be read.
  """
  if size <= MAX_BYTES:
    return await session.read_file(path)
  part = f"/tmp/.part-{uuid.uuid4().hex}."
  try:
    result = await session.exec(
        f"split -b {MAX_BYTES} -a 3 -- {shlex.quote(path)} {part} && ls {part}*",
        timeout_sec=120,
    )
    if result.get("exit_code") != 0:
      raise taskbridge.TaskError("a large file cannot be split")
    names = result["output"].split()
    data = b"".join([await session.read_file(name) for name in names])
  finally:
    await session.exec(f"rm -f {part}*", timeout_sec=30)
  if len(data) != size:
    raise taskbridge.TaskError("a large file changed while it was read")
  return data


async def _given(
    session: taskbridge.Session, before: Listing, now: Listing
) -> dict[str, bytes]:
  """Reads the building models that came with the task and are as they were."""
  found: dict[str, bytes] = {}
  for path, stamp in sorted(before.items()):
    if extension(path) != "ifc" or now.get(path) != stamp:
      continue
    if 0 < stamp[0] <= MAX_COMPARED and len(found) < MAX_MODELS:
      try:
        name = posixpath.basename(path)
        found[path if name in found else name] = await load(session, path, stamp[0])
      except taskbridge.TaskError:
        pass  # the comparison is without it
  return found


async def check(
    session: taskbridge.Session,
    named: list[str],
    watched: list[str],
    before: Listing,
    sources: proofread.Sources | None = None,
    clashes: bool = False,
    layout: bool = False,
    bare: bool = False,
) -> list[Finding]:
  """Compares the files now with the task's text and its files at the start.

  Args:
    session: Active task session.
    named: Paths from `named_paths`.
    watched: Folders from `roots`.
    before: The `snapshot` taken when the task began.
    sources: What the task's documents write, if the files are to be proofread.
    clashes: Whether to compare building models with those that came with the task.
    layout: Whether to compare tables and data with their older versions.
    bare: Whether to look for building models that hold hardly anything.

  Returns:
    Up to `MAX_FINDINGS` findings, the missing files first.
  """
  now = await snapshot(session, watched)
  changed = [path for path, stamp in now.items() if before.get(path) != stamp]
  places = {path: locate(path, session.workdir, now) for path in named}
  # Files the task names come first, then archives, which tend to be the package.
  order = sorted(
      changed,
      key=lambda p: (
          p not in places.values(), extension(p) != "zip", p.count("/"), p
      ),
  )
  # Working files may have blanks and names of their own. So only what is handed in
  # is proofread: files that the task names or wants in a folder it names, and
  # packages. If it names none, that can be any file.
  folders = [posixpath.normpath(p) for p in named if p[0] == "/" and not extension(p)]
  folders = [p for p in folders if not covered(session.workdir, [p])]
  anything = not (folders or outputs(named, watched, session.workdir, before))
  faults, packed, room = [], [], MAX_ROOM
  given: dict[str, bytes] | None = None  # the models that came with the task
  for path in [p for p in order if extension(p) in DOCUMENTS][:MAX_OPENED]:
    size = now[path][0]
    room -= size if size > MAX_BYTES else 0
    if not size:
      faults.append(Finding("empty", path, "is empty"))
    elif size <= MAX_BYTES or (size <= MAX_LARGE and room >= 0):
      try:
        data = await load(session, path, size)
      except taskbridge.TaskError:
        continue  # gone or locked in the meantime; nothing to report on
      # In a thread, because the connection has to stay alive meanwhile.
      found = await asyncio.to_thread(inspect, path, data)
      due = (
          anything
          or extension(path) == "zip"
          or path in places.values()
          or covered(path, folders)
      )
      whole = not any(kind in ("empty", "damaged") for kind, _ in found)
      if sources and due and (whole or extension(path) == "zip"):
        found += await asyncio.to_thread(proofread.inspect, path, data, sources)
        for name, model in _models(path, data):
          remark = f"holds {name}, which " if name else ""
          found += [(k, remark + text) for k, text in await model_faults(model)]
      if clashes and due and not any(kind in ("empty", "damaged") for kind, _ in found):
        for name, model in _models(path, data):
          if given is None:
            given = await _given(session, before, now)
          remark = f"holds {name}, which " if name else ""
          found += [
              (k, remark + text) for k, text in await model_clashes(model, given)
          ]
      if sources and due and whole and extension(path) == "py" and not anything:
        lost = _left_behind(
            path, data, changed,
            lambda p: p in places.values() or covered(p, folders),
        )
        found += [("alone", lost)] if lost else []
      if bare and due and not any(kind in ("empty", "damaged") for kind, _ in found):
        for name, model in _models(path, data):
          remark = f"holds {name}, which " if name else ""
          found += [(k, remark + text) for k, text in await model_bare(model)]
      if layout and due and not any(kind in ("empty", "damaged") for kind, _ in found):
        for name, part in _parts(path, data, proofread.LAID_OUT, MAX_OPENED):
          lost = await _relaid(session, name or path, part, before, now)
          if lost:
            found.append(("layout", (f"holds {name}, which " if name else "") + lost))
      faults += [Finding(k, path, t) for k, t in found]
      if extension(path) == "zip":
        packed += ["/" + name for name in members(data)]

  missing = []
  for path, place in places.items():
    absolute = posixpath.normpath(posixpath.join(session.workdir, path))
    if place or not covered(absolute, watched):
      continue  # there, or not watched, so its absence would mean nothing
    tail = "/" + posixpath.normpath(path)
    if not path.startswith("/") and any(p.endswith(tail) for p in packed):
      continue  # delivered inside a package
    if locate(path, session.workdir, before):
      text = "was there at the start and is gone"
    else:
      text = "is named in the task and does not exist"
      other = _likely(path, changed) if sources else ""
      if other:
        text += f"; there is {other}, so is its name right?"
    missing.append(Finding("missing", path, text))
  if not changed and not session.mcp_servers:
    # With MCP servers, the work may well be a record in an application.
    missing.insert(
        0, Finding("nothing", "", "no file was created or changed for this task")
    )
  return (missing + faults)[:MAX_FINDINGS]


def members(data: bytes) -> list[str]:
  """Returns the names of the files in a ZIP archive, or none if it is broken."""
  try:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
      return [m.filename for m in archive.infolist() if not m.is_dir()]
  except extract.BROKEN:
    return []


async def pack(
    session: taskbridge.Session,
    named: list[str],
    watched: list[str],
    before: Listing,
) -> list[str]:
  """Builds packages that the task names and the agent never made.

  The last resort, for when the agent has had its turns: its files are there and
  only the ZIP around them is missing. An archive that exists is left alone,
  whatever is in it. Members are the files the task names by a relative path, at
  the path it gives; if it names none, the new files beside the package.

  Args:
    session: Active task session.
    named: Paths from `named_paths`, without those the agent called unneeded.
    watched: Folders from `roots`.
    before: The `snapshot` taken when the task began.

  Returns:
    The packages written.
  """
  now = await snapshot(session, watched)
  changed = {p: s for p, s in now.items() if before.get(p) != s and s[0]}
  written = []
  for path in named:
    target = posixpath.normpath(posixpath.join(session.workdir, path))
    if (
        extension(path) != "zip"
        or not covered(target, watched)
        or locate(path, session.workdir, now)
    ):
      continue
    files = {}
    for name in named:
      if not name.startswith("/") and extension(name) != "zip":
        source = newest(name, session.workdir, changed)
        if source:
          files[posixpath.normpath(name)] = source
    folder = posixpath.dirname(target)
    # In the workdir itself, results cannot be told from working files.
    if not files and folder != posixpath.normpath(session.workdir):
      files = {
          posixpath.relpath(p, folder): p
          for p in changed
          if p.startswith(folder.rstrip("/") + "/")
          and extension(p) in DOCUMENTS
          and extension(p) != "zip"
      }
    files = {n: p for n, p in files.items() if not n.startswith("..")}
    if not files or sum(changed[p][0] for p in files.values()) > MAX_PACKED:
      continue
    if any(changed[p][0] > MAX_BYTES for p in files.values()):
      continue  # over what one read returns; half a package would mislead
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
      for name, source in sorted(files.items()):
        archive.writestr(name, await session.read_file(source))
    await session.write_file(target, out.getvalue())
    written.append(path)
  return written


def outputs(
    named: list[str], watched: list[str], workdir: str, before: Listing
) -> list[str]:
  """Returns the files a task names that were not there when it began."""
  return [
      path
      for path in named
      if extension(path) in DOCUMENTS
      and covered(posixpath.normpath(posixpath.join(workdir, path)), watched)
      and not locate(path, workdir, before)
  ]


async def installed(session: taskbridge.Session) -> str:
  """Lists the useful Python libraries and programs of the task container."""
  code = (
      "import importlib.util as u;"
      f"print('LIB',*[n for n in {LIBRARIES!r} if u.find_spec(n)])"
  )
  result = await session.exec(
      f"python3 -c {shlex.quote(code)} 2>/dev/null;"
      f" for p in {' '.join(PROGRAMS)}; do"
      ' command -v "$p" >/dev/null 2>&1 && echo "BIN $p"; done; true',
      timeout_sec=60,
  )
  libraries, programs = [], []
  for line in str(result.get("output") or "").splitlines():
    kind, *names = line.split() or [""]
    if kind == "LIB":
      libraries += names
    elif kind == "BIN":
      programs += names
  lines = []
  if libraries:
    lines.append(f"Python libraries (import names): {', '.join(libraries)}")
  if programs:
    lines.append(f"Programs: {', '.join(programs)}")
  return "\n".join(lines)


def describe(files: Listing, workdir: str) -> str:
  """Lists the files a task starts with, or its folders if there are many."""
  if len(files) <= MAX_MAPPED:
    return "\n".join(f"{p} ({files[p][0]:,} bytes)" for p in sorted(files))
  workdir = posixpath.normpath(workdir or "/")
  folders: dict[str, collections.Counter[str]] = {}
  for path in files:
    folder = posixpath.dirname(path)
    # Three levels below the workdir say where to look; more is noise.
    inside = posixpath.relpath(folder, workdir)
    if not inside.startswith(".."):
      folder = posixpath.normpath(
          posixpath.join(workdir, *inside.split("/")[:3])
      )
    folders.setdefault(folder, collections.Counter())[extension(path)] += 1
  lines = [
      f"{folder.rstrip('/')}/: "
      + ", ".join(f"{n} {ext or 'other'}" for ext, n in kinds.most_common(6))
      for folder, kinds in sorted(folders.items())
  ]
  more = len(lines) - MAX_MAPPED
  tail = [f"and {more} more folders"] if more > 0 else []
  return "\n".join(lines[:MAX_MAPPED] + tail)


class Copy(NamedTuple):
  """A copy of a deliverable, and how sound that was, as `_state` says it."""

  path: str
  state: int


def _opens(path: str, data: bytes) -> bool:
  """Whether programs can open a file, and what is inside it if it is a package."""
  ext = extension(path)
  parts = [(path, data)]
  if ext == "zip":
    parts = _parts(path, data, tuple(d for d in DOCUMENTS if d != ext), MAX_OPENED)
  return not any(
      proofread.closed(extension(name), part)
      for name, part in parts
      if len(part) <= proofread.MAX_OPEN
  )


async def _state(session: taskbridge.Session, path: str, size: int) -> int:
  """Returns 0 for a broken file, 1 for one that looks whole, 2 if it opens as well."""
  if not size:
    return 0
  if size > MAX_LARGE:
    return 2
  try:
    data = await load(session, path, size)
  except taskbridge.TaskError:
    return 0
  if await asyncio.to_thread(inspect, path, data):
    return 0
  return 2 if await asyncio.to_thread(_opens, path, data) else 1


async def keep(
    session: taskbridge.Session,
    named: list[str],
    watched: list[str],
    before: Listing,
    kept: dict[str, Copy] | None = None,
) -> dict[str, Copy]:
  """Copies the files that the task names, unless they are broken.

  Args:
    session: Active task session.
    named: Paths from `named_paths`.
    watched: Folders from `roots`.
    before: The `snapshot` taken when the task began.
    kept: Earlier copies. One of a sounder file is not replaced.

  Returns:
    The new copies, by the path of the file.
  """
  now = await snapshot(session, watched)
  copies: dict[str, Copy] = {}
  folder = f"/tmp/.keep-{uuid.uuid4().hex}"
  for name in named[:MAX_OPENED]:
    path = locate(name, session.workdir, now)
    if path not in now or path in copies or before.get(path) == now[path]:
      continue
    state = await _state(session, path, now[path][0])
    if state and (not kept or path not in kept or state >= kept[path].state):
      copies[path] = Copy(f"{folder}/{len(copies)}", state)
  if not copies:
    return {}
  steps = [f"mkdir -p {folder}"]
  steps += [f"cp -p {shlex.quote(p)} {c.path}" for p, c in copies.items()]
  result = await session.exec(" && ".join(steps), timeout_sec=120)
  return copies if result.get("exit_code") == 0 else {}


async def restore(
    session: taskbridge.Session,
    copies: dict[str, Copy],
    watched: list[str],
    was: Listing | None = None,
) -> list[str]:
  """Puts back each kept file that is now gone or broken, and returns those.

  With `was`, a listing from before, those that have changed since then instead.
  """
  if not copies:
    return []
  now = await snapshot(session, watched)
  back = []
  for path, copy in copies.items():
    if was is not None:
      if now.get(path) == was.get(path):
        continue
    elif path in now and await _state(session, path, now[path][0]) >= copy.state:
      continue  # changed, perhaps, but nothing shows that it got worse
    folder = shlex.quote(posixpath.dirname(path))
    result = await session.exec(
        f"mkdir -p {folder} && cp -p {copy.path} {shlex.quote(path)}",
        timeout_sec=120,
    )
    if result.get("exit_code") == 0:
      back.append(path)
  return back


def counts(findings: list[Finding]) -> dict[str, Any]:
  """Returns how many findings there are of each kind, for the log."""
  kinds = [f.kind for f in findings]
  return {kind: kinds.count(kind) for kind in sorted(set(kinds))}
