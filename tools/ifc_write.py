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

"""Writes building models (IFC4) that every program can read. Needs only Python.

  import sys; sys.path.insert(0, "/tmp/tools")
  from ifc_write import Model
  m = Model("Project", unit="MILLIMETRE")      # or "METRE"; for all numbers below
  m.storey("Level 1", 0)                       # what follows is on this storey
  w = m.box("IfcWall", "W-1", (0, 0, 0), (5000, 200, 3000))       # two corners
  s = m.prism("IfcSlab", "S-1", [(0, 0), (5000, 0), (0, 4000)], -200, 0)
  a = m.run("IfcPipeSegment", "P-1", (0, 500, 2700), (4000, 500, 2700), diameter=100)
  b = m.run("IfcDuctSegment", "D-1", (0, 900, 2700), (4000, 900, 2700),
            width=400, height=200)
  m.hole(w, "O-1", (1000, -10, 0), (1900, 210, 2100))             # cut out of w
  m.group("IfcDistributionSystem", "Supply", [a, b])
  m.connect(a, b)
  m.properties(a, "Pset_Project", {"Flow": 12.5, "Tested": True, "Service": "CHW"})
  m.save("/path/of/the/deliverable.ifc")

Coordinates are those of the project. `run` draws one straight piece along its
centreline; `width` is level, `height` is square to it. `box`, `prism` and `run`
take `kind` for the PredefinedType, `tag` and `description`. For anything else,
`m.add("IfcCartesianPoint", (0., 0., 0.))` writes any record and returns it: give
every attribute in the order of the schema, None for an empty one, `Enum("AREA")`
for an enumeration.
"""

from __future__ import annotations

import math
import re
import uuid

SCHEMAS = ("IFC4", "IFC4X3_ADD2")
_DIGITS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_$"
# How many attributes follow the eighth, Tag; most elements have PredefinedType only.
_AFTER_TAG = {
    "IFCDOOR": 5, "IFCDOORSTANDARDCASE": 5, "IFCWINDOW": 5, "IFCWINDOWSTANDARDCASE": 5,
    "IFCSTAIRFLIGHT": 5, "IFCMECHANICALFASTENER": 3, "IFCPILE": 2,
    "IFCELEMENTASSEMBLY": 2,
}  # fmt: skip
_AFTER_TAG.update(
    dict.fromkeys(
        (
            "IFCDISTRIBUTIONELEMENT IFCDISTRIBUTIONCONTROLELEMENT"
            " IFCDISTRIBUTIONFLOWELEMENT IFCENERGYCONVERSIONDEVICE IFCFLOWCONTROLLER"
            " IFCFLOWFITTING IFCFLOWMOVINGDEVICE IFCFLOWSEGMENT IFCFLOWSTORAGEDEVICE"
            " IFCFLOWTERMINAL IFCFLOWTREATMENTDEVICE IFCFURNISHINGELEMENT"
            " IFCCIVILELEMENT IFCBUILTELEMENT IFCDEEPFOUNDATION IFCEARTHWORKSELEMENT"
            " IFCBOREHOLE IFCGEOMODEL IFCGEOSLICE"
        ).split(),
        0,
    )
)
_KIND_AT = {
    "IFCDOOR": 2, "IFCDOORSTANDARDCASE": 2, "IFCWINDOW": 2, "IFCWINDOWSTANDARDCASE": 2,
    "IFCSTAIRFLIGHT": 4, "IFCMECHANICALFASTENER": 2, "IFCELEMENTASSEMBLY": 1,
}  # fmt: skip
_OTHER = re.compile(
    r"IFC(?:PROJECT|SITE|VIRTUALELEMENT|BUILDING|BUILDINGSTOREY|SPACE|ZONE"
    r"|SYSTEM|GRID|ANNOTATION"
    r"|REINFORCING\w+|TENDON\w*|DISTRIBUTIONPORT|REL\w+|\w+(?:TYPE|SYSTEM))"
)


class Enum(str):
  """A value of an enumeration, such as AREA."""


class Record(int):
  """A record of the file, by its number."""


class Element(Record):
  """An element with a shape."""

  name = ""


def new_id() -> str:
  """Returns a GlobalId: 128 bits as 22 characters."""
  number, text = uuid.uuid4().int, ""
  for _ in range(22):
    number, digit = divmod(number, 64)
    text = _DIGITS[digit] + text
  return text


