"""The module that writes building models. What it writes is read back with ifcopenshell."""

import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests.support import ROOT, TaskCase
import gate
import harness
import ifc_write

try:
  import ifcopenshell
  import ifcopenshell.util.element
  import ifcopenshell.util.unit
  import model_check
except ImportError:
  model_check = None


def written(m) -> bytes:
  with tempfile.TemporaryDirectory() as folder:
    path = pathlib.Path(folder) / "a.ifc"
    m.save(str(path))
    return path.read_bytes()


def example(**settings):
  m = ifc_write.Model("Käse's \\ 1", **settings)
  m.storey("Level 1", 0)
  wall = m.box("IfcWall", "W-1", (0, 0, 0), (5000, 200, 3000))
  m.prism("IfcSlab", "S-1", [(0, 0), (0, 4000), (5000, 0), (0, 0)], -200, 0, kind="FLOOR")
  pipe = m.run("IfcPipeSegment", "P-1", (0, 500, 2700), (4000, 500, 2700), diameter=100)
  duct = m.run("IfcDuctSegment", "D-1", (0, 900, 2700), (0, 3900, 2700), width=400, height=200)
  m.storey("Level 2", 3000)
  m.run("IfcColumn", "C-1", (9000, 0, 3000), (9000, 0, 6000), width=300, height=500)
  m.hole(wall, "O-1", (1000, -10, 0), (1900, 210, 2100))
  m.group("IfcDistributionSystem", "Supply", [pipe, duct])
  m.connect(pipe, duct)
  m.properties(pipe, "Pset_Project", {"Flow": 12.5, "Tested": True, "Service": "CHW", "Count": 3})
  return m


@unittest.skipUnless(model_check, "needs ifcopenshell")
class Written(unittest.TestCase):

  def test_every_program_can_read_it(self):
    for schema in ifc_write.SCHEMAS:
      for unit, scale in (("METRE", 1), ("MILLIMETRE", .001), ("CENTIMETRE", .01)):
        data = written(example(unit=unit, schema=schema))
        self.assertEqual((model_check.faults(data), gate.inspect("a.ifc", data)), ([], []))
        self.assertIn("Schema: valid", model_check.report(data))
        f = ifcopenshell.file.from_string(data.decode())
        self.assertAlmostEqual(ifcopenshell.util.unit.calculate_unit_scale(f), scale)
        self.assertEqual(f.by_type("IfcProject")[0].Name, "Käse's \\ 1")

  def test_shapes_are_where_they_were_put(self):
    f = ifcopenshell.file.from_string(written(example(unit="MILLIMETRE")).decode())
    settings = ifcopenshell.geom.settings()
    settings.set("use-world-coords", True)
    for name, low, high in (("W-1", (0, 0, 0), (5, .2, 3)), ("S-1", (0, 0, -.2), (5, 4, 0)), ("P-1", (0, .45, 2.65), (4, .55, 2.75)),
                            ("D-1", (-.2, .9, 2.6), (.2, 3.9, 2.8)), ("C-1", (8.85, -.25, 3), (9.15, .25, 6))):
      element = next(e for e in f.by_type("IfcElement") if e.Name == name)
      shape = ifcopenshell.geom.create_shape(settings, element)  # it owns the points
      points = shape.geometry.verts
      for i in range(3):
        self.assertAlmostEqual(min(points[i::3]), low[i], delta=.002, msg=name)
        self.assertAlmostEqual(max(points[i::3]), high[i], delta=.002, msg=name)

  def test_elements_by_their_names(self):
    # A model did this on a case of our own: the file was broken, and nobody said so.
    m = ifc_write.Model("P")
    pipes = [m.run("IfcPipeSegment", name, (0, n, 0), (1, n, 0), diameter=.1) for n, name in enumerate(("A-1", "A-2", "B", "B"))]
    m.group("IfcDistributionSystem", "A", ["A-1", pipes[1]])
    m.group("IfcDistributionSystem", "One", "A-1")
    m.connect("A-1", "A-2")
    m.properties("A-1", "Pset_P", {"Flow": 1.0})
    data = written(m)
    self.assertEqual(model_check.faults(data), [])
    f = ifcopenshell.file.from_string(data.decode())
    self.assertEqual([[e.Name for e in r.RelatedObjects] for r in f.by_type("IfcRelAssignsToGroup")], [["A-1", "A-2"], ["A-1"]])
    for wrong, says in ((["C"], "'C' is not an element"), (["B"], "2 elements have this name"), ([7], "7 is not an element"), ([], "no elements")):
      with self.assertRaisesRegex(ValueError, says):
        m.group("IfcDistributionSystem", "X", wrong)

  def test_a_relation_to_a_text_is_a_fault(self):
    m = ifc_write.Model("P")
    m.run("IfcPipeSegment", "A-1", (0, 0, 0), (1, 0, 0), diameter=.1)
    m._relate("IfcRelAssignsToGroup", ["A-1"], None, m._rooted("IfcSystem", "A", None, None))
    self.assertIn("IFCRELASSIGNSTOGROUP with a text where it has to point to an element", model_check.faults(written(m))[0])

  def test_what_belongs_together(self):
    f = ifcopenshell.file.from_string(written(example()).decode())
    pipe, column = f.by_type("IfcPipeSegment")[0], f.by_type("IfcColumn")[0]
    self.assertEqual([ifcopenshell.util.element.get_container(e).Name for e in (pipe, column)], ["Level 1", "Level 2"])
    sets = ifcopenshell.util.element.get_psets(pipe)["Pset_Project"]
    self.assertEqual([sets[k] for k in ("Flow", "Tested", "Service", "Count")], [12.5, True, "CHW", 3])
    self.assertEqual({e.Name for e in f.by_type("IfcRelAssignsToGroup")[0].RelatedObjects}, {"P-1", "D-1"})
    self.assertEqual(f.by_type("IfcRelVoidsElement")[0].RelatingBuildingElement.Name, "W-1")

  def test_the_number_of_attributes_of_every_element(self):
    for schema in ifc_write.SCHEMAS:
      waiting = [ifcopenshell.ifcopenshell_wrapper.schema_by_name(schema).declaration_by_name("IfcElement").as_entity()]
      seen = 0
      while waiting:
        entity = waiting.pop()
        waiting += entity.subtypes()
        name, fields = entity.name().upper(), [a.name() for a in entity.all_attributes()]
        if entity.is_abstract() or ifc_write._OTHER.fullmatch(name):
          continue
        seen += 1
        self.assertEqual(len(fields) - 8, ifc_write._AFTER_TAG.get(name, 1), name)
        if "PredefinedType" in fields:
          self.assertEqual(fields.index("PredefinedType") - 8, ifc_write._KIND_AT.get(name, 0), name)
      self.assertGreater(seen, 80)


