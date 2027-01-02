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

"""Checks the geometry of a building model (IFC), which a text reader cannot.

A pipe that runs half a millimetre into a wall looks fine in the file and on a
picture. The task containers have no library that can tell, so this runs in the
serve container, for the `check_model` tool in guide.ts. It reports what it
measured. Whether an overlap or a touch is allowed is for the task to say.

    TASK_RELAY_URL=... python model_check.py PATH

For the gate it only says what keeps a program from reading the model at all:

    python model_check.py --faults < MODEL

And where its services go through something, such as the walls of a model that
came with the task:

    python model_check.py --clashes < {"model": BASE64, "others": {NAME: BASE64}}
"""

from __future__ import annotations

import base64
import collections
import json
import pathlib
import re
import sys
import tempfile
from typing import Any

import ifcopenshell
import ifcopenshell.geom
import ifcopenshell.util.unit
import ifcopenshell.validate
import numpy as np

import container

sys.path.append(str(pathlib.Path(__file__).resolve().parent.parent))  # taskbridge.py
import gate  # noqa: E402  pylint: disable=wrong-import-position

MAX_SHOWN = 25  # overlaps listed; the counts are always complete
MAX_ERRORS = 10
MAX_SHAPED = 6_000_000  # bytes; the shapes of a larger model can take gigabytes
ID = re.compile(r"[0-3][0-9A-Za-z_$]{21}")  # a GlobalId
# Relations whose ends are records and never texts, such as the name of a pipe.
LINKS = frozenset(
    f"IFCREL{kind}"
    for kind in (
        "AGGREGATES", "ASSIGNSTOGROUP", "ASSOCIATESMATERIAL", "CONNECTSELEMENTS",
        "CONNECTSPORTS", "CONTAINEDINSPATIALSTRUCTURE", "DEFINESBYPROPERTIES",
        "DEFINESBYTYPE", "FILLSELEMENT", "NESTS", "SERVICESBUILDINGS", "VOIDSELEMENT",
    )
)
CURVE_MM = 0.05  # how far a flat face may lie from the curve it stands for
CLASH_MM = 0.1  # a smaller overlap comes from rounded coordinates
# What a pipe or a duct does not go through without an opening
STRUCTURE = "IfcWall IfcSlab IfcBeam IfcColumn IfcFooting IfcPile IfcRoof".split()
MAX_CLASHES = 12  # of them shown to the agent at once
GRID = 10  # points along each side of the space where two solids may meet
NOISE_MM = 0.01  # overlaps smaller than this come from rounding


def load(data: bytes) -> Any:
  """Parses an IFC file, or raises ValueError."""
  if b"ISO-10303-21" not in data[:4096]:
    raise ValueError("not an IFC file in STEP format")
  with tempfile.NamedTemporaryFile(suffix=".ifc") as file:
    file.write(data)
    file.flush()
    try:
      return ifcopenshell.open(file.name)
    except Exception as exc:  # pylint: disable=broad-except
      raise ValueError(f"the model cannot be opened: {exc}") from None


def schema_errors(model: Any) -> list[str]:
  """Returns violations of the IFC schema and its rules, each kind once."""
  logger = ifcopenshell.validate.json_logger()
  ifcopenshell.validate.validate(model, logger, express_rules=True)
  kinds = collections.Counter(
      " ".join(str(s.get("message", s)).split())[:200]
      for s in logger.statements
  )
  return [f"{n} x {text}" for text, n in kinds.most_common()]


def bad_ids(model: Any) -> tuple[int, str]:
  """Returns how many elements lack an id, and says what is wrong with the ids.

  The library waits for ever when it computes the shape of an element without one,
  and takes two elements with the same one for the same.
  """
  ids = collections.Counter(str(e[0] or "") for e in model.by_type("IfcRoot"))
  wrong = sum(n for i, n in ids.items() if not ID.fullmatch(i))
  twice = sum(n > 1 for i, n in ids.items() if i)
  if not wrong and not twice:
    return 0, ""
  return ids[""], (
      f"has {wrong} GlobalId(s) that are missing or malformed, and {twice} that more"
      " than one element has. Give each element one of its own, 22 characters long, as"
      " `ifcopenshell.guid.new()` makes them"
  )