def _text(value: str) -> str:
  out = []
  for c in value.replace("\\", "\\\\").replace("'", "''"):
    if " " <= c <= "~":
      out.append(c)
    elif ord(c) < 0x10000:
      out.append(f"\\X2\\{ord(c):04X}\\X0\\")
    else:
      out.append(f"\\X4\\{ord(c):08X}\\X0\\")
  return "'" + "".join(out) + "'"


def _value(value) -> str:
  if value is None:
    return "$"
  if isinstance(value, Record):
    return f"#{int(value)}"
  if isinstance(value, Enum):
    return f".{value}."
  if isinstance(value, bool):
    return ".T." if value else ".F."
  if isinstance(value, str):
    return _text(value)
  if isinstance(value, (list, tuple)):
    return "(" + ",".join(map(_value, value)) + ")"
  if isinstance(value, int):
    return str(value)
  number = float(value)  # also takes the numbers of numpy
  if not math.isfinite(number):
    raise ValueError(f"{number} is not a number that a model can hold")
  text = repr(number).upper()
  if "." not in text:
    text = text.replace("E", ".E") if "E" in text else text + "."
  return text


def _point(values, size: int, what: str) -> tuple[float, ...]:
  point = tuple(float(v) for v in values)
  if len(point) != size or not all(map(math.isfinite, point)):
    raise ValueError(f"{what} needs {size} finite numbers, not {values!r}")
  return point


