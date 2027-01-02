"""The model checker, on building models made here. Needs requirements.txt."""

import asyncio
import json
import re
import tempfile
import unittest
from unittest import mock

from tests.support import TaskCase, archive
import gate
import ifc_write

try:
  import ifcopenshell
  from ifcopenshell import api
  import model_check
except ImportError:
  model_check = None


def model(*boxes, unit="METERS"):
  """Boxes as (class, name, corner, size), in metres."""
  scale = 1000 if unit == "MILLIMETERS" else 1
  f = api.run("project.create_file", version="IFC4")
  api.run("root.create_entity", f, ifc_class="IfcProject", name="P")
  api.run("unit.assign_unit", f, length={"is_metric": True, "raw": unit})
  root = api.run("context.add_context", f, context_type="Model")
  body = api.run("context.add_context", f, context_type="Model", context_identifier="Body",
                 target_view="MODEL_VIEW", parent=root)
  made = []
  for kind, name, corner, size in boxes:
    element = api.run("root.create_entity", f, ifc_class=kind, name=name)
    made.append(element)
    if not size:
      continue
    x, y, z = (float(v * scale) for v in size)
    middle = [corner[0] * scale + x / 2, corner[1] * scale + y / 2, corner[2] * scale]
    at = f.createIfcAxis2Placement3D(f.createIfcCartesianPoint([float(v) for v in middle]))
    solid = f.create_entity("IfcExtrudedAreaSolid", SweptArea=f.create_entity("IfcRectangleProfileDef", ProfileType="AREA", XDim=x, YDim=y),
                            Position=at, ExtrudedDirection=f.createIfcDirection((0.0, 0.0, 1.0)), Depth=z)
    shape = f.create_entity("IfcShapeRepresentation", ContextOfItems=body, RepresentationIdentifier="Body",
                            RepresentationType="SweptSolid", Items=[solid])
    api.run("geometry.assign_representation", f, product=element, representation=shape)
    api.run("geometry.edit_object_placement", f, product=element)
  return f, made


PIPE, WALL = "IfcPipeSegment", "IfcWall"


