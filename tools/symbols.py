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

r"""Lists the symbols that a vector PDF draws, so that nobody has to count by eye.

    python3 symbols.py DRAWING.pdf                 every page: which symbols, how many
    python3 symbols.py DRAWING.pdf PAGE            one page: also where each one is
    python3 symbols.py DRAWING.pdf PAGE X0 Y0 X1 Y1    only what lies in this area
    python3 symbols.py DRAWING.pdf --rooms PATTERN [TABLE.csv]
        counts per room on every page. PATTERN is a regular expression for the whole word
        that marks a room, such as '[1-3]\d\d'. TABLE.csv gets one row per symbol.

A symbol is a group of short lines, curves and areas that touch each other. Two are of
the same kind if one can be turned, mirrored or scaled onto the other. A kind has the
same name (K1, K2 ...) on all pages, so the legend tells what it means. The letter tells
apart what is drawn in another size, colour, line width or dash, as K1/a and K1/b. Two
symbols that touch each other, or a wall, can come out as a kind of their own.

The room of a symbol is the mark that is reached over the fewest and thinnest lines, then
over the shortest way; `walls` near 0 means that no line of the thickness of a wall lies
between, 1 or more that the symbol is not in the room of any mark. `label` holds the words
that have no other symbol nearer to them, `beside` all words close by.

It runs in the container of the task, with pymupdf or pdfplumber.
"""

import collections
import csv
import heapq
import math
import re
import sys

LARGE = 45.0  # points; longer parts are walls, borders and leaders
GAP = 0.6  # points between two parts of one symbol
NEAR = 0.07  # how much two symbols of one kind may differ, as a share of their size
LEAST = 2.5  # points; a smaller group is a dot, a dash or an arrow head
MAX_SHOWN = 400  # places listed for a page
LABELS = 3  # words named beside a symbol
LABEL_GAP = 22.0  # points from the edge of a symbol to a word beside it
ROW_GAP, WORD_GAP, ROW_WORDS = 150.0, 15.0, 8  # of the text that explains a symbol
CELLS = 250_000  # of the net laid over a page to find the rooms
WALL = 3000.0  # points of way that crossing a wall counts for
MAX_PARTS = 60_000  # of a page; beyond that it is a picture made of lines


def _bezier(p, steps=6):
  for n in range(steps + 1):
    t, u = n / steps, 1 - n / steps
    yield tuple(
        u**3 * p[0][k] + 3 * u * u * t * p[1][k] + 3 * u * t * t * p[2][k] + t**3 * p[3][k]
        for k in (0, 1)
    )


def _colour(value):
  if value is None:
    return "none"
  values = value if isinstance(value, (list, tuple)) else [value]
  return "/".join(f"{float(v):.1f}" for v in values)


def _mupdf(path):
  import pymupdf
  for page in pymupdf.open(path):
    parts = []
    turn = page.rotation_matrix
    for d in page.get_drawings():
      dash = d.get("dashes") or ""
      style = (
          _colour(d.get("color")) if d.get("color") else "none",
          _colour(d.get("fill")) if d.get("fill") else "none",
          round(d.get("width") or 0, 1),
          "dashed" if dash not in ("", "[] 0") else "",
      )
      for item in d["items"]:
        if item[0] == "l":
          points = [item[1], item[2]]
        elif item[0] == "c":
          points = [pymupdf.Point(p) for p in _bezier(item[1:5])]
        elif item[0] == "re":
          r = item[1]
          points = [r.tl, r.tr, r.br, r.bl, r.tl]
        else:
          q = item[1]
          points = [q.ul, q.ur, q.lr, q.ll, q.ul]
        parts.append((item[0], [tuple(p * turn) for p in points], style))
    words = [
        (*(pymupdf.Rect(w[:4]) * turn), w[4]) for w in page.get_text("words")
    ]
    yield page.rect.width, page.rect.height, parts, words


