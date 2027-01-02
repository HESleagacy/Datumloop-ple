"""The page viewer, on files made here. Needs the packages of requirements.txt."""

import base64
import io
import json
import os
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
try:
  from PIL import Image
  import pypdfium2  # noqa: F401
  import container
  import render
except ImportError:
  render = None


def pdf(width=1224, height=792):
  """One landscape page: a black square in the top left corner, on white."""
  body = f"0 0 0 rg 0 {height - 100} 100 100 re f".encode()
  parts = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
           f"<</Type/Page/Parent 2 0 R/MediaBox[0 0 {width} {height}]/Contents 4 0 R>>".encode(),
           b"<</Length %d>>stream\n%s\nendstream" % (len(body), body)]
  out, offsets = b"%PDF-1.4\n", []
  for n, part in enumerate(parts, 1):
    offsets.append(len(out))
    out += b"%d 0 obj%s endobj\n" % (n, part)
  start = len(out)
  out += b"xref\n0 5\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % o for o in offsets)
  return out + b"trailer<</Size 5/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % start


@unittest.skipUnless(render, "needs pillow and pypdfium2")
class Render(unittest.TestCase):

  def picture(self, data, *args):
    out, mime, note = render.render(data, *args)
    return Image.open(io.BytesIO(out)).convert("L"), mime, note

  def test_whole_page_and_region(self):
    image, mime, note = self.picture(pdf())
    self.assertEqual((image.size[0], mime), (2000, "image/png"))
    self.assertIn("Page 1 of 1, 17.0 x 11.0 in", note)
    self.assertEqual((image.getpixel((20, 20)), image.getpixel((1900, 1200))), (0, 255))
    corner = self.picture(pdf(), 1, "0,0,0.1,0.1")[0]  # 122 x 79 units: the square fills most of it
    self.assertGreater(max(corner.size), 900)
    self.assertEqual(corner.getpixel((corner.size[0] // 2, corner.size[1] - 5)), 0)
    self.assertEqual(self.picture(pdf(), 1, "0.5,0.5,1,1")[0].getextrema(), (255, 255))

  def test_pictures(self):
    out = io.BytesIO()
    Image.new("RGBA", (3000, 100), (0, 0, 0, 0)).save(out, "PNG")
    image, _, note = self.picture(out.getvalue())
    self.assertEqual((image.size[0], image.getpixel((5, 5))), (2000, 255))  # transparent is white
    self.assertIn("3000 x 100 pixels", note)
    noise = io.BytesIO()
    Image.frombytes("RGB", (1500, 1500), os.urandom(1500 * 1500 * 3)).save(noise, "TIFF")
    self.assertEqual(self.picture(noise.getvalue())[1], "image/jpeg")

  def test_refusals(self):
    for args, words in (((pdf(), 2), "has 1 page"), ((pdf(), 1, "0,0,5,5"), "fractions"), ((pdf(), 1, "a"), "four numbers"),
                        ((b"%PDF-1.4 broken",), "cannot be opened"), ((b"text",), "not a PDF or a picture")):
      with self.assertRaisesRegex(ValueError, words):
        render.render(*args)

  def test_large_files_come_in_parts(self):
    whole, asked = pdf(), []

    def relay(route, **fields):
      asked.append(route)
      if route == "exec":
        return {"exit_code": 0, "output": "/tmp/p.aaa\n/tmp/p.aab\n"}
      if fields["path"] == "/app/big.pdf":
        return {"truncated": True, "size": 12_000_000}
      return {"content_b64": base64.b64encode(whole[:300] if fields["path"].endswith("aaa") else whole[300:]).decode()}

    with mock.patch.object(container, "relay", relay), mock.patch("sys.stdout", new_callable=io.StringIO) as out:
      render.main(["/app/big.pdf", "1", ""])
      self.assertIn("data", json.loads(out.getvalue()))
      self.assertEqual(asked[-1], "exec")  # the parts are removed
      out.truncate(0), out.seek(0)
      render.main(["/app/big.pdf", "7"])
      self.assertIn("does not exist", json.loads(out.getvalue())["error"])


if __name__ == "__main__":
  unittest.main()
