"""The program that lists symbols, on invented sheets. Needs pymupdf or pdfplumber."""

import math
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

from .support import ROOT, TaskCase

import symbols

try:
  import pymupdf
except ImportError:
  pymupdf = None


def sheet(path, pages):
  """Draws (shape, x, y, size, angle, dashed, label) on each page, and a long wall."""
  file = pymupdf.open()
  for items in pages:
    page = file.new_page(width=600, height=400)
    page.draw_line((20, 20), (580, 20))
    for shape, x, y, size, angle, dashed, label in items:
      c, s = math.cos(math.radians(angle)), math.sin(math.radians(angle))
      def at(u, v):
        return (x + size * (u * c - v * s), y + size * (u * s + v * c))
      dash = {"dashes": "[2] 0"} if dashed else {}
      if shape == "lamp":  # a square with one diagonal
        corners = [at(0, 0), at(1, 0), at(1, 1), at(0, 1), at(0, 0)]
        for a, b in zip(corners, corners[1:]):
          page.draw_line(a, b, **dash)
        page.draw_line(at(0, 0), at(1, 1), **dash)
      else:  # a flag: a pole with a triangle
        for a, b in ((at(0, 0), at(0, 2)), (at(0, 0), at(1, .4)), (at(1, .4), at(0, .8))):
          page.draw_line(a, b, **dash)
      if label:
        page.insert_text((x + size * 2.4, y + size * .6), label, fontsize=7)
  file.save(path)


@unittest.skipUnless(pymupdf, "needs pymupdf")
class Symbols(unittest.TestCase):

  def setUp(self):
    folder = tempfile.TemporaryDirectory()
    self.addCleanup(folder.cleanup)
    self.path = str(pathlib.Path(folder.name) / "plan.pdf")
    sheet(self.path, [
        [("lamp", 60, 60, 16, 0, False, "Lamp"), ("flag", 60, 120, 12, 0, False, "Valve")],
        [("lamp", 100 + 50 * n, 100, 10, 37 * n, n == 4, "") for n in range(5)]
        + [("flag", 100 + 60 * n, 250, 8, 90 * n, False, "") for n in range(3)],
    ])

  def test_turned_and_scaled_symbols_keep_their_kind(self):
    legend, plan = symbols.find(self.path)[0]
    self.assertEqual(len(legend), 2)
    lamp, flag = (s["kind"] for s in sorted(legend, key=lambda s: s["middle"][1]))
    kinds = [s["kind"] for s in plan]
    self.assertEqual((kinds.count(lamp), kinds.count(flag), len(kinds)), (5, 3, 8))
    self.assertEqual(len({s["name"] for s in plan if s["kind"] == lamp}), 2)  # one is dashed

  def test_the_places_and_the_legend(self):
    def run(*args):
      return subprocess.run([sys.executable, "-I", ROOT / "tools/symbols.py", *args], capture_output=True, text=True, check=True).stdout
    self.assertIn("right of it: Valve", run(self.path))
    area = run(self.path, "2", "80", "80", "130", "130")
    self.assertEqual(len(re.findall(r"^    \(", area, re.M)), 1)
    self.assertIn("python3 symbols.py", run())

  def test_the_rooms(self):
    path = self.path + "2.pdf"
    file = pymupdf.open()
    page = file.new_page(width=600, height=400)
    page.draw_rect((10, 10, 590, 390), width=3)  # the frame of the sheet
    page.draw_rect((50, 50, 550, 350), width=2)
    page.draw_line((250, 50), (250, 350), width=2)
    page.draw_line((400, 60), (400, 340), width=.3)  # a thin line is no wall
    for x, y, name in ((70, 300, "101"), (530, 300, "102")):
      page.insert_text((x, y), name, fontsize=8)
    for x, y in ((230, 100), (262, 100), (262, 200), (420, 200), (570, 200)):
      page.draw_rect((x - 5, y - 5, x + 5, y + 5))
    page.insert_text((270, 103), "GFI", fontsize=6)
    file.save(path)
    found = [s for s in symbols.find(path, r"10\d")[0][0]]
    rooms = {tuple(round(v) for v in s["middle"]): s["room"] for s in found if s["walls"] < .9}
    self.assertEqual(rooms, {(230, 100): "101", (262, 100): "102", (262, 200): "102", (420, 200): "102"})
    self.assertEqual([s["label"] for s in found if s["label"]], [["GFI"]])
    table = path + ".csv"
    ran = subprocess.run([sys.executable, "-I", ROOT / "tools/symbols.py", path, "--rooms", r"10\d", table], capture_output=True, text=True, check=True)
    self.assertIn("102: ", ran.stdout)
    self.assertEqual(ran.stderr, "")
    self.assertEqual(len(pathlib.Path(table).read_text().splitlines()), 6)
    self.assertEqual(symbols.main([path, "--rooms", "Z+"]), 1)


class InARun(TaskCase):

  async def test_only_where_there_are_drawings(self):
    own = self.bin / "python3"  # the system's has no library for PDF
    own.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    own.chmod(0o755)
    for name, text, there in (("plan.pdf", "Count the lamps on the drawings.", True), ("plan.md", "Count the lamps on the drawings.", False),
                              ("plan.pdf", "Write out/a.csv.", False)):
      for file in self.workdir.iterdir():
        file.unlink()
      (self.workdir / name).write_text("x")
      _, _, starts = await self.play([{"say": "Done."}], text, symbols=True, file_map=True)
      self.assertEqual("program for reading symbols" in starts[0]["prompt"], there and bool(pymupdf), (name, text))