def unbuilt(model: Any) -> list[Any]:
  """Returns the elements whose shape is described but does not come out.

  Such as one with a profile that has no size: the library leaves it out without a
  word. This keeps no shape, unlike `solids`, and so takes far less memory.

  Raises:
    RuntimeError: If the library cannot read the model.
  """
  shapes = ifcopenshell.geom.iterator(ifcopenshell.geom.settings(), model, 1)
  built, more = set(), shapes.initialize()
  while more:
    shape = shapes.get()
    if len(shape.geometry.faces):
      built.add(shape.guid)
    more = shapes.next()
  return [
      e
      for e in model.by_type("IfcElement")
      if not e.is_a("IfcFeatureElementSubtraction")
      and e.GlobalId not in built
      and any(
          part.RepresentationIdentifier == "Body" and part.Items
          for part in (e.Representation.Representations if e.Representation else ())
      )
  ]


def faults(data: bytes) -> list[str]:
  """Says what keeps programs from reading a model. Its design is no matter here."""
  try:
    model = load(data)
  except ValueError as exc:
    return [str(exc)]
  schema = ifcopenshell.ifcopenshell_wrapper.schema_by_name(model.schema_identifier)
  wrong: collections.Counter[str] = collections.Counter()
  for kind, fields in gate.step_records(data.decode("latin-1")):
    try:
      due = schema.declaration_by_name(kind).as_entity().attribute_count()
    except (RuntimeError, AttributeError):
      wrong[f"{kind}, which {model.schema_identifier} does not know"] += 1
      continue
    if len(fields) != due:
      wrong[f"{kind} with {len(fields)} values instead of {due}"] += 1
    elif kind.upper() in LINKS and any("'" in field for field in fields[4:]):
      wrong[f"{kind} with a text where it has to point to an element"] += 1
  found = []
  if wrong:
    some = "; ".join(f"{n} x {text}" for text, n in wrong.most_common(5))
    found.append(
        f"has {sum(wrong.values())} damaged record(s): {some}. Other programs cannot"
        " read those. Write the model with a library, or give every attribute, `$` for"
        " an empty one"
    )
  elif bad_ids(model)[1]:
    found.append(bad_ids(model)[1])
  if not model.by_type("IfcProject"):
    found.append("has no IfcProject, so programs find neither its units nor its parts")
  else:
    try:
      ifcopenshell.util.unit.calculate_unit_scale(model)
    except Exception as exc:  # pylint: disable=broad-except
      found.append(f"does not say its unit of length readably ({type(exc).__name__})")
  if not found and len(data) <= MAX_SHAPED:
    try:
      lost = unbuilt(model)
    except Exception as exc:  # pylint: disable=broad-except
      found.append(f"has shapes that cannot be computed ({str(exc)[:120]})")
      lost = []
    if lost:
      some = ", ".join(f"{e.is_a()} '{e.Name or e.GlobalId}'" for e in lost[:3])
      found.append(
          f"has {len(lost)} element(s) whose shape cannot be built from what the file"
          f" says, such as {some}: a size, a direction or a profile may be missing"
      )
  return found


class Solid:
  """The triangles of one element, in metres.

  Attributes:
    points: Its corners.
    low, high: Its bounding box.
    normals, edges: Directions of its faces and of its real edges; both `None`
      if it is not convex, such as a wall with an opening or a bend.
  """

  def __init__(self, points: np.ndarray, faces: np.ndarray):
    self.points, self.triangles = points, points[faces]
    self.low, self.high = points.min(axis=0), points.max(axis=0)
    self.normals = self.edges = None
    a, b, c = (points[faces[:, i]] for i in range(3))
    normals = np.cross(b - a, c - a)
    size = np.linalg.norm(normals, axis=1)
    real = size > 1e-14
    if not real.any():
      return
    faces, a = faces[real], a[real]
    normals = normals[real] / size[real, None]
    # In a convex solid, no corner lies in front of any face.
    levels = np.einsum("ij,ij->i", normals, a)
    if (normals @ points.T - levels[:, None]).max() > NOISE_MM / 1000:
      return
    sides: dict[tuple[bytes, bytes], list[int]] = {}
    for n, face in enumerate(faces):
      for i, j in ((0, 1), (1, 2), (2, 0)):
        ends = sorted(np.round(points[face[k]], 7).tobytes() for k in (i, j))
        sides.setdefault((ends[0], ends[1]), []).append(n)
    edges = []
    for ends, around in sides.items():
      if len(around) == 2 and normals[around[0]] @ normals[around[1]] > 1 - 1e-9:
        continue  # a line across a flat face
      line = np.frombuffer(ends[1]) - np.frombuffer(ends[0])
      if np.linalg.norm(line) > 1e-9:
        edges.append(line / np.linalg.norm(line))
    self.normals, self.edges = _directions(normals), _directions(np.array(edges))