@unittest.skipUnless(model_check, "needs ifcopenshell")
class ModelCheck(unittest.TestCase):

  def report(self, f):
    return model_check.report(f.to_string().encode())

  def test_a_clean_model(self):
    text = self.report(model((PIPE, "a", (0, 0, 0), (1, .1, .1)), (WALL, "w", (2, 0, 0), (.2, 1, 3)))[0])
    self.assertIn("2 elements, 2 with a shape, 1 of them building services", text)
    self.assertIn("Schema: valid", text)
    self.assertIn("Overlapping pairs (services against everything): 0.", text)
    self.assertIn("Touching without overlap: 0", text)

  def test_half_a_millimetre_in_either_unit(self):
    for unit in ("METERS", "MILLIMETERS"):
      text = self.report(model((PIPE, "a", (0, 0, 1), (1.0005, .1, .1)), (WALL, "w", (1, -1, 0), (.2, 2, 3)), unit=unit)[0])
      self.assertIn("0.50 mm: ", text)
      self.assertIn("IfcWall 'w'", text)

  def test_overlapping_walls_are_not_reported_beside_services(self):
    walls = (WALL, "v", (0, 0, 0), (.2, 2, 3)), (WALL, "w", (0, 0, 0), (2, .2, 3))
    self.assertIn("(all elements): 1.", self.report(model(*walls)[0]))
    self.assertIn("everything): 0.", self.report(model(*walls, (PIPE, "a", (5, 0, 0), (1, .1, .1)))[0]))

  def test_touching_and_connected(self):
    f, (a, b) = model((PIPE, "a", (0, 0, 0), (1, .1, .1)), (PIPE, "b", (1, 0, 0), (1, .1, .1)))
    self.assertIn("Touching without overlap: 1, of which 1 are not", self.report(f))
    f.create_entity("IfcRelConnectsElements", GlobalId=ifcopenshell.guid.new(), RelatingElement=a, RelatedElement=b)
    self.assertIn("Touching without overlap: 1, of which 0 are not", self.report(f))

  def test_trays_crossing_at_one_height(self):
    # Their top and bottom faces lie in one plane, which hides the overlap from
    # a test for crossing surfaces.
    f, _ = model((PIPE, "a", (0, 0, 0), (2, .6, .1)), (PIPE, "b", (1.4, 0, 0), (.6, 3, .1)))
    self.assertRegex(self.report(f), r"Overlapping pairs .*: 1\.\n  100\.00 mm")

  def test_a_round_pipe(self):
    for gap, words in ((-.0005, r"0\.[45]\d mm: "), (.0005, r"\): 0\.\nTouching without overlap: 0")):
      f, (a, _) = model((PIPE, "a", (0, 0, 0), (1, 1, 1)), (WALL, "w", (1 + gap, -2, 0), (.2, 5, 3)))
      solid = f.by_type("IfcExtrudedAreaSolid")[0]
      solid.SweptArea = f.create_entity("IfcCircleProfileDef", ProfileType="AREA", Radius=.5)
      self.assertRegex(self.report(f), words)

  def test_a_hollow_shape_is_never_called_clean(self):
    f, _ = model((PIPE, "a", (0, 0, 0), (1, 1, .1)), (PIPE, "b", (.9, 0, 0), (1, 1, .1)))
    solid = f.by_type("IfcExtrudedAreaSolid")[0]
    solid.SweptArea = f.create_entity("IfcRectangleHollowProfileDef", ProfileType="AREA", XDim=1., YDim=1., WallThickness=.2)
    self.assertRegex(self.report(f), r"Overlapping pairs .*: 1\.")
    f, _ = model((PIPE, "a", (0, 0, 0), (1, 1, .1)), (PIPE, "b", (.3, .3, 0), (.4, .4, .1)))
    solid = f.by_type("IfcExtrudedAreaSolid")[0]
    solid.SweptArea = f.create_entity("IfcRectangleHollowProfileDef", ProfileType="AREA", XDim=1., YDim=1., WallThickness=.2)
    self.assertRegex(self.report(f), r"Overlapping pairs .*: 0\.")  # it stands in the hole

  def test_an_element_without_a_shape(self):
    self.assertIn("No shape: 1 element(s), such as IfcPipeSegment 'ghost'",
                  self.report(model((PIPE, "ghost", None, None), (WALL, "w", (0, 0, 0), (1, 1, 1)))[0]))

  def test_schema_errors_and_refusals(self):
    f, (a,) = model((PIPE, "a", (0, 0, 0), (1, .1, .1)))
    a.GlobalId = "short"
    self.assertRegex(self.report(f), r"Schema: \d+ kind")
    for data in (b"text", b"ISO-10303-21; nonsense"):
      with self.assertRaises(ValueError):
        model_check.report(data)

  def damaged(self, kind, change):
    """A model whose first record of this kind has its list of values changed."""
    f, _ = model((PIPE, "a", (0, 0, 0), (1, .1, .1)))
    return re.sub(rf"({kind}\()(.*?)(\);)", lambda m: m[1] + change(m[2]) + m[3], f.to_string(), count=1).encode()

  def test_a_model_that_every_program_can_read(self):
    self.assertEqual(model_check.faults(self.damaged("IFCPROJECT", lambda v: v)), [])
    f, _ = model((PIPE, "it's; (one)", (0, 0, 0), (1, .1, .1)), (PIPE, "ghost", None, None))
    self.assertEqual(model_check.faults(f.to_string().encode()), [])  # what is missing in it is another question

  def test_a_record_with_a_value_too_few(self):
    short = self.damaged("IFCPROJECT", lambda v: v.replace(",$", "", 1))
    first, second = model_check.faults(short)
    self.assertTrue(first.startswith("has 1 damaged record(s): 1 x IFCPROJECT with 8 values instead of 9. Other programs cannot read those."), first)
    self.assertIn("does not say its unit of length readably", second)
    with self.assertRaisesRegex(ValueError, r"(?s)its shapes cannot be computed .*\n- has 1 damaged record\(s\)"):
      model_check.report(short)
    found = model_check.faults(self.damaged("IFCPIPESEGMENT", lambda v: v + ",$"))
    self.assertIn("1 x IFCPIPESEGMENT with 10 values instead of 9", found[0])

  def test_other_damage(self):
    self.assertIn("1 x IFCPIPE, which IFC4 does not know", model_check.faults(self.damaged("IFCPIPESEGMENT", lambda v: v).replace(b"IFCPIPESEGMENT(", b"IFCPIPE("))[0])
    lost = re.sub(rb"#\d+=IFCPROJECT\(.*?\);\n", b"", self.damaged("IFCPROJECT", lambda v: v))
    self.assertIn("has no IfcProject", model_check.faults(lost)[0])
    self.assertEqual(model_check.faults(b"text"), ["not an IFC file in STEP format"])

  def test_ids(self):
    shelf = (PIPE, "a", (0, 0, 0), (1, .1, .1)), (PIPE, "b", (0, 2, 0), (1, .1, .1))
    f, (a, b) = model(*shelf)
    self.assertEqual(model_check.bad_ids(f), (0, ""))
    b.GlobalId = a.GlobalId
    (text,) = model_check.faults(f.to_string().encode())
    self.assertIn("has 0 GlobalId(s) that are missing or malformed, and 1 that more than one element has.", text)
    self.assertIn("\nIds: it has 0 GlobalId(s)", self.report(f))
    b.GlobalId = "pipe-2"
    self.assertIn("has 1 GlobalId(s) that are missing or malformed, and 0 that", model_check.faults(f.to_string().encode())[0])
    f, _ = model(shelf[0])
    none = re.sub(r"IFCPIPESEGMENT\('[^']*'", "IFCPIPESEGMENT($", f.to_string()).encode()
    with mock.patch.object(model_check.ifcopenshell.geom, "iterator", side_effect=AssertionError("it would wait for ever")):
      self.assertIn("has 1 GlobalId(s) that are missing", model_check.faults(none)[0])
      with self.assertRaisesRegex(ValueError, "the model has 1 GlobalId.*Its shapes can only be computed then"):
        model_check.report(none)

  def test_a_shape_that_does_not_come_out(self):
    f, _ = model((PIPE, "good", (0, 0, 0), (1, .1, .1)), (PIPE, "flat", (0, 2, 0), (1, .1, .1)), (PIPE, "none", None, None))
    text = f.to_string()
    for old, new in ((r"\.AREA\.,\$,(\S*?),1\.,0\.1\)", r".AREA.,$,\1,$,$)"), (r"(IFCEXTRUDEDAREASOLID\([^)]*),0\.1\)", r"\1,$)")):
      start = text.index("'flat'")
      flat = text[:start] + re.sub(old, new, text[start:], count=1)
      self.assertNotEqual(flat, text)
      (found,) = model_check.faults(flat.encode())
      self.assertTrue(found.startswith("has 1 element(s) whose shape cannot be built from what the file says, such as IfcPipeSegment 'flat': "), found)
      with mock.patch.object(model_check, "MAX_SHAPED", 100):  # those of a large model take too much memory
        self.assertEqual(model_check.faults(flat.encode()), [])
    # One that has only a centre line was never meant to have a body.
    f, (pipe,) = model((PIPE, "line", (0, 0, 0), (1, .1, .1)))
    ends = [f.create_entity("IfcCartesianPoint", at) for at in ((0., 0., 0.), (1., 0., 0.))]
    shape = pipe.Representation.Representations[0]
    shape.RepresentationIdentifier, shape.RepresentationType, shape.Items = "Axis", "Curve3D", [f.create_entity("IfcPolyline", ends)]
    self.assertEqual(model_check.faults(f.to_string().encode()), [])
    with mock.patch.object(model_check, "unbuilt", side_effect=RuntimeError("Index 8")):
      self.assertEqual(model_check.faults(text.encode()), ["has shapes that cannot be computed (Index 8)"])

  def test_the_gate_asks_another_process(self):
    short = self.damaged("IFCPROJECT", lambda v: v.replace(",$", "", 1))
    self.assertEqual([(k, t[:27]) for k, t in asyncio.run(gate.model_faults(short))], [("damaged", "has 1 damaged record(s): 1 "), ("damaged", "does not say its unit of le")])
    self.assertEqual(asyncio.run(gate.model_faults(self.damaged("IFCPROJECT", lambda v: v))), [])


