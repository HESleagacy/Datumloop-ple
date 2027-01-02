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

"""Finds routes for pipes, ducts and trays through the free space of a model.

  import sys; sys.path.insert(0, "/tmp/tools")
  from route import Space
  s = Space.of_ifc("hall.ifc")                # metres; walls are split around openings
  for b in s.boxes: print(b.name, b.cls, b.low, b.high)
  s.keep(0.10)                                # clearance to everything ...
  s.keep(0.15, lambda b: "Tray" in b.name)    # ... and to some; the last call that fits counts
  s.keep(None, lambda b: b.cls == "IfcSpace") # None: no obstacle at all
  s.add("No go", (x0, y0, z0), (x1, y1, z1), gap=0)        # a further obstacle
  s.within((x0, y0, z0), (x1, y1, z1))        # the whole section stays inside
  r = s.route("CHWS", start, end, size=0.3, least_run=0.6, price=310, bend=420)
  r.points, r.length, r.bends, r.cost         # None if there is no such route
  s.clearance(r)                              # (least gap, name of that object)
  s.faults(r)                                 # what breaks the rules given above
  found = s.route_all([dict(name="A", start=.., end=.., size=..), ...], apart=0.075,
                      seconds=60)             # several that stay apart, lowest cost

All runs are parallel to x, y or z. `size` is a diameter with insulation, or (width,
height) for a duct. Gaps are measured between boxes, along the axis with the largest
gap; the box of a run also reaches half a size beyond its ends. `near=[(low, high), ..]`
of a route names regions, such as the drop to a machine, where the limits of within() do
not hold for a run whose centreline stays in one of them. A route has the lowest cost on
a grid of lines along the obstacles, at their clearance. Turned objects count with the
box around them. `python3 route.py MODEL.ifc` lists the boxes. It needs numpy, and
ifcopenshell to read a model; without that, start with Space() and add() the boxes.
"""

from __future__ import annotations

import math
import random
import sys
import time

import numpy as np

TINY = 1e-6
MAX_PLACES = 1_500_000  # crossings of the grid; beyond that it gets coarser
MAX_RUNS = 24
MIN_SIZE = 1e-4  # metres; flatter things are no obstacles


class Box:
  """An object of the model, or a part of it."""

  def __init__(self, name, cls, low, high, gap=0.0):
    self.name, self.cls, self.gap = name, cls, gap
    self.low = tuple(float(min(a, b)) for a, b in zip(low, high))
    self.high = tuple(float(max(a, b)) for a, b in zip(low, high))

  def __repr__(self):
    return f"{self.cls} {self.name} {_show(self.low)} to {_show(self.high)}"


class Route:
  """A way from bend to bend."""

  def __init__(self, name, points, size, price=1.0, bend=0.0, least_run=0.0, near=()):
    self.name, self.points, self.size = name, [tuple(map(float, p)) for p in points], size
    self.least_run, self.near = least_run, near
    self.length = sum(math.dist(a, b) for a, b in self.runs())
    self.bends = max(len(self.points) - 2, 0)
    self.cost = self.length * price + self.bends * bend

  def runs(self):
    return list(zip(self.points, self.points[1:]))

  def boxes(self):
    """Returns the lower and the upper corner of the box of each run."""
    h = _half(self.size)
    return [
        (tuple(min(p, q) - e for p, q, e in zip(a, b, h)), tuple(max(p, q) + e for p, q, e in zip(a, b, h)))
        for a, b in self.runs()
    ]

  def __repr__(self):
    return f"{self.name}: {self.length:.3f} m, {self.bends} bends, cost {self.cost:.2f}, " + " > ".join(map(_show, self.points))


def _show(point):
  return "(" + ", ".join(f"{v:.3f}" for v in point) + ")"


def _half(size):
  """Half of a section along x, y and z. A duct may run along x or y: both get its width."""
  width, height = size if isinstance(size, (tuple, list)) else (size, size)
  return width / 2, width / 2, height / 2


def _gap(low, high, box):
  return max(max(a - d, c - b) for a, b, c, d in zip(low, high, box.low, box.high))


def _without(low, high, holes):
  """Splits a box into boxes that leave the holes free."""
  parts = [(low, high)]
  for hole_low, hole_high in holes:
    left = []
    for a, b in parts:
      if any(hl >= y - TINY or hh <= x + TINY for x, y, hl, hh in zip(a, b, hole_low, hole_high)):
        left.append((a, b))
        continue
      a, b = list(a), list(b)
      for k in range(3):
        if hole_low[k] > a[k] + TINY:
          left.append((tuple(a), tuple(hole_low[k] if n == k else b[n] for n in range(3))))
          a[k] = hole_low[k]
        if hole_high[k] < b[k] - TINY:
          left.append((tuple(hole_high[k] if n == k else a[n] for n in range(3)), tuple(b)))
          b[k] = hole_high[k]
    parts = left
  return parts