def bare(data: bytes) -> list[str]:
  """Says what a building model lacks that nearly every one has."""
  model = load(data)
  parts = [
      e
      for e in model.by_type("IfcElement")
      if not e.is_a("IfcFeatureElementSubtraction") and not e.is_a("IfcVirtualElement")
  ]
  shaped = [e for e in parts if e.Representation or e.IsDecomposedBy]
  storeys, found = model.by_type("IfcBuildingStorey"), []
  if not shaped:
    others = [e.is_a() for e in model.by_type("IfcProduct") if e.Representation]
    drawn = (
        f"; what has a shape is only {', '.join(sorted(set(others))[:4])}"
        if others
        else ", and nothing else has one"
    )
    found.append(
        f"has {len(parts)} building elements, none with a shape{drawn}. A program that"
        " looks for walls, slabs, equipment or the like finds nothing. Model each thing"
        " that the task and its documents name as an element of the right class, with"
        " its body, its name and its storey"
    )
  def holds(storey: Any) -> bool:
    inside = [e for r in storey.ContainsElements or () for e in r.RelatedElements]
    below = [e for r in storey.IsDecomposedBy or () for e in r.RelatedObjects]
    placed = [e for r in getattr(storey, "ReferencesElements", ()) or () for e in r.RelatedElements]
    return bool(inside or below or placed)

  empty = [s for s in storeys if not holds(s)]
  if len(empty) > 1 and len(empty) * 2 > len(storeys):
    some = ", ".join(f"'{s.Name or s.GlobalId}'" for s in empty[:3])
    found.append(
        f"has {len(storeys)} storeys, and {len(empty)} of them hold nothing, such as"
        f" {some}. Put into each storey the elements and spaces that belong there"
    )
  return found


def _directions(vectors: np.ndarray) -> np.ndarray:
  """Drops parallel vectors."""
  first = np.argmax(np.abs(vectors) > 1e-7, axis=1)
  signs = np.sign(vectors[np.arange(len(vectors)), first])
  signs[signs == 0] = 1
  return np.unique(np.round(vectors * signs[:, None], 7), axis=0)


def depth(a: Solid, b: Solid) -> float:
  """Returns how far two convex solids overlap in mm; below 0, their gap.

  Two convex solids are apart if and only if they are apart along a face normal
  of one of them, or along the cross product of an edge of each. The smallest
  overlap over those directions is how far one has to move. Unlike a test for
  crossing surfaces, this also sees solids whose faces lie in one plane.
  """
  crossed = np.cross(a.edges[:, None], b.edges[None]).reshape(-1, 3)
  size = np.linalg.norm(crossed, axis=1)
  crossed = crossed[size > 1e-6] / size[size > 1e-6, None]
  least = np.inf
  for axes in (a.normals, b.normals, crossed):
    for start in range(0, len(axes), 2000):
      on_a = axes[start : start + 2000] @ a.points.T
      on_b = axes[start : start + 2000] @ b.points.T
      overlap = np.minimum(
          on_a.max(axis=1) - on_b.min(axis=1),
          on_b.max(axis=1) - on_a.min(axis=1),
      )
      least = min(least, float(overlap.min()))
      if least * 1000 < -NOISE_MM:
        return least * 1000
  return least * 1000


def _inside(solid: Solid, points: np.ndarray) -> np.ndarray:
  """Tells which points lie in a solid of any shape, by its winding number."""
  a, b, c = (solid.triangles[None, :, i] - points[:, None] for i in range(3))
  la, lb, lc = (np.linalg.norm(v, axis=2) for v in (a, b, c))
  above = np.einsum("ijk,ijk->ij", a, np.cross(b, c))
  below = (
      la * lb * lc
      + np.einsum("ijk,ijk->ij", a, b) * lc
      + np.einsum("ijk,ijk->ij", b, c) * la
      + np.einsum("ijk,ijk->ij", c, a) * lb
  )
  turns = 2 * np.arctan2(above, below).sum(axis=1) / (4 * np.pi)
  return np.abs(turns) > 0.5