def _plumber(path):
  import pdfplumber
  with pdfplumber.open(path) as file:
    for page in file.pages:
      parts = []
      for kind, shapes in (("l", page.lines), ("re", page.rects), ("c", page.curves)):
        for s in shapes:
          style = (
              _colour(s.get("stroking_color")) if s.get("stroke") else "none",
              _colour(s.get("non_stroking_color")) if s.get("fill") else "none",
              round(float(s.get("linewidth") or 0), 1),
              "dashed" if (s.get("dash") or ([],))[0] else "",
          )
          points = [tuple(map(float, p)) for p in s["pts"]]
          if kind == "re":
            points.append(points[0])
          parts.append((kind, points, style))
      words = [(w["x0"], w["top"], w["x1"], w["bottom"], w["text"]) for w in page.extract_words()]
      yield float(page.width), float(page.height), parts, words


def pages(path):
  """Returns width, height, parts and words of each page."""
  try:
    return list(_mupdf(path))
  except ImportError:
    return list(_plumber(path))


def box(points):
  xs, ys = [p[0] for p in points], [p[1] for p in points]
  return min(xs), min(ys), max(xs), max(ys)


def _distance(p, a, b):
  dx, dy = b[0] - a[0], b[1] - a[1]
  size = dx * dx + dy * dy
  t = 0 if not size else max(0, min(1, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / size))
  return math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy)


def _cross(a, b, c, d):
  def side(p, q, r):
    return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
  return side(a, b, c) * side(a, b, d) < 0 and side(c, d, a) * side(c, d, b) < 0


def _meet(one, two):
  """Whether two polylines touch, cross, or lie inside each other if they are closed."""
  for a, b in zip(one, one[1:]):
    for c, d in zip(two, two[1:]):
      if _cross(a, b, c, d) or min(
          _distance(a, c, d), _distance(b, c, d), _distance(c, a, b), _distance(d, a, b)
      ) <= GAP:
        return True
  p, q = box(one), box(two)
  return _holds(p, q) or _holds(q, p)


def _holds(outer, inner):
  return (outer[0] <= inner[0] and outer[1] <= inner[1]
          and outer[2] >= inner[2] and outer[3] >= inner[3]
          and min(outer[2] - outer[0], outer[3] - outer[1]) > LEAST)