@unittest.skipUnless(model_check, "needs ifcopenshell")
class Bare(unittest.TestCase):

  def bare(self, f):
    return model_check.bare(f.to_string().encode())

  def test_a_model_of_shells(self):
    f, _ = model(("IfcBuilding", "b", (0, 0, 0), (9, 9, 9)))
    self.assertIn("none with a shape; what has a shape is only IfcBuilding", self.bare(f)[0])

  def test_empty_storeys(self):
    f, (wall,) = model((WALL, "w", (0, 0, 0), (1, 1, 1)))
    floors = [api.run("root.create_entity", f, ifc_class="IfcBuildingStorey", name=f"F{n}") for n in range(4)]
    api.run("spatial.assign_container", f, products=[wall], relating_structure=floors[0])
    self.assertIn("has 4 storeys, and 3 of them hold nothing", self.bare(f)[0])

  def test_a_small_sound_model(self):
    made = ifc_write.Model("hall")
    made.storey("ground", 0.0)
    made.box("IfcWall", "w", (0, 0, 0), (1, .2, 3))
    with tempfile.NamedTemporaryFile(suffix=".ifc") as file:
      made.save(file.name)
      self.assertEqual(model_check.bare(open(file.name, "rb").read()), [])


@unittest.skipUnless(model_check, "needs ifcopenshell")
class Clashes(unittest.TestCase):
  """New services against the model that came with the task."""

  def found(self, new, *others):
    data = {f"hall{n}.ifc": f.to_string().encode() for n, f in enumerate(others)}
    text = "".join(model_check.clashes(new.to_string().encode(), data))
    return re.findall(r"^  - (.*)$", text, re.M)

  def test_through_a_wall_and_beside_it(self):
    hall, _ = model((WALL, "w", (1, -1, 0), (.2, 2, 3)))
    for unit in ("METERS", "MILLIMETERS"):
      with self.subTest(unit):
        through, _ = model((PIPE, "a", (0, 0, 1), (3, .1, .1)), unit=unit)
        self.assertEqual(self.found(through, hall), ["IfcPipeSegment 'a' and IfcWall 'w' of hall0.ifc: 1000 mm deep"])
        touches, _ = model((PIPE, "a", (0, 0, 1), (1, .1, .1)), (PIPE, "b", (0, .5, 1), (.9, .1, .1)), unit=unit)
        self.assertEqual(self.found(touches, hall), [])
    slightly, _ = model((PIPE, "a", (0, 0, 1), (1.0005, .1, .1)))
    self.assertEqual(self.found(slightly, hall), ["IfcPipeSegment 'a' and IfcWall 'w' of hall0.ifc: 0.5 mm deep"])

  def test_the_model_that_came_is_not_judged(self):
    hall, _ = model((WALL, "w", (0, 0, 0), (.2, 2, 3)), (WALL, "v", (0, 0, 0), (2, .2, 3)), (PIPE, "old", (0, 0, 1), (3, .1, .1)))
    self.assertEqual(self.found(model((PIPE, "a", (0, 5, 1), (3, .1, .1)))[0], hall), [])
    self.assertEqual(self.found(model((WALL, "x", (0, 0, 0), (1, 1, 1)))[0], hall), [])  # no services

  def test_a_changed_version_is_compared_with_itself(self):
    hall, (wall, old) = model((WALL, "w", (1, -1, 0), (.2, 2, 3)), (PIPE, "old", (0, 0, 1), (3, .1, .1)))
    before = ifcopenshell.file.from_string(hall.to_string())
    self.assertEqual(self.found(hall, before), [])  # it was like that
    old.Representation.Representations[0].Items[0].Depth = .2
    self.assertEqual(len(self.found(hall, before)), 1)  # that pipe is new now
    wall.Representation.Representations[0].Items[0].Depth = .5  # and now the wall ends below it
    self.assertEqual(self.found(hall, before), [])

  def test_a_wall_with_an_opening(self):
    hall, (wall, opening) = model((WALL, "w", (1, -1, 0), (.2, 2, 3)), ("IfcOpeningElement", "o", (.9, -.2, .8), (.4, .5, .5)))
    api.run("feature.add_feature", hall, feature=opening, element=wall)
    self.assertEqual(self.found(model((PIPE, "a", (0, 0, 1), (3, .1, .1)))[0], hall), [])
    self.assertEqual(self.found(model((PIPE, "a", (0, 0, 2), (3, .1, .1)))[0], hall), ["IfcPipeSegment 'a' and IfcWall 'w' of hall0.ifc"])

  def test_services_among_themselves(self):
    f, (a, b, c) = model((PIPE, "a", (0, 0, 0), (1, .1, .1)), (PIPE, "b", (.9, 0, 0), (.1, 1, .1)), (PIPE, "c", (.5, -1, 0), (.1, 2, .1)))
    self.assertEqual(self.found(f), [])  # nobody said what belongs together
    for name, parts in (("S", [a, b]), ("R", [c])):
      system = f.create_entity("IfcDistributionSystem", GlobalId=ifcopenshell.guid.new(), Name=name)
      f.create_entity("IfcRelAssignsToGroup", GlobalId=ifcopenshell.guid.new(), RelatedObjects=parts, RelatingGroup=system)
    self.assertEqual(self.found(f), ["IfcPipeSegment 'a' and IfcPipeSegment 'c': 100 mm deep"])
    f.create_entity("IfcRelConnectsElements", GlobalId=ifcopenshell.guid.new(), RelatingElement=a, RelatedElement=c)
    self.assertEqual(self.found(f), [])

  def test_a_slanted_pipe_beside_a_column(self):
    # Their bounding boxes overlap, and the solids do not.
    hall, _ = model(("IfcColumn", "c", (2, 0, 0), (.5, .5, 3)))
    for end, found in ((3, 0), (1, 1)):
      new = ifc_write.Model("P", unit="METRE")
      new.run("IfcPipeSegment", "a", (0, -1, 1), (3, end, 1), diameter=.1)
      with tempfile.TemporaryDirectory() as folder:
        new.save(f"{folder}/a.ifc")
        self.assertEqual(len(self.found(ifcopenshell.open(f"{folder}/a.ifc"), hall)), found)

  def test_a_long_list_is_cut(self):
    hall, _ = model(*((WALL, f"w{n}", (n, -1, 0), (.2, 2, 3)) for n in range(20)))
    lines = self.found(model((PIPE, "a", (-1, 0, 1), (30, .1, .1)))[0], hall)
    self.assertEqual((len(lines), lines[-1]), (model_check.MAX_CLASHES + 1, "and 8 more"))

  def test_a_model_with_walls_of_its_own(self):
    wall, pipe, socket = (WALL, "w", (1, -1, 0), (.2, 2, 3)), (PIPE, "a", (0, 0, 1), (3, .1, .1)), ("IfcOutlet", "s", (1, 0, 1), (.1, .1, .1))
    def found(*boxes, others={}):
      return asyncio.run(gate.model_clashes(model(*boxes)[0].to_string().encode(), others))
    (kind, text), = found(wall, pipe, socket)
    self.assertEqual(kind, "clash")
    self.assertIn("has 1 overlap(s)", text)
    self.assertIn("IfcPipeSegment 'a' and IfcWall 'w'", text)
    self.assertEqual(found(wall, socket), [])
    self.assertEqual(found(wall, (PIPE, "b", (1.3, 0, 1), (1, .1, .1))), [])

  def test_what_cannot_be_read_is_no_clash(self):
    good = model((PIPE, "a", (0, 0, 1), (3, .1, .1)))[0].to_string().encode()
    self.assertEqual(asyncio.run(gate.model_clashes(b"nonsense", {})), [])
    self.assertEqual(asyncio.run(gate.model_clashes(good, {"x.ifc": b"nonsense"})), [])


