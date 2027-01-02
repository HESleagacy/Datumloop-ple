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

"""Turns a PDF page, a scan or a photo of the task into a picture to look at.

Many task containers have no program that can draw a PDF page, so a model that
can see still cannot look at a drawing. This runs in the serve container: it
fetches the file through the relay, renders one page, or a part of it at a
higher scale, and prints JSON for the `view_page` tool in guide.ts.

    TASK_RELAY_URL=... python render.py PATH [PAGE] [X0,Y0,X1,Y1]

The region is given in fractions of the page, from its top left corner.
"""

from __future__ import annotations

import base64
import io
import sys

from PIL import Image
import pypdfium2

import container

LONG_EDGE = 2000  # pixels; providers shrink or refuse larger pictures
MAX_SCALE = 600 / 72  # PDF units are 1/72 inch
MAX_PICTURE = 1_500_000  # bytes; a larger PNG is sent as a JPEG
Image.MAX_IMAGE_PIXELS = 400_000_000  # large scans are normal here


def parse_region(text: str) -> tuple[float, float, float, float]:
  """Reads "x0,y0,x1,y1"; an empty text is the whole page."""
  if not text.strip():
    return 0.0, 0.0, 1.0, 1.0
  try:
    x0, y0, x1, y1 = (float(v) for v in text.split(","))
  except ValueError:
    raise ValueError("region is four numbers: x0,y0,x1,y1") from None
  if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1):
    raise ValueError(
        "region is in fractions of the page, from the top left corner, with"
        " x0 < x1 and y0 < y1, such as 0.5,0,1,0.5 for the top right quarter"
    )
  return x0, y0, x1, y1


def render(
    data: bytes, page: int = 1, region: str = ""
) -> tuple[bytes, str, str]:
  """Renders one page of a PDF, or an image file.

  Args:
    data: The file's bytes.
    page: Page number, from 1. An image file such as a TIFF can have several.
    region: The part to show, as `parse_region` reads it.

  Returns:
    The picture, its MIME type, and a line that says what it shows.

  Raises:
    ValueError: If the file, the page or the region is not usable.
  """
  x0, y0, x1, y1 = parse_region(region)
  if b"%PDF-" in data[:1024]:
    try:
      document = pypdfium2.PdfDocument(data)
    except pypdfium2.PdfiumError as exc:
      raise ValueError(f"the PDF cannot be opened: {exc}") from None
    pages = len(document)
    _check_page(page, pages)
    document.init_forms()
    sheet = document[page - 1]
    width, height = sheet.get_size()
    long_edge = max(width * (x1 - x0), height * (y1 - y0))
    scale = min(LONG_EDGE / long_edge, MAX_SCALE)
    crop = (width * x0, height * (1 - y1), width * (1 - x1), height * y0)
    picture = sheet.render(scale=scale, crop=crop).to_pil()
    size = f"{width / 72:.1f} x {height / 72:.1f} in, {scale * 72:.0f} dpi"
  else:
    try:
      image = Image.open(io.BytesIO(data))
      pages = getattr(image, "n_frames", 1)
      _check_page(page, pages)
      image.seek(page - 1)
      width, height = image.size
      box = (int(width * x0), int(height * y0), round(width * x1),
             round(height * y1))
      picture = image.crop(box)
    except ValueError:
      raise
    except Exception as exc:  # pylint: disable=broad-except
      raise ValueError(
          f"not a PDF or a picture this tool can open ({type(exc).__name__})"
      ) from None
    size = f"{width} x {height} pixels"
  if picture.mode not in ("RGB", "L"):
    # Transparent parts would turn black, which hides black lines.
    layer = picture.convert("RGBA")
    picture = Image.new("RGB", layer.size, "white")
    picture.paste(layer, mask=layer.getchannel("A"))
  picture.thumbnail((LONG_EDGE, LONG_EDGE), Image.Resampling.LANCZOS)
  out, mime = io.BytesIO(), "image/png"
  picture.save(out, "PNG", optimize=True)
  if out.tell() > MAX_PICTURE:
    out, mime = io.BytesIO(), "image/jpeg"
    picture.save(out, "JPEG", quality=85)
  shown = f"region {region}" if region.strip() else "whole page"
  return out.getvalue(), mime, f"Page {page} of {pages}, {size}, {shown}."


def _check_page(page: int, pages: int) -> None:
  if not 1 <= page <= pages:
    raise ValueError(f"the file has {pages} page(s), so page {page} does not exist")


def main(argv: list[str]) -> int:
  path, page, region = (argv + ["1", ""][len(argv) - 1 :])[:3]

  def work() -> dict:
    data, mime, note = render(container.fetch(path), int(page), region)
    return {"data": base64.b64encode(data).decode(), "mime": mime, "note": note}

  return container.answer(work)


if __name__ == "__main__":
  sys.exit(main(sys.argv[1:]))