def groups(parts):
  """Returns the parts of each symbol: short ones that touch."""
  small = []
  for part in parts:
    b = box(part[1])
    if max(b[2] - b[0], b[3] - b[1]) <= LARGE:
      small.append((part, b))
  if len(small) > MAX_PARTS:
    return []
  parent = list(range(len(small)))

  def root(n):
    while parent[n] != n:
      parent[n] = parent[parent[n]]
      n = parent[n]
    return n

  cells = collections.defaultdict(list)
  for n, (part, b) in enumerate(small):
    near = set()
    for x in range(int((b[0] - GAP) // 20), int((b[2] + GAP) // 20) + 1):
      for y in range(int((b[1] - GAP) // 20), int((b[3] + GAP) // 20) + 1):
        near.update(cells[x, y])
        cells[x, y].append(n)
    for m in near:
      other, c = small[m]
      if root(n) != root(m) and not (
          b[0] > c[2] + GAP or c[0] > b[2] + GAP or b[1] > c[3] + GAP or c[1] > b[3] + GAP
      ) and _meet(part[1], other[1]):
        parent[root(n)] = root(m)
  found = collections.defaultdict(list)
  for n, (part, _) in enumerate(small):
    found[root(n)].append(part)
  return list(found.values())


def sign(group):
  """Describes a symbol in a way that turning and mirroring do not change."""
  samples, filled, length = [], 0, 0.0
  seen = set()
  for _, points, style in group:
    filled += style[1] != "none"
    for a, b in zip(points, points[1:]):
      key = tuple(sorted(((round(a[0], 1), round(a[1], 1)), (round(b[0], 1), round(b[1], 1)))))
      if key in seen:  # drawn twice, as an outline and as an area
        continue
      seen.add(key)
      size = math.dist(a, b)
      length += size
      steps = max(1, round(size / 0.5))
      samples += [
          (a[0] + (b[0] - a[0]) * (n + .5) / steps, a[1] + (b[1] - a[1]) * (n + .5) / steps, size / steps)
          for n in range(steps)
      ]
  if not length:
    return None
  cx = sum(x * w for x, _, w in samples) / length
  cy = sum(y * w for _, y, w in samples) / length
  far = sorted((math.hypot(x - cx, y - cy), w) for x, y, w in samples)
  marks, total = [], 0.0
  for d, w in far:  # how far from the middle each tenth of the line work lies
    total += w
    while len(marks) < 10 and total >= length * (len(marks) + 1) / 10 - 1e-6:
      marks.append(d)
  while len(marks) < 10:
    marks.append(far[-1][0])
  return length, marks, bool(filled), (cx, cy)


def alike(one, two):
  """Whether two symbols have one shape, whatever their sizes."""
  one_size, two_size = one[1][-1], two[1][-1]
  slack = max(NEAR, 0.25 / min(one_size, two_size))
  lengths = one[0] / one_size, two[0] / two_size
  return (
      one[2] == two[2]
      and abs(lengths[0] - lengths[1]) <= slack * max(lengths)
      and all(abs(a / one_size - b / two_size) <= slack for a, b in zip(one[1], two[1]))
  )


def row(b, words):
  """Returns the words right of a box on the same line, as a legend has them."""
  middle = (b[1] + b[3]) / 2
  right = [
      w for w in words
      if b[2] - 1 <= w[0] <= b[2] + ROW_GAP and w[1] < b[3] and w[3] > b[1]
  ]
  if not right:
    return ""
  first = min(right, key=lambda w: abs((w[1] + w[3]) / 2 - middle))
  level = (first[1] + first[3]) / 2
  right = sorted(w for w in words if w[0] >= b[2] - 1 and w[1] <= level <= w[3])
  texts, end = [], b[2] + ROW_GAP
  for x0, _, x1, _, text in right:
    if x0 > end or len(texts) == ROW_WORDS:
      break
    texts.append(text)
    end = x1 + (ROW_GAP if len(texts) < 2 else WORD_GAP)
  return " ".join(texts)


def beside(b, words):
  """Returns the words in and around a box, the nearest first."""
  near = []
  for x0, y0, x1, y1, text in words:
    gap = math.hypot(max(b[0] - x1, x0 - b[2], 0), max(b[1] - y1, y0 - b[3], 0))
    if gap <= LABEL_GAP:
      near.append((gap, text))
  return [(round(gap), text) for gap, text in sorted(near)[:LABELS]]


def _walls(parts, width, height):
  """Returns the long lines of a page with a weight: 1 for a wall, less for thinner ones."""
  lines, by_width = [], collections.Counter()

  def framing(a, b):  # the border of the sheet, often its thickest line
    return any(
        max(p[k] for p in (a, b)) < size * 0.05 or min(p[k] for p in (a, b)) > size * 0.95
        for k, size in ((0, width), (1, height))
    )

  for _, points, (stroke, _, thick, dash) in parts:
    if stroke == "none":
      continue
    for a, b in zip(points, points[1:]):
      if math.dist(a, b) > LARGE / 2:
        lines.append((a, b, thick, dash))
        if not framing(a, b):
          by_width[thick] += math.dist(a, b)
  total, above, wall = sum(by_width.values()), 0.0, 1.0
  for thick, length in sorted(by_width.items(), reverse=True):
    above, wall = above + length, thick or 0.1
    if above >= total * 0.2:  # a few thicker lines are something else
      break
  return [(a, b, min(1.0, ((w or 0.1) / wall) ** 2) * (0.1 if dash else 1)) for a, b, w, dash in lines]


def _rooms(found, marks, parts, width, height):
  """Gives each symbol the mark of a room that is easiest to reach from it."""
  if not marks:
    for s in found:
      s["room"], s["walls"] = "", None
    return
  step = max(1.5, math.sqrt(width * height / CELLS))
  across, down = int(width / step) + 2, int(height / step) + 2

  def cell(x, y):
    return min(max(int(y / step), 0), down - 1) * across + min(max(int(x / step), 0), across - 1)

  walls = [0.0] * (across * down)
  for a, b, weight in _walls(parts, width, height):
    steps = int(math.dist(a, b) / step * 3) + 1  # leaves no gap for a way over the sides
    for n in range(steps + 1):
      at = cell(a[0] + (b[0] - a[0]) * n / steps, a[1] + (b[1] - a[1]) * n / steps)
      walls[at] = max(walls[at], weight)
  cost, owner, queue = [math.inf] * len(walls), [None] * len(walls), []
  for n, (x0, y0, x1, y1, _) in enumerate(marks):
    at = cell((x0 + x1) / 2, (y0 + y1) / 2)
    cost[at], owner[at] = 0.0, n
    queue.append((0.0, at))
  heapq.heapify(queue)
  while queue:
    paid, at = heapq.heappop(queue)
    if paid > cost[at]:
      continue
    x = at % across
    for to, there in ((at - 1, x > 0), (at + 1, x < across - 1), (at - across, True), (at + across, True)):
      if there and 0 <= to < len(walls):
        # A line is paid for when it is entered, and only once if it is wider than a cell.
        new = paid + step + WALL * max(0.0, walls[to] - walls[at])
        if new < cost[to]:
          cost[to], owner[to] = new, owner[at]
          heapq.heappush(queue, (new, to))
  for s in found:
    at = cell(*s["middle"])
    s["room"], s["walls"] = marks[owner[at]][4], round(cost[at] / WALL, 2)


def find(path, rooms=None):
  """Returns the symbols of each page as dicts, and the page sizes.

  With a pattern for the marks of rooms, each symbol also gets `room` and `walls`.
  """
  kinds, styles, result, sizes = [], [], [], []
  for width, height, parts, words in pages(path):
    found = []
    for group in groups(parts):
      b = box([p for part in group for p in part[1]])
      signed = sign(group)
      if not signed or max(b[2] - b[0], b[3] - b[1]) < LEAST:
        continue
      kind = next((n for n, k in enumerate(kinds) if alike(k, signed)), None)
      if kind is None:
        kind = len(kinds)
        kinds.append(signed)
        styles.append([])
      look, size = tuple(sorted({part[2] for part in group})), signed[1][-1]
      style = next((
          n for n, (known, other) in enumerate(styles[kind])
          if known == look and abs(size - other) <= max(NEAR * other, 0.25)
      ), len(styles[kind]))
      if style == len(styles[kind]):
        styles[kind].append((look, size))
      found.append({
          "kind": kind, "style": style, "box": b, "look": look,
          "middle": ((b[0] + b[2]) / 2, (b[1] + b[3]) / 2),
          "beside": beside(b, words), "row": row(b, words),
      })
    result.append(found)
    for s in found:
      s["label"] = []
    for x0, y0, x1, y1, text in words:  # each word belongs to the nearest symbol only
      def gap(s, b=(x0, y0, x1, y1)):
        c = s["box"]
        return math.hypot(max(b[0] - c[2], c[0] - b[2], 0), max(b[1] - c[3], c[1] - b[3], 0))
      near = min((s for s in found if gap(s) <= LABEL_GAP), key=gap, default=None)
      if near:
        near["label"].append(text)
    if rooms:
      marks = [w for w in words if re.fullmatch(rooms, w[4])]
      _rooms(found, marks, parts, width, height)
    sizes.append((width, height, len(parts)))
  for found in result:
    for s in found:
      several = len(styles[s["kind"]]) > 1
      s["name"] = f"K{s['kind'] + 1}" + (f"/{_letter(s['style'])}" if several else "")
  return result, sizes


def _letter(number):
  return chr(97 + number) if number < 26 else str(number)


def _look(look):
  texts = []
  for stroke, fill, width, dash in look[:3]:
    texts.append(
        (f"line {stroke} {width}" if stroke != "none" else "no line")
        + (f" {dash}" if dash else "") + (f" fill {fill}" if fill != "none" else "")
    )
  return " + ".join(texts) + (" ..." if len(look) > 3 else "")


def _place(s):
  words = ", ".join(f"'{text}' {gap}" for gap, text in s["beside"])
  return f"({s['middle'][0]:.0f}, {s['middle'][1]:.0f})" + (f" near {words}" if words else "")


def by_room(path, pattern, table=None):
  """Prints how many symbols of each kind every room has."""
  found, _ = find(path, pattern)
  if not any(s.get("room") for page in found for s in page):
    print(f"No word on the pages matches {pattern!r}, or nothing is drawn there.")
    return 1
  for n, page in enumerate(found, 1):
    counts = collections.defaultdict(collections.Counter)
    for s in page:
      if s["room"]:
        name = s["name"] + (f"[{' '.join(s['label'][:2])}]" if s["label"] and len(" ".join(s["label"][:2])) <= 8 else "")
        counts[s["room"] if s["walls"] < 0.9 else "in no room"][name] += 1
    if counts:
      print(f"\n== page {n}: kind[its own label] x number")
    for room, kinds in sorted(counts.items()):
      print(f"{room}: " + ", ".join(f"{k} x {c}" for k, c in sorted(kinds.items())))
  if table:
    with open(table, "w", newline="", encoding="utf-8") as file:
      out = csv.writer(file)
      out.writerow("page room walls kind x y width height label beside look".split())
      for n, page in enumerate(found, 1):
        for s in page:
          b = s["box"]
          out.writerow([
              n, s["room"], s["walls"], s["name"], *(round(v, 1) for v in s["middle"]), round(b[2] - b[0], 1), round(b[3] - b[1], 1),
              " ".join(s["label"]), " ".join(t for _, t in s["beside"]), _look(s["look"]),
          ])
    print(f"\nOne row per symbol is in {table}.")
  return 0


def main(argv):
  if len(argv) in (3, 4) and argv[1] == "--rooms":
    return by_room(argv[0], *argv[2:])
  if len(argv) not in (1, 2, 6):
    print(__doc__)
    return 0
  found, sizes = find(argv[0])
  only = int(argv[1]) if len(argv) > 1 else None
  if only is not None and not 1 <= only <= len(found):
    print(f"There are pages 1 to {len(found)}.")
    return 1
  print("Coordinates are points from the top left corner. A number after a word is its distance.")
  places = collections.defaultdict(set)
  for n, page in enumerate(found, 1):
    for s in page:
      places[s["kind"]].add(n)
  for n, page in enumerate(found, 1):
    if only not in (None, n):
      continue
    if len(argv) == 6:
      x0, y0, x1, y1 = map(float, argv[2:])
      page = [s for s in page if x0 <= s["middle"][0] <= x1 and y0 <= s["middle"][1] <= y1]
    width, height, parts = sizes[n - 1]
    print(f"\n== page {n}, {width:.0f} x {height:.0f}, {parts} drawn parts, {len(page)} symbols")
    if not parts:
      print("Nothing is drawn with lines here. It may be a scan: look at the picture.")
    by_name = collections.defaultdict(list)
    for s in page:
      by_name[s["name"]].append(s)
    shown = alone = 0
    for name, items in sorted(by_name.items(), key=lambda i: (-len(i[1]), i[0])):
      b, pages_ = items[0]["box"], places[items[0]["kind"]]
      if only is None and len(items) == 1 and len(pages_) == 1:
        alone += 1
        continue
      also = sorted(pages_ - {n})
      print(
          f"{name}: {len(items)} x, {b[2] - b[0]:.0f} x {b[3] - b[1]:.0f}, {_look(items[0]['look'])}"
          + (f", shape also on page {', '.join(map(str, also))}" if also else "")
      )
      if only is None:
        if len(items) <= 2:
          for s in items:
            print("    " + _place(s) + (f"; right of it: {s['row']}" if s["row"] else ""))
        continue
      for s in sorted(items, key=lambda s: (s["middle"][1], s["middle"][0])):
        shown += 1
        if shown <= MAX_SHOWN:
          print("    " + _place(s) + (
              f"; right of it: {s['row']}" if s["row"] and len(items) <= 2 else ""
          ))
    if alone:
      print(f"... and {alone} groups of lines that occur once. Ask for the page to see them.")
    if shown > MAX_SHOWN:
      print(f"... and {shown - MAX_SHOWN} more places. Ask for an area.")
  return 0


if __name__ == "__main__":
  sys.exit(main(sys.argv[1:]))