def share_space(a: Solid, b: Solid) -> bool:
  """Whether a point of a grid in the space both could fill is inside both."""
  low, high = np.maximum(a.low, b.low), np.minimum(a.high, b.high)
  if (high - low).min() * 1000 <= NOISE_MM:
    return False
  steps = (np.arange(GRID) + 0.5) / GRID
  grid = np.stack(np.meshgrid(steps, steps, steps), axis=-1).reshape(-1, 3)
  # A few at a time: a curved solid has thousands of triangles.
  for part in np.array_split(low + grid * (high - low), GRID):
    part = part[_inside(a, part)]
    if len(part) and _inside(b, part).any():
      return True
  return False


def solids(model: Any) -> tuple[Any, dict[str, Solid]]:
  """Builds the library's search tree, and the solid of each element by its id."""
  settings = ifcopenshell.geom.settings()
  settings.set("use-world-coords", True)
  # Curves become flat faces, which must stay close to them to measure a pipe.
  settings.set("mesher-linear-deflection", CURVE_MM / 1000)
  tree, found = ifcopenshell.geom.tree(), {}
  shapes = ifcopenshell.geom.iterator(settings, model, 2)
  if shapes.initialize():
    while True:
      shape = shapes.get()
      points = np.array(shape.geometry.verts, dtype=float).reshape(-1, 3)
      faces = np.array(shape.geometry.faces, dtype=int).reshape(-1, 3)
      if len(faces):
        tree.add_element(shape)
        found[shape.guid] = Solid(points, faces)
      if not shapes.next():
        break
  return tree, found


def joined(model: Any) -> set[frozenset[str]]:
  """Returns pairs that the model itself says are connected."""
  pairs = set()
  owner = {}
  for rel in model.by_type("IfcRelConnectsPortToElement"):
    owner[rel.RelatingPort] = rel.RelatedElement
  for rel in model.by_type("IfcRelNests"):
    for part in rel.RelatedObjects:
      if part.is_a("IfcPort"):
        owner[part] = rel.RelatingObject
  for rel in model.by_type("IfcRelConnectsPorts"):
    a, b = owner.get(rel.RelatingPort), owner.get(rel.RelatedPort)
    if a and b:
      pairs.add(frozenset((a.GlobalId, b.GlobalId)))
  for rel in model.by_type("IfcRelConnectsElements"):
    pairs.add(
        frozenset((rel.RelatingElement.GlobalId, rel.RelatedElement.GlobalId))
    )
  return pairs


def compare(
    tree: Any, shapes: dict[str, Solid], first: list[Any], solid: list[Any]
) -> tuple[dict[frozenset[str], float], set[frozenset[str]], set[frozenset[str]]]:
  """Compares each element of `first` with all of `solid`.

  Returns:
    The pairs that overlap with their depth in mm, those that touch, and those
    that overlap by an amount that cannot be measured.
  """
  overlaps: dict[frozenset[str], float] = {}
  touching, complex_pairs = set(), set()
  ids = [e.GlobalId for e in solid]
  if len(ids) < 2:
    return overlaps, touching, complex_pairs
  low = np.array([shapes[i].low for i in ids])
  high = np.array([shapes[i].high for i in ids])
  slack = NOISE_MM / 1000
  for element in first:
    one = shapes[element.GlobalId]
    near = (low <= one.high + slack) & (high >= one.low - slack)
    for n in np.flatnonzero(near.all(axis=1)):
      pair, other = frozenset((element.GlobalId, ids[n])), shapes[ids[n]]
      if len(pair) < 2 or pair in overlaps or pair in touching:
        continue
      if one.normals is None or other.normals is None:
        complex_pairs.add(pair)
        continue
      size = depth(one, other)
      if size > NOISE_MM:
        overlaps[pair] = size
      elif size >= -NOISE_MM:
        touching.add(pair)
  if not complex_pairs:
    return overlaps, touching, set()

  # The library handles any shape, but it looks for crossing surfaces, and so
  # misses overlaps with faces in one plane. The grid finds those.
  def pairs(clashes: Any) -> dict[frozenset[str], float]:
    found: dict[frozenset[str], float] = {}
    for clash in clashes:
      pair = frozenset((clash.a.get_argument(0), clash.b.get_argument(0)))
      if pair in complex_pairs:
        found[pair] = max(found.get(pair, 0.0), clash.distance * 1000)
    return found

  crossing = pairs(
      tree.clash_intersection_many(first, solid, tolerance=0, check_all=True)
  )
  crossing = {k: v for k, v in crossing.items() if v > NOISE_MM}
  contact = pairs(tree.clash_collision_many(first, solid, allow_touching=True))
  unsure = {
      pair
      for pair in complex_pairs - set(crossing)
      if share_space(*(shapes[i] for i in pair))
  }
  touching |= set(contact) - set(crossing) - unsure
  return {**overlaps, **crossing}, touching, unsure