def _search(lines, ends, blocks, regions, least, price, bend):
  """Finds the cheapest way over the grid, one more run at a time.

  After n runs, `layers[n][k]` holds what it costs at least to be at each crossing with
  the last run along axis k. Two runs in a row never lie on one axis.
  """
  shape = tuple(map(len, lines))
  start, goal = (tuple(int(np.argmin(abs(l - p))) for l, p in zip(lines, end)) for end in ends)
  free = []  # for each axis: may one pass from a crossing to the next one
  for k in range(3):
    open_ = np.ones(tuple(n - (m == k) for m, n in enumerate(shape)), bool)
    for low, high in blocks:
      part = []
      for m, l in enumerate(lines):
        if m == k:
          part.append(slice(np.searchsorted(l[1:], low[m] + TINY, "right"), np.searchsorted(l[:-1], high[m] - TINY, "left")))
        else:
          part.append(slice(np.searchsorted(l, low[m] + TINY, "right"), np.searchsorted(l, high[m] - TINY, "left")))
      open_[tuple(part)] = False
    free.append(open_)
  rooms = [
      tuple(slice(np.searchsorted(l, a - TINY), np.searchsorted(l, b + TINY, "right")) for l, a, b in zip(lines, *r))
      for r in regions
  ]

  def sweep(before, k):
    """Returns the costs after one more run along axis k."""
    after = np.full(shape, np.inf)
    for room in rooms:
      cost, line = np.moveaxis(before[room], k, 0), lines[k][room[k]]
      if not cost.size or not np.isfinite(cost).any():
        continue
      cut = tuple(slice(r.start, max(r.start, r.stop - 1)) if m == k else r for m, r in enumerate(room))
      way, out = np.moveaxis(free[k][cut], k, 0), np.moveaxis(after[room], k, 0)
      for back in (False, True):
        c, w, o, l = (cost[::-1], way[::-1], out[::-1], -line[::-1]) if back else (cost, way, out, line)
        best, first, lows = np.full(c.shape[1:], np.inf), np.zeros(c.shape[1:], int), []
        for n, place in enumerate(l):
          if n:
            best, first = np.where(w[n - 1], best, np.inf), np.where(w[n - 1], first, n)
          best = np.minimum(best, c[n] - price * place)
          lows.append(best)
          at = min(int(np.searchsorted(l, place - least + TINY, "right")) - 1, n - 1)
          if at >= 0:
            np.minimum(o[n], np.where(first <= at, lows[at] + price * place, np.inf), out=o[n])
    return after

  def allowed(a, b, k):
    low, high = sorted((a[k], b[k]))
    if low == high or lines[k][high] - lines[k][low] < least - TINY:
      return False
    if not free[k][tuple(slice(low, high) if m == k else a[m] for m in range(3))].all():
      return False
    return any(all(r.start <= p[m] < r.stop for p in (a, b) for m, r in enumerate(room)) for room in rooms)

  first = np.full(shape, np.inf)
  first[start] = 0.0
  layers, best = [[first] * 3], (math.inf, 0, 0)
  for n in range(1, MAX_RUNS + 1):
    last, layer = layers[-1], []
    for k in range(3):
      i, j = (m for m in range(3) if m != k)
      layer.append(sweep((np.minimum(last[i], last[j]) + bend) if n > 1 else first, k))
    layers.append(layer)
    best = min([best] + [(float(layer[k][goal]), n, k) for k in range(3)])
    if min(float(l.min()) for l in layer) + bend >= best[0] - TINY or not any(np.isfinite(l).any() for l in layer):
      break
  cost, n, k = best
  if not math.isfinite(cost):
    return None
  points, here = [goal], goal
  while n:
    for m in range(shape[k]):
      there = tuple(m if q == k else here[q] for q in range(3))
      if not allowed(there, here, k):
        continue
      rest = cost - price * abs(lines[k][m] - lines[k][here[k]]) - (bend if n > 1 else 0)
      axis = next((q for q in range(3) if (q != k or n == 1) and abs(layers[n - 1][q][there] - rest) < 1e-6 * max(1.0, abs(cost))), None)
      if axis is not None:
        here, cost, n, k = there, rest, n - 1, axis
        points.append(here)
        break
    else:
      raise RuntimeError("the way back was lost")
  return [tuple(float(lines[q][p[q]]) for q in range(3)) for p in reversed(points)]


