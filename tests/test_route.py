"""The module that finds routes, on invented rooms. Needs numpy; the IFC part ifcopenshell."""

import contextlib
import io
import pathlib
import sys
import tempfile
import unittest

from .support import TaskCase

try:
  import numpy
  from route import Route, Space
except ImportError:
  numpy = None
try:
  import ifcopenshell
except ImportError:
  ifcopenshell = None


def quiet(call, *args, **more):
  with contextlib.redirect_stderr(io.StringIO()) as said:
    return call(*args, **more), said.getvalue()


@unittest.skipUnless(numpy, "needs numpy")
class Routes(unittest.TestCase):

  def setUp(self):
    self.space = Space()
    self.space.add("Wall", (4, 0, 0), (4.2, 8, 3), gap=0.1)  # leaves a way at y > 8
    self.space.within((0, 0, 0), (10, 10, 3))

  def test_straight_and_around(self):
    r = self.space.route("A", (1, 9, 1), (9, 9, 1), size=0.2, price=10, bend=5)
    self.assertEqual((r.length, r.bends, r.cost), (8, 0, 80))
    r = self.space.route("A", (1, 5, 1), (9, 5, 1), size=0.2, price=10, bend=5)
    self.assertAlmostEqual(r.length, 8 + 2 * 3.2)
    self.assertEqual(r.bends, 2)
    self.assertAlmostEqual(self.space.clearance(r)[0], 0.1)
    self.assertEqual(self.space.faults(r), [])

  def test_no_way_and_a_blocked_start(self):
    self.space.add("Rest of the wall", (4, 8, 0), (4.2, 10, 3))
    self.assertIsNone(self.space.route("A", (1, 5, 1), (9, 5, 1), size=0.2))
    route, said = quiet(self.space.route, "A", (3.95, 5, 1), (9, 5, 1), size=0.2)
    self.assertIsNone(route)
    self.assertIn("too close to Wall", said)

  def test_the_shortest_run(self):
    r = self.space.route("A", (1, 9, 1), (9, 9.3, 1), size=0.2, least_run=0.5)
    self.assertTrue(all(abs(sum(b) - sum(a)) >= 0.5 - 1e-6 for a, b in r.runs()), r)
    self.assertEqual(self.space.faults(r), [])

  def test_limits_do_not_hold_near_a_machine(self):
    self.space.within((0, 0, 2), (10, 10, 3))
    start, end = (1, 9, 2.5), (9, 9, 1)
    self.assertIsNone(quiet(self.space.route, "A", start, end, size=0.2)[0])
    r = self.space.route("A", start, end, size=0.2, near=[((8.5, 8.5, 0), (9.5, 9.5, 3))])
    self.assertEqual(r.points, [start, (9, 9, 2.5), end])
    self.assertEqual(self.space.faults(r), [])

  def test_several_stay_apart(self):
    jobs = [dict(name=n, start=(1, y, 1), end=(9, z, 1), size=0.2, bend=1) for n, y, z in (("A", 5, 5), ("B", 6, 6), ("C", 9.5, 7))]
    found, said = quiet(self.space.route_all, jobs, apart=0.1, seconds=3)
    self.assertEqual(list(found), ["A", "B", "C"], said)
    for r in found.values():
      self.assertEqual(self.space.faults(r, found.values(), 0.1), [])

  def test_faults_of_a_route_made_by_hand(self):
    r = Route("X", [(1, 5, 1), (9, 5, 1), (8, 5, 1), (8, 6, 2)], 0.2, least_run=1.2)
    text = "; ".join(self.space.faults(r))
    for part in ("from Wall", "turns back", "not parallel", "only 1.000"):
      self.assertIn(part, text)

  @unittest.skipUnless(ifcopenshell, "needs ifcopenshell")
  def test_a_wall_with_an_opening(self):
    from ifc_write import Model
    with tempfile.TemporaryDirectory() as folder:
      path = str(pathlib.Path(folder) / "a.ifc")
      m = Model("P", unit="MILLIMETRE")
      m.storey("L", 0)
      wall = m.box("IfcWall", "W", (4000, 0, 0), (4200, 10000, 3000))
      m.hole(wall, "O", (3990, 4000, 1000), (4210, 5000, 2000))
      m.save(path)
      space = Space.of_ifc(path)
    space.keep(0.1)
    space.within((0, 0, 0), (10, 10, 3))
    self.assertEqual({b.name for b in space.boxes}, {"W"})
    r = space.route("A", (1, 2, 1.5), (9, 2, 1.5), size=0.2)
    self.assertEqual((r.bends, space.faults(r)), (2, []))
    self.assertIsNone(space.route("B", (1, 2, 1.5), (9, 2, 1.5), size=0.9))


class InARun(TaskCase):

  async def test_only_for_routes_in_models(self):
    own = self.bin / "python3"
    own.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    own.chmod(0o755)
    for text, there in (("Route the pipes through hall.ifc.", True), ("Check the walls of hall.ifc.", False), ("Plan the route of the walk.", False)):
      _, _, starts = await self.play([{"say": "Done."}], text, router=True, search=True)
      self.assertEqual("Write a program that searches" in starts[0]["argv"][-1], "oute" in text and not there, text)  # one or the other
      self.assertEqual("A program for routes" in starts[0]["prompt"], there and bool(numpy), text)