def report(data: bytes) -> str:
  """Describes schema errors, missing shapes, overlaps and touching parts."""
  model = load(data)
  elements = [
      e
      for e in model.by_type("IfcElement")
      if not e.is_a("IfcFeatureElementSubtraction")
  ]
  nameless, mixed = bad_ids(model)
  if nameless:
    raise ValueError(f"the model {mixed}. Its shapes can only be computed then")
  try:
    tree, shapes = solids(model)
  except RuntimeError as exc:
    # That is a damaged model, and the reason is what the engineer needs to know.
    reasons = [*faults(data), *schema_errors(model)[:MAX_ERRORS]]
    raise ValueError(
        f"its shapes cannot be computed ({str(exc)[:120]}). What is wrong in it:\n"
        + "\n".join(f"- {reason}" for reason in reasons)
    ) from None
  solid = [e for e in elements if e.GlobalId in shapes]
  services = [e for e in solid if e.is_a("IfcDistributionElement")]
  # Walls and slabs overlap where they join. Services should not overlap.
  first = services or solid
  links = joined(model)
  overlaps, touching, unsure = compare(tree, shapes, first, solid)

  def label(ids: frozenset[str]) -> str:
    parts = [model.by_guid(i) for i in sorted(ids)]
    text = " and ".join(
        f"{p.is_a()} '{p.Name or p.GlobalId}'" for p in parts
    )
    return text + (" (connected in the model)" if ids in links else "")

  loose = {k for k in touching if k not in links}
  errors = schema_errors(model)
  empty = [e for e in elements if e.GlobalId not in shapes]

  lines = [
      f"{model.schema} model, {len(elements)} elements, {len(solid)} with a"
      f" shape, {len(services)} of them building services.",
      f"Schema: {len(errors)} kind(s) of error." if errors else "Schema: valid.",
  ]
  lines += [f"  {e}" for e in errors[:MAX_ERRORS]]
  if mixed:
    lines.append(f"Ids: it {mixed}. Until then the numbers below can be wrong.")
  if empty:
    names = ", ".join(f"{e.is_a()} '{e.Name}'" for e in empty[:5])
    lines.append(f"No shape: {len(empty)} element(s), such as {names}.")
  scope = "services against everything" if services else "all elements"
  lines.append(f"Overlapping pairs ({scope}): {len(overlaps) + len(unsure)}.")
  for ids, size in sorted(overlaps.items(), key=lambda x: -x[1])[:MAX_SHOWN]:
    lines.append(f"  {size:.2f} mm: {label(ids)}")
  lines += [
      f"  depth not measured: {label(ids)}"
      for ids in sorted(unsure, key=sorted)[:MAX_SHOWN]
  ]
  lines.append(
      f"Touching without overlap: {len(touching)}, of which {len(loose)} are not"
      " connected in the model."
  )
  lines += [f"  {label(ids)}" for ids in sorted(loose, key=sorted)[:10]]
  return "\n".join(lines)


def systems(model: Any) -> dict[str, set[str]]:
  """Returns the systems each element belongs to, by its id."""
  found: dict[str, set[str]] = {}
  for rel in model.by_type("IfcRelAssignsToGroup"):
    if rel.RelatingGroup and rel.RelatingGroup.is_a("IfcSystem"):
      for part in rel.RelatedObjects or ():
        if isinstance(part, str):
          continue  # an id where the element itself belongs
        found.setdefault(part.GlobalId, set()).add(rel.RelatingGroup.GlobalId)
  return found


def overlap(a: Solid, b: Solid) -> float:
  """Returns the overlap of two solids in mm, 0 for none, infinity if unknown."""
  slack = CLASH_MM / 1000
  if (np.minimum(a.high, b.high) - np.maximum(a.low, b.low)).min() <= slack:
    return 0
  if a.normals is not None and b.normals is not None:
    size = depth(a, b)
    return size if size > CLASH_MM else 0
  return np.inf if share_space(a, b) else 0