class Space:
  """The obstacles, the limits and the clearances."""

  def __init__(self):
    self.boxes, self.low, self.high = [], (-math.inf,) * 3, (math.inf,) * 3

  @classmethod
  def of_ifc(cls, path):
    import ifcopenshell
    import ifcopenshell.geom
    space, model = cls(), ifcopenshell.open(path)
    settings = ifcopenshell.geom.settings()
    settings.set("use-world-coords", True)
    settings.set("disable-opening-subtractions", True)

    def corners(element):
      try:
        shape = ifcopenshell.geom.create_shape(settings, element)  # its points live as long as it does
        points = tuple(shape.geometry.verts)
      except RuntimeError:
        return None
      axes = points[0::3], points[1::3], points[2::3]
      return (tuple(map(min, axes)), tuple(map(max, axes))) if points else None

    skipped = []
    for e in model.by_type("IfcProduct"):
      if not e.Representation or e.is_a("IfcFeatureElementSubtraction") or e.is_a("IfcAnnotation") or e.is_a("IfcGrid") or e.is_a("IfcSite"):
        continue
      around = corners(e)
      if not around:
        skipped.append(e.Name or e.GlobalId)
        continue
      holes = [corners(r.RelatedOpeningElement) for r in getattr(e, "HasOpenings", None) or ()]
      for low, high in _without(*around, [h for h in holes if h]):
        space.boxes.append(Box(e.Name or e.GlobalId, e.is_a(), low, high))
    if skipped and not space.boxes:
      raise ValueError("no object of the model has a shape that can be read")
    if skipped:
      print(f"route.py: no shape could be made for {len(skipped)} objects: {', '.join(skipped[:10])}", file=sys.stderr)
    return space

  def add(self, name, low, high, gap=0.0, cls="Added"):
    self.boxes.append(Box(name, cls, low, high, gap))

  def keep(self, gap, which=None):
    for box in self.boxes:
      if which is None or which(box):
        box.gap = gap

  def within(self, low, high):
    self.low, self.high = tuple(low), tuple(high)

  def clearance(self, route, which=None):
    """Returns the least gap to the objects with a clearance, or to those asked for."""
    wanted = [b for b in self.boxes if (which(b) if which else b.gap is not None)]
    return min(((_gap(low, high, b), b.name) for low, high in route.boxes() for b in wanted), default=(math.inf, ""))

  def faults(self, route, others=(), apart=0.0):
    """Says what is wrong with a route, also one that was made by hand."""
    found = []
    for n, ((a, b), (low, high)) in enumerate(zip(route.runs(), route.boxes()), 1):
      name, moved = f"{route.name} run {n}", [k for k in range(3) if abs(a[k] - b[k]) > TINY]
      if len(moved) != 1:
        found.append(f"{name}: not parallel to one axis")
      if math.dist(a, b) < route.least_run - TINY:
        found.append(f"{name}: only {math.dist(a, b):.3f} long")
      outside = any(x < y - TINY for x, y in zip(low, self.low)) or any(x > y + TINY for x, y in zip(high, self.high))
      if outside and not any(all(x - TINY <= v <= y + TINY for p in (a, b) for v, x, y in zip(p, *region)) for region in route.near):
        found.append(f"{name}: leaves the space")
      for box in self.boxes:
        if box.gap is not None and _gap(low, high, box) < box.gap - TINY:
          found.append(f"{name}: {_gap(low, high, box):.3f} from {box.name}, not {box.gap}")
      for other in others:
        if other is not route:
          gap = min(_gap(low, high, Box("", "", *o)) for o in other.boxes())
          if gap < apart - TINY:
            found.append(f"{name}: {gap:.3f} from {other.name}, not {apart}")
    for n, (p, q, r) in enumerate(zip(route.points, route.points[1:], route.points[2:]), 1):
      if sum((y - x) * (z - y) for x, y, z in zip(p, q, r)) < -TINY:
        found.append(f"{route.name} run {n + 1}: turns back")
    return found

  def route(self, name, start, end, size, least_run=0.0, price=1.0, bend=0.0, near=(), others=(), apart=0.0):
    """Returns the cheapest route on the grid, or None if there is none."""
    ends, half = (tuple(map(float, start)), tuple(map(float, end))), _half(size)
    blocks = [
        (tuple(a - h - b.gap for a, h in zip(b.low, half)), tuple(a + h + b.gap for a, h in zip(b.high, half)), b.name)
        for b in self.boxes
        if b.gap is not None and min(y - x for x, y in zip(b.low, b.high)) > MIN_SIZE
    ] + [
        (tuple(a - h - apart for a, h in zip(x, half)), tuple(a + h + apart for a, h in zip(y, half)), other.name)
        for other in others for x, y in other.boxes()
    ]
    limits = tuple(a + h for a, h in zip(self.low, half)), tuple(b - h for b, h in zip(self.high, half))
    regions = [limits] + [(tuple(map(float, a)), tuple(map(float, b))) for a, b in near]
    for what, p in zip(("start", "end"), ends):
      hit = [n for a, b, n in blocks if all(x + TINY < v < y - TINY for v, x, y in zip(p, a, b))]
      if hit or not any(all(x - TINY <= v <= y + TINY for v, x, y in zip(p, *r)) for r in regions):
        print(f"route.py: the {what} of {name} is " + (f"too close to {', '.join(hit[:3])}" if hit else "outside the limits"), file=sys.stderr)
        return None
    for offsets in (True, False):  # with lines for a shortest step aside from every obstacle
      lines = self._lines(ends, blocks, regions, least_run, offsets)
      if math.prod(map(len, lines)) <= MAX_PLACES:
        break
    points = _search(lines, ends, [b[:2] for b in blocks], regions, least_run, price, bend)
    return Route(name, points, size, price, bend, least_run, near) if points else None

  def _lines(self, ends, blocks, regions, least_run, offsets):
    lines = []
    for k in range(3):
      given = {p[k] + d for p in ends for d in (0, -least_run, least_run)}
      faces = {side[k] for block in blocks for side in block[:2]} | {side[k] for r in regions for side in r}
      given |= faces
      if offsets and least_run:
        given |= {v + d for v in faces for d in (-least_run, least_run)}
      low, high = min(r[0][k] for r in regions), max(r[1][k] for r in regions)
      line = []
      for v in sorted(v for v in given if math.isfinite(v) and low - TINY <= v <= high + TINY):
        if not line or v - line[-1] > TINY:
          line.append(v)
      lines.append(np.array(line))
    return lines

  def route_all(self, jobs, apart=0.0, seconds=60):
    """Routes several services that stay apart, in many orders, and keeps the cheapest.

    Returns:
      A dict of name to Route. Those that found no way are missing and named on stderr.
    """
    until, pick, tried = time.monotonic() + seconds, random.Random(1), 0
    alone = [self.route(**job) for job in jobs]
    usable = [n for n, r in enumerate(alone) if r]
    for n, route in enumerate(alone):
      if route is None:
        print(f"route.py: no way for {jobs[n]['name']}, even alone: look at its ends, the clearances and the limits", file=sys.stderr)
    stubs = {  # the ends of a service keep their place before it is routed
        n: [Route(jobs[n]["name"], [p, p], jobs[n]["size"]) for p in (jobs[n]["start"], jobs[n]["end"])] for n in usable
    }

    def fits(n, stub):
      (a, b), = stub.boxes()
      return all(_gap(c, d, Box("", "", a, b)) >= apart - TINY for own in stubs[n] for c, d in own.boxes())

    def mark(done):
      return len(usable) - len(done), sum(r.cost for r in done.values())

    def place(order, done):
      done = dict(done)
      for n in order:
        others = [r for m, r in done.items() if m != n]
        others += [stub for m in usable if m != n and m not in done for stub in stubs[m] if fits(n, stub)]
        route = self.route(**jobs[n], others=others, apart=apart)
        if route and (n not in done or route.cost < done[n].cost - TINY):
          done[n] = route
      return done

    least, best = sum(alone[n].cost for n in usable), {}
    first = sorted(usable, key=lambda n: -alone[n].cost)
    while True:
      if tried <= len(usable) + 1 or len(best) < len(usable) and tried % 2:
        order = [n for n in first if n not in best] + [n for n in first if n in best]
        if tried:
          pick.shuffle(order)
        done = place(order, {})
      else:  # take some away from the best solution and place them again
        order = pick.sample(usable, min(len(usable), pick.choice((2, 2, 3))))
        done = place(order, {n: r for n, r in best.items() if n not in order})
      tried += 1
      if time.monotonic() < until:
        done = place(pick.sample(list(done), len(done)), done)  # once more, now that all are known
      if mark(done) < mark(best) or len(done) == len(best) and mark(done)[1] <= mark(best)[1]:
        best = done
      if time.monotonic() > until or len(usable) < 2 or len(best) == len(usable) and mark(best)[1] <= least + TINY:
        break
    for n in usable:
      if n not in best:
        print(f"route.py: no way found for {jobs[n]['name']} beside the others", file=sys.stderr)
    print(
        f"route.py: {tried} arrangements tried, cost {mark(best)[1]:.2f}. Each on its own costs {least:.2f} together,"
        " a bound that nothing on this grid can beat; in between, a lower cost is not ruled out", file=sys.stderr)
    return {jobs[n]["name"]: best[n] for n in sorted(best)}


def main(argv):
  if len(argv) != 1:
    print(__doc__)
    return 0
  for box in Space.of_ifc(argv[0]).boxes:
    print(box)
  return 0


if __name__ == "__main__":
  sys.exit(main(sys.argv[1:]))