class Refused(unittest.TestCase):

  def test_mistakes_are_named_at_once(self):
    m = ifc_write.Model("P")
    for words, wrong in (
        ("above the first", lambda: m.box("IfcWall", "w", (1, 0, 0), (0, 1, 1))),
        ("finite", lambda: m.box("IfcWall", "w", (0, 0, float("nan")), (1, 1, 1))),
        ("same point", lambda: m.run("IfcPipeSegment", "p", (0, 0, 0), (0, 0, 0), diameter=1)),
        ("either diameter", lambda: m.run("IfcPipeSegment", "p", (0, 0, 0), (1, 0, 0))),
        ("span an area", lambda: m.prism("IfcSlab", "s", [(0, 0), (1, 1), (2, 2)], 0, 1)),
        ("no element with a shape", lambda: m.box("IfcSpace", "s", (0, 0, 0), (1, 1, 1))),
        ("no PredefinedType", lambda: m.box("IfcFlowSegment", "s", (0, 0, 0), (1, 1, 1), kind="X")),
        ("name of a class", lambda: m.add("Wall")),
        ("unit has to be", lambda: ifc_write.Model("P", unit="mm")),
        ("schema has to be", lambda: ifc_write.Model("P", schema="IFC2X3"))):
      with self.assertRaisesRegex(ValueError, words):
        wrong()

  def test_saving_twice(self):
    m = ifc_write.Model("P")
    m.box("IfcWall", "a", (0, 0, 0), (1, 1, 1))
    written(m)
    m.box("IfcWall", "b", (2, 0, 0), (3, 1, 1))
    self.assertEqual(written(m).count(b"IFCRELCONTAINEDINSPATIALSTRUCTURE"), 1)


class InTheTask(TaskCase):
  TASK = "Route the pipes and write out/a.ifc."

  async def test_the_module_is_there_and_runs(self):
    session = self.session(self.TASK)
    kept = {}
    async def write_file(path, data, append=False):
      kept[path] = data
      return len(data)
    async def run(command, timeout_sec=0):
      (self.folder / "ifc_write.py").write_bytes(kept[f"{harness.TOOLS_DIR}/ifc_write.py"])
      ran = subprocess.run([sys.executable, "-I", str(self.folder / "ifc_write.py")], capture_output=True, text=True)
      return {"exit_code": ran.returncode, "output": ran.stdout}
    session.write_file, session.exec = write_file, run
    work = harness.Supervisor.__new__(harness.Supervisor)
    work.session = session
    text = await work.writer("The task")
    self.assertTrue(text.startswith("The task\n\n## A program for writing building models"))
    self.assertIn("m.save(", text)
    async def fails(command, timeout_sec=0):
      return {"exit_code": 127, "output": "python3: not found"}
    session.exec = fails
    self.assertEqual(await work.writer("The task"), "The task")

  async def test_it_arrives_in_a_whole_run(self):
    step = {"write": {"out/a.ifc": "x"}, "say": "Everything is written and checked."}
    tools = self.folder / "tools"
    tools.mkdir()
    for on, task, there in ((True, self.TASK, True), (False, self.TASK, False), (True, "Write out/a.csv.", False)):
      (tools / "ifc_write.py").unlink(missing_ok=True)
      with mock.patch.object(harness, "TOOLS_DIR", str(tools)):
        _, _, starts = await self.play([step], task, model_writer=on, recovery=True)
      self.assertEqual((tools / "ifc_write.py").exists(), there)
      self.assertEqual("m.save(" in starts[0]["prompt"], there)

  def test_only_tasks_on_layouts_get_the_advice(self):
    on = harness.Switches(search=True)
    for text, given in ((self.TASK, True), ("Lay out the site.", True), ("A layout without clashes.", True), ("Write a.csv in a routine way.", False)):
      self.assertEqual(harness.SEARCH_NOTE in harness.note(self.session(text), on), given, text)
    self.assertNotIn(harness.SEARCH_NOTE, harness.note(self.session(self.TASK)))

  def test_the_example_in_the_help_works(self):
    lines = [line[2:] for line in ifc_write.__doc__.splitlines() if line.startswith("  ")]
    code = "\n".join(lines).replace("/tmp/tools", str(ROOT / "tools")).replace("/path/of/the/deliverable.ifc", str(self.folder / "a.ifc"))
    subprocess.run([sys.executable, "-c", code], check=True)
    self.assertTrue((self.folder / "a.ifc").read_bytes().endswith(b"END-ISO-10303-21;\n"))