def clashes(data: bytes, others: dict[str, bytes]) -> list[str]:
  """Says where new services of a model overlap something else.

  That is an element of the models that came with the task, or a service of
  another system. Parts of one system meet at bends, and walls meet at corners, so
  these are left out. If the model is a changed version of one that came with the
  task, it is compared with itself, because a wall may have got an opening. A model
  with a structure of its own is compared with that, and only its pipes, ducts and
  other runs: a socket belongs in a wall.

  Args:
    data: The delivered model.
    others: The models that came with the task, by their names.
  """
  def physical(model: Any) -> list[Any]:
    return [
        e
        for e in model.by_type("IfcElement")
        if not e.is_a("IfcFeatureElementSubtraction")
        and not e.is_a("IfcVirtualElement")
    ]

  model = load(data)
  services = [e for e in physical(model) if e.is_a("IfcDistributionElement")]
  if not services or bad_ids(model)[1]:
    return []
  own = solids(model)[1]
  ids = {e.GlobalId for e in physical(model)}
  around: list[tuple[str, Solid]] = []
  known: dict[str, Solid] = {}
  for name, content in others.items():
    other = load(content)
    if bad_ids(other)[1]:
      continue
    parts, shapes = physical(other), solids(other)[1]
    if ids & {e.GlobalId for e in parts}:
      known.update(shapes)
      continue
    around += [
        (f"{e.is_a()} '{e.Name or e.GlobalId}' of {name}", shapes[e.GlobalId])
        for e in parts
        if e.GlobalId in shapes
    ]

  def same(guid: str) -> bool:
    old, new = known.get(guid), own[guid]
    return old is not None and all(
        np.abs(x - y).max() * 1000 <= CLASH_MM
        for x, y in ((old.low, new.low), (old.high, new.high))
    )

  first = [e for e in services if e.GlobalId in own and not same(e.GlobalId)]
  built = []
  if not known:
    built = [
        (f"{e.is_a()} '{e.Name or e.GlobalId}'", own[e.GlobalId])
        for e in physical(model)
        if e.GlobalId in own and any(e.is_a(kind) for kind in STRUCTURE)
    ]
  if known:
    around += [
        (f"{e.is_a()} '{e.Name or e.GlobalId}'", own[e.GlobalId])
        for e in physical(model)
        if e.GlobalId in own and not e.is_a("IfcDistributionElement")
    ]
  member, links = systems(model), joined(model)
  found, seen = [], set()
  for one in first:
    shape, label = own[one.GlobalId], f"{one.is_a()} '{one.Name or one.GlobalId}'"
    near = around + (built if one.is_a("IfcFlowSegment") or one.is_a("IfcFlowFitting") else [])
    found += [(overlap(shape, other), f"{label} and {name}") for name, other in near]
    for two in services:
      pair = frozenset((one.GlobalId, two.GlobalId))
      if two.GlobalId not in own or len(pair) < 2 or pair in seen or pair in links:
        continue
      seen.add(pair)
      groups = [member.get(e.GlobalId, set()) for e in (one, two)]
      if all(groups) and not groups[0] & groups[1]:
        size = overlap(shape, own[two.GlobalId])
        found.append((size, f"{label} and {two.is_a()} '{two.Name or two.GlobalId}'"))
  found = sorted((f for f in found if f[0]), key=lambda f: -f[0])
  if not found:
    return []
  shown = "".join(
      f"\n  - {text}"
      + (f": {size:.0f} mm deep" if 1 <= size < np.inf else "")
      + (f": {size:.1f} mm deep" if size < 1 else "")
      for size, text in found[:MAX_CLASHES]
  )
  more = len(found) - MAX_CLASHES
  return [
      f"has {len(found)} overlap(s), measured between its solids: pipes, ducts or"
      f" other services that go through something.{shown}"
      + (f"\n  - and {more} more" if more > 0 else "")
      + "\n  Unless the task allows them, move the services themselves, and correct"
      " every number and statement that rests on their old place. The clearances that"
      " the task asks for are not measured here: let a script read both models and"
      " measure them."
  ]


if __name__ == "__main__":
  if sys.argv[1] == "--clashes":
    container.expendable()
    given = json.load(sys.stdin)
    print(json.dumps(clashes(
        base64.b64decode(given["model"]),
        {name: base64.b64decode(data) for name, data in given["others"].items()},
    )))
    sys.exit()
  if sys.argv[1] == "--bare":
    container.expendable()
    print(json.dumps(bare(sys.stdin.buffer.read())))
    sys.exit()
  if sys.argv[1] == "--faults":
    container.expendable()
    print(json.dumps(faults(sys.stdin.buffer.read())))
    sys.exit()
  sys.exit(
      container.answer(lambda: {"note": report(container.fetch(sys.argv[1]))})
  )