class Model:
  """A building model that is written to a file at the end."""

  def __init__(self, name: str, unit: str = "METRE", schema: str = "IFC4"):
    prefixes = {"METRE": None, "MILLIMETRE": Enum("MILLI"), "CENTIMETRE": Enum("CENTI")}
    if unit not in prefixes:
      raise ValueError(f"unit has to be one of {', '.join(prefixes)}")
    if schema not in SCHEMAS:
      raise ValueError(f"schema has to be one of {', '.join(SCHEMAS)}")
    self.schema, self.lines, self.on = schema, [], None
    self.inside: dict[Record, list[Record]] = {}  # storey: its elements
    self.storeys: list[Record] = []
    self.elements: list[Element] = []
    si = [
        self.add("IfcSIUnit", None, Enum(kind), prefix, Enum(of))
        for kind, prefix, of in (
            ("LENGTHUNIT", prefixes[unit], "METRE"),
            ("AREAUNIT", None, "SQUARE_METRE"),
            ("VOLUMEUNIT", None, "CUBIC_METRE"),
            ("PLANEANGLEUNIT", None, "RADIAN"),
        )
    ]
    # The first attribute of a unit is derived, which has a sign of its own.
    self.lines = [line.replace("IFCSIUNIT($,", "IFCSIUNIT(*,") for line in self.lines]
    self.up = self.add("IfcDirection", (0.0, 0.0, 1.0))
    self.world = self._axes((0, 0, 0))
    whole = self.add(
        "IfcGeometricRepresentationContext", None, "Model", 3, 1e-5, self.world, None
    )
    fields = f"('Body','Model',*,*,*,*,#{whole},$,.MODEL_VIEW.,$)"
    self.body = self._line("IFCGEOMETRICREPRESENTATIONSUBCONTEXT" + fields)
    units = self.add("IfcUnitAssignment", si)
    self.origin = self.add("IfcLocalPlacement", None, self.world)
    self.project = self._rooted(
        "IfcProject", name, None, None, None, None, [whole], units
    )
    place, whole_one = self.origin, Enum("ELEMENT")
    site = self._rooted(
        "IfcSite", name, None, None, place, None, None, whole_one, *[None] * 5
    )
    self.building = self._rooted(
        "IfcBuilding", name, None, None, place, None, None, whole_one, *[None] * 3
    )
    self._relate("IfcRelAggregates", self.project, [site])
    self._relate("IfcRelAggregates", site, [self.building])

  def _line(self, text: str) -> Record:
    self.lines.append(text)
    return Record(len(self.lines))

  def add(self, kind: str, *values) -> Record:
    """Writes one record with all its attributes and returns it."""
    if not re.fullmatch(r"Ifc[A-Za-z0-9]+", kind):
      raise ValueError(f"{kind!r} is not the name of a class, such as IfcWall")
    return self._line(f"{kind.upper()}({','.join(map(_value, values))})")

  def _rooted(self, kind: str, name, description, *rest) -> Record:
    return self.add(kind, new_id(), None, name, description, *rest)

  def _relate(self, kind: str, *ends) -> Record:
    return self._rooted(kind, None, None, *ends)

  def _axes(self, at, along=None, across=None) -> Record:
    point = self.add("IfcCartesianPoint", _point(at, 3, "a point"))
    directions = [
        self.add("IfcDirection", tuple(map(float, d))) if d else None
        for d in (along, across)
    ]
    return self.add("IfcAxis2Placement3D", point, *directions)

  def storey(self, name: str, elevation: float) -> Record:
    """Begins a storey; later elements belong to it, in project coordinates."""
    storey = self._rooted(
        "IfcBuildingStorey", name, None, None,
        self.add("IfcLocalPlacement", self.origin, self._axes((0, 0, elevation))),
        None, None, Enum("ELEMENT"), float(elevation),
    )  # fmt: skip
    self.storeys.append(storey)
    self.inside[storey] = []
    self.on = storey
    return storey

  def _solid(self, outline: Record, depth: float) -> Record:
    solid = self.add("IfcExtrudedAreaSolid", outline, self.world, self.up, float(depth))
    shape = self.add("IfcShapeRepresentation", self.body, "Body", "SweptSolid", [solid])
    return self.add("IfcProductDefinitionShape", None, None, [shape])

  def _element(self, cls, name, axes, shape, kind, tag, description) -> Element:
    upper = cls.upper()
    if _OTHER.fullmatch(upper):
      raise ValueError(f"{cls} is no element with a shape; write it with add()")
    after: list = [None] * _AFTER_TAG.get(upper, 1)
    if kind:
      if not after:
        raise ValueError(f"{cls} has no PredefinedType")
      after[_KIND_AT.get(upper, 0)] = Enum(kind.strip(".").upper())
    place = self.add("IfcLocalPlacement", self.origin, axes)
    made = Element(self._rooted(cls, name, description, None, place, shape, tag, *after))
    made.name = name
    self.elements.append(made)
    return made

  def _put(self, element: Element) -> Element:
    if self.on is None:
      self.storey("Level 1", 0)
    self.inside[self.on].append(element)
    return element

  def _boxed(self, cls, name, low, high, kind, tag, description) -> Element:
    low, high = _point(low, 3, "a corner"), _point(high, 3, "a corner")
    size = [b - a for a, b in zip(low, high)]
    if min(size) <= 0:
      raise ValueError(f"{name}: the second corner has to be above the first in x, y, z")
    middle = (low[0] + size[0] / 2, low[1] + size[1] / 2, low[2])
    outline = self.add(
        "IfcRectangleProfileDef", Enum("AREA"), None, self._flat(), size[0], size[1]
    )
    shape = self._solid(outline, size[2])
    return self._element(cls, name, self._axes(middle), shape, kind, tag, description)

  def _flat(self) -> Record:
    point = self.add("IfcCartesianPoint", (0.0, 0.0))
    return self.add("IfcAxis2Placement2D", point, None)

  def box(self, cls, name, low, high, kind=None, tag=None, description=None) -> Element:
    """Draws a box between two corners."""
    return self._put(self._boxed(cls, name, low, high, kind, tag, description))

  def prism(
      self, cls, name, outline, bottom, top, kind=None, tag=None, description=None
  ) -> Element:
    """Draws an upright body over an outline of (x, y) points."""
    points = [_point(p, 2, "a point of an outline") for p in outline]
    if points and points[0] == points[-1]:
      points.pop()
    area = sum(
        a[0] * b[1] - b[0] * a[1] for a, b in zip(points, points[1:] + points[:1])
    )
    if len(points) < 3 or not area or top <= bottom:
      raise ValueError(f"{name}: needs 3 points that span an area, and top above bottom")
    if area < 0:
      points.reverse()
    corners = [self.add("IfcCartesianPoint", p) for p in points]
    line = self.add("IfcPolyline", [*corners, corners[0]])
    profile = self.add("IfcArbitraryClosedProfileDef", Enum("AREA"), None, line)
    axes, shape = self._axes((0, 0, bottom)), self._solid(profile, top - bottom)
    return self._put(self._element(cls, name, axes, shape, kind, tag, description))

  def run(
      self, cls, name, start, end, diameter=None, width=None, height=None,
      kind=None, tag=None, description=None,
  ) -> Element:  # fmt: skip
    """Draws one straight piece along its centreline."""
    start, end = _point(start, 3, "a point"), _point(end, 3, "a point")
    length = math.dist(start, end)
    if length <= 0:
      raise ValueError(f"{name}: start and end are the same point")
    along = tuple((b - a) / length for a, b in zip(start, end))
    level = math.hypot(along[0], along[1])
    # Seen along the piece, x is level, so that y is its height.
    upright = level < 1e-9
    across = (1, 0, 0) if upright else (along[1] / level, -along[0] / level, 0)
    if diameter and not (width or height):
      sizes, profile = (diameter / 2,), "IfcCircleProfileDef"
    elif width and height and not diameter:
      sizes, profile = (width, height), "IfcRectangleProfileDef"
    else:
      raise ValueError(f"{name}: give either diameter, or width and height")
    if min(sizes) <= 0:
      raise ValueError(f"{name}: a size has to be above 0")
    outline = self.add(profile, Enum("AREA"), None, self._flat(), *map(float, sizes))
    axes, shape = self._axes(start, along, across), self._solid(outline, length)
    return self._put(self._element(cls, name, axes, shape, kind, tag, description))

  def hole(self, element: Element, name: str, low, high) -> Element:
    """Cuts a box out of an element."""
    element = self._part(element)
    hole = self._boxed("IfcOpeningElement", name, low, high, "OPENING", None, None)
    self._relate("IfcRelVoidsElement", element, hole)
    return hole

  def _part(self, given) -> Record:
    """Returns the element that is meant, which may be given by its name."""
    if isinstance(given, Record):
      return given
    found = [e for e in self.elements if isinstance(given, str) and e.name == given]
    if len(found) != 1:
      raise ValueError(
          f"{given!r} is not an element: give what `box`, `prism` or `run` returned"
          + (f". {len(found)} elements have this name" if found else "")
      )
    return found[0]

  def group(self, cls: str, name: str, elements: list[Record]) -> Record:
    """Puts elements into a system, a zone or a group."""
    if isinstance(elements, (str, Record)):
      elements = [elements]
    elements = [self._part(e) for e in elements]
    if not elements:
      raise ValueError(f"{name}: no elements")
    extra = {"IfcGroup": 0, "IfcSystem": 0, "IfcZone": 1}.get(cls, 2)
    group = self._rooted(cls, name, None, None, *[None] * extra)
    self._relate("IfcRelAssignsToGroup", list(elements), None, group)
    service = self.schema == "IFC4" or cls == "IfcDistributionSystem"
    if extra == 2 and service:
      self._relate("IfcRelServicesBuildings", group, [self.building])
    return group

  def connect(self, one: Record, other: Record) -> Record:
    """Says that two elements are joined."""
    one, other = self._part(one), self._part(other)
    return self._relate("IfcRelConnectsElements", None, one, other)

  def properties(self, element: Record, name: str, values: dict) -> Record:
    """Gives an element a set of properties."""
    element = self._part(element)
    made = []
    for key, value in values.items():
      if isinstance(value, bool):
        typed = f"IFCBOOLEAN({_value(value)})"
      elif isinstance(value, int):
        typed = f"IFCINTEGER({value})"
      elif isinstance(value, str):
        typed = f"IFCTEXT({_text(value)})"
      else:
        typed = f"IFCREAL({_value(float(value))})"
      made.append(self._line(f"IFCPROPERTYSINGLEVALUE({_text(key)},$,{typed},$)"))
    if not made:
      raise ValueError(f"{name}: no properties")
    held = self._rooted("IfcPropertySet", name, None, made)
    return self._relate("IfcRelDefinesByProperties", [element], held)

  def save(self, path: str) -> None:
    """Writes the file."""
    if not self.storeys:
      self.storey("Level 1", 0)
    written = len(self.lines)
    self._relate("IfcRelAggregates", self.building, self.storeys)
    for storey, elements in self.inside.items():
      if elements:
        self._relate("IfcRelContainedInSpatialStructure", elements, storey)
    head = (
        "ISO-10303-21;\nHEADER;\nFILE_DESCRIPTION(('ViewDefinition [ReferenceView]'),"
        f"'2;1');\nFILE_NAME({_text(re.split('[/]', str(path))[-1])},"
        "'2026-01-01T00:00:00',(''),(''),'','','');\n"
        f"FILE_SCHEMA(('{self.schema}'));\nENDSEC;\nDATA;\n"
    )
    rows = "".join(f"#{n}={line};\n" for n, line in enumerate(self.lines, 1))
    del self.lines[written:]  # so that it can be saved again with more in it
    with open(path, "w", encoding="ascii") as file:
      file.write(head + rows + "ENDSEC;\nEND-ISO-10303-21;\n")


if __name__ == "__main__":
  print(__doc__)
