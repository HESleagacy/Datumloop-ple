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

"""Files of the task container, for the tools that run in the serve container.

    TASK_RELAY_URL=... python container.py PATH

prints JSON with the file's content, for the upload marks that guide.ts fills in.
"""

from __future__ import annotations

import base64
import json
import os
import shlex
import sys
import urllib.request
import uuid

MAX_FILE = 200_000_000  # bytes
PART = 9_000_000  # bytes; a read through the relay returns at most 10 MB


def relay(route: str, **fields) -> dict:
  """Sends one request to the task container and returns its answer."""
  request = urllib.request.Request(
      f"{os.environ['TASK_RELAY_URL']}/{route}",
      json.dumps(fields).encode(),
      {"Content-Type": "application/json"},
  )
  # The relay is on this machine, so a proxy must not get the request.
  opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
  with opener.open(request, timeout=300) as answer:
    result = json.load(answer)
  if result.get("ok") is False:
    raise ValueError(result.get("error") or "the request failed")
  return result


def fetch(path: str) -> bytes:
  """Reads a file of the task container, in parts if it is large."""
  result = relay("read_file", path=path)
  if not result.get("truncated"):
    return base64.b64decode(result["content_b64"])
  if (result.get("size") or 0) > MAX_FILE:
    raise ValueError(f"the file has {result['size']} bytes, too many to show")
  prefix = f"/tmp/.view-{uuid.uuid4().hex}."
  try:
    split = relay(
        "exec",
        command=f"split -b {PART} -a 3 -- {shlex.quote(path)} {prefix}"
        f" && ls {prefix}*",
        timeout_sec=120,
    )
    if split.get("exit_code") != 0:
      raise ValueError("the file is too large to read at once")
    return b"".join(
        base64.b64decode(relay("read_file", path=part)["content_b64"])
        for part in split["output"].split()
    )
  finally:
    relay("exec", command=f"rm -f {prefix}*", timeout_sec=30)


def expendable() -> None:
  """Has the system end this program first if memory runs out, not the harness.

  Both share the memory of one container, and a large model or drawing can take
  many times its size.
  """
  try:
    with open("/proc/self/oom_score_adj", "w", encoding="ascii") as file:
      file.write("1000")
  except OSError:
    pass  # not on Linux


def answer(work) -> int:
  """Prints what `work()` returns as JSON, or why it failed."""
  expendable()
  try:
    result = work()
  except (ValueError, OSError) as exc:
    result = {"error": str(exc)}
  print(json.dumps(result))
  return 0


if __name__ == "__main__":
  sys.exit(
      answer(lambda: {"data": base64.b64encode(fetch(sys.argv[1])).decode()})
  )