@unittest.skipUnless(model_check, "needs ifcopenshell")
class ClashesInARun(TaskCase):
  """What the agent hears of them."""

  def setUp(self):
    super().setUp()
    (self.workdir / "hall.ifc").write_text(model((WALL, "w", (1, -1, 0), (.2, 2, 3)), (WALL, "v", (2, -1, 0), (.2, 2, 3)))[0].to_string())
    self.pipes = [model((PIPE, "a", (0, 0, 1), (length, .1, .1)))[0].to_string() for length in (3, 1.5, .8)]

  async def prompts(self, *steps, clashes=True, **more):
    _, session, starts = await self.play([{"write": {"out/p.ifc": pipe} if pipe else {}, "say": say} for pipe, say in steps],
                                         "Lay a pipe in hall.ifc and write out/p.ifc.", gate=True, clashes=clashes, **more)
    self.tally = json.loads(re.search(r"harness-ple: (.*)", session.logs)[1])
    return [start["prompt"] for start in starts]

  async def test_until_the_pipe_is_free(self):
    two, one, none = self.pipes
    prompts = await self.prompts((two, "done"), (one, "better"), (none, "good"))
    self.assertEqual(len(prompts), 3)
    self.assertIn("has 2 overlap(s)", prompts[1])
    self.assertIn("IfcWall 'v' of hall.ifc: ", prompts[1])
    self.assertIn("has 1 overlap(s)", prompts[2])
    self.assertNotIn("Do not analyse further", prompts[2])
    self.assertEqual(self.tally["gate_clash"], 2)

  async def test_an_agent_that_does_not_care(self):
    self.assertEqual(len(await self.prompts((self.pipes[0], "done"), (None, "It is fine."), (None, "Still fine."), (None, "."))), 3)

  async def test_an_excuse_is_asked_about_once_more(self):
    # It is measured, and an agent that did not look at the walls would say the same.
    excuse = None, f"NOT NEEDED: {self.workdir / 'out/p.ifc'} - the task wants it in the wall"
    self.assertEqual(len(await self.prompts((self.pipes[0], "done"), excuse, excuse, excuse)), 3)

  async def test_nobody_is_told_to_stop_thinking(self):
    prompts = await self.prompts((self.pipes[0], "done"), (None, "It is fine."))
    self.assertIn("Fix each real problem", prompts[2])  # the second time as well

  async def test_a_new_number_after_the_self_check_is_a_new_point(self):
    two, one, _ = self.pipes
    prompts = await self.prompts((two, "done"), (None, "Fine."), (None, "Fine."), (one, "tested"), self_check=True)
    self.assertIn("Before the work is handed in", prompts[3])
    self.assertIn("has 1 overlap(s)", prompts[4])

  async def test_switched_off(self):
    self.assertEqual(len(await self.prompts((self.pipes[0], "done"), clashes=False)), 1)

  async def test_in_a_package_and_not_in_working_files(self):
    async def kinds(name, data):
      (self.workdir / name).write_bytes(data)
      session = self.session("Write p.zip.")
      return [f.kind for f in await gate.check(session, ["p.zip"], [str(self.workdir)], start, clashes=True)]

    start = await gate.snapshot(self.session(""), [str(self.workdir)])
    self.assertEqual(await kinds("draft.ifc", self.pipes[0].encode()), ["missing"])
    self.assertEqual(await kinds("p.zip", archive({"in/p.ifc": self.pipes[0]})), ["clash"])


if __name__ == "__main__":
  unittest.main()
