"""A task container and a Pi, both played by this machine. No model, no Docker.

`FakeSession` runs commands in a temporary folder. `pi` below is a script that
stands in for Pi: each time it is started it plays the next step of a scenario,
writing files and printing the JSON events Pi would.
"""

import base64
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
import zipfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "parts"), str(ROOT / "tools")]
try:
  import websockets  # noqa: F401
except ImportError:  # only taskbridge's server needs it, which no test starts
  for name in ("websockets", "websockets.asyncio", "websockets.asyncio.server", "websockets.exceptions"):
    sys.modules[name] = types.ModuleType(name)
  sys.modules["websockets.asyncio.server"].serve = None
  sys.modules["websockets.exceptions"].ConnectionClosed = type("ConnectionClosed", (Exception,), {})

if sys.version_info < (3, 10):  # the starter needs 3.10; macOS comes with 3.9
  class _Folder(tempfile.TemporaryDirectory):

    def __init__(self, *args, ignore_cleanup_errors=False, **kwargs):
      super().__init__(*args, **kwargs)

  tempfile.TemporaryDirectory = _Folder

import harness  # noqa: E402
import taskbridge  # noqa: E402

PI = r'''
import json, os, pathlib, re, sys, time
home = pathlib.Path(os.environ["FAKE_PI"])
if "--list-models" in sys.argv:
  sys.exit()
prompt = sys.stdin.read()
def emit(**event):
  print(json.dumps(event), flush=True)
def fail(error, **more):
  emit(type="message_end", message={"role": "assistant", "content": [], "stopReason": "error", "errorMessage": error, **more})
def play(step):
  for n, text in enumerate(step["say"] if isinstance(step.get("say"), list) else [step["say"]] if "say" in step else []):
    emit(type="message_end", message={"role": "assistant", "content": [{"type": "text", "text": text}],
         "stopReason": step.get("stop", "stop"), "usage": {"input": 10, "output": 5, "cacheRead": 7}})
  if "thinks" in step:
    emit(type="message_end", message={"role": "assistant", "content": [{"type": "thinking", "thinking": step["thinks"]}],
         "stopReason": step.get("stop", "stop")})
  if "fails" in step:
    fail(step["fails"])
  if "blocked" in step:  # with what it wrote until then
    fail("Provider stopped with: X", rawStopReason="X", content=[{"type": "text", "text": step["blocked"]}])
  time.sleep(step.get("sleep", 0))
  sys.exit(step.get("exit", 0))
if "--no-tools" in sys.argv:  # the small request for one word
  answers = json.loads((home / "probes.json").read_text())
  (home / "probes.json").write_text(json.dumps(answers[1:]))
  if answers and answers[0] == "silence":
    time.sleep(60)
  elif answers and answers[0]:
    fail(answers[0])
  else:
    emit(type="message_end", message={"role": "assistant", "content": [{"type": "text", "text": "READY"}], "stopReason": "stop"})
  sys.exit()
starts = home / "starts.jsonl"
number = len(starts.read_text().splitlines()) if starts.exists() else 0
with open(starts, "a") as f:
  f.write(json.dumps({"argv": sys.argv[1:], "prompt": prompt, 
                      "models": pathlib.Path(os.environ["PI_CODING_AGENT_DIR"], "models.json").read_text(),
                      "env": {k: v for k, v in os.environ.items() if k.startswith("HPLE_")}}) + "\n")
steps = json.loads((home / "scenario.json").read_text())
step = steps[number] if number < len(steps) else {"say": "nothing more to do"}
for path, content in step.get("write", {}).items():
  path = pathlib.Path(os.environ["TASK_WORKDIR"], path)
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_bytes(bytes.fromhex(content["hex"]) if isinstance(content, dict) else content.encode())
play(step)
'''
# macOS has a different stat; Linux containers have this one.
STAT = r'''
import os, sys
for path in sys.argv[3:]:
  s = os.stat(path)
  print(s.st_size, int(s.st_mtime), path)
'''


def script(path: pathlib.Path, body: str) -> None:
  path.write_text(f"#!{sys.executable}\n{body}")
  path.chmod(0o755)


class FakeSession(taskbridge.Session):
  """A `Session` whose requests act on a local folder."""

  timed_out = False  # whether the next commands run into their time limit

  def __init__(self, workdir: pathlib.Path, bin_dir: pathlib.Path, instruction: str, seconds=None):
    limits = {"agent_timeout_sec": seconds} if seconds else {}
    super().__init__(None, {"instruction": instruction, "workdir": str(workdir), "limits": limits})
    self.bin_dir, self.sent = bin_dir, []

  async def send(self, message):
    self.sent.append(message)

  async def request(self, kind, **fields):
    if kind == "write_file":
      path = pathlib.Path(self.workdir, fields["path"])
      path.parent.mkdir(parents=True, exist_ok=True)
      with open(path, "ab" if fields["append"] else "wb") as f:
        f.write(base64.b64decode(fields["content_b64"]))
      return {"ok": True, "size": path.stat().st_size}
    if kind == "exec":
      env = {**os.environ, "PATH": f"{self.bin_dir}:{os.environ['PATH']}"}
      ran = subprocess.run(["bash", "-c", fields["command"]], cwd=self.workdir, env=env, capture_output=True, text=True)
      return {"ok": True, "exit_code": ran.returncode, "output": ran.stdout + ran.stderr, "timed_out": self.timed_out}
    if kind == "read_file":
      try:
        data = pathlib.Path(self.workdir, fields["path"]).read_bytes()
      except OSError as exc:
        return {"ok": False, "error": str(exc)}
      return {"ok": True, "content_b64": base64.b64encode(data).decode(), "size": len(data)}
    raise AssertionError(f"unexpected request {kind}")

  @property
  def logs(self) -> str:
    return "\n".join(m["text"] for m in self.sent if m["type"] == "log")


class TaskCase(unittest.IsolatedAsyncioTestCase):
  """Gives each test an empty workdir, and `solve` with a scripted Pi."""

  surprised = False  # whether an extra of the harness may fail in this test

  def setUp(self):
    # Not the system's temporary folder: the gate does not watch /tmp or /var.
    self.folder = pathlib.Path(tempfile.mkdtemp(prefix=".test-", dir=ROOT))
    self.addCleanup(shutil.rmtree, self.folder)
    self.workdir, self.bin = self.folder / "app", self.folder / "bin"
    self.workdir.mkdir()
    self.bin.mkdir()
    script(self.bin / "pi", PI)
    if sys.platform == "darwin":
      script(self.bin / "stat", STAT)
    saved = dict(os.environ)
    self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
    for name in list(os.environ):
      if name.startswith(("HPLE_", "ANTHROPIC_", "GOOGLE_GEMINI")):
        del os.environ[name]
    os.environ.update(FAKE_PI=str(self.folder), HOME=str(self.folder), MODEL_NAME="test-model",
                      MODEL_BASE_URL="http://127.0.0.1:9/v1", MODEL_API_KEY="none")
    scratch = str(self.folder / "tmp")
    for name, value in (("PI", str(self.bin / "pi")), ("RESUME_WAITS_SEC", (0,)), ("OUTAGE_WAITS_SEC", (0,)),
                        ("REQUIREMENTS", f"{scratch}/requirements.csv"), ("READ_DIR", f"{scratch}/documents")):
      self.addCleanup(setattr, harness, name, getattr(harness, name))
      setattr(harness, name, value)

  def session(self, instruction, seconds=None) -> FakeSession:
    return FakeSession(self.workdir, self.bin, instruction, seconds)

  async def play(self, steps, instruction="Write out/result.csv.", seconds=None, probes=(), **switches):
    """Solves a task with a scripted Pi. Returns the answer, the session and Pi's starts.

    `probes` are the failures that small requests meet, in order: "" is an answer,
    and "silence" is none at all.
    """
    for name, data in (("scenario", steps), ("probes", probes)):
      (self.folder / f"{name}.json").write_text(json.dumps(data))
    (self.folder / "starts.jsonl").unlink(missing_ok=True)
    for name, on in switches.items():
      os.environ[f"HPLE_{name.upper()}"] = "1" if on else "0"
    session = self.session(instruction, seconds)
    began = time.monotonic()
    answer = await harness.solve(session)
    self.seconds = time.monotonic() - began
    if not self.surprised:  # the harness goes on after an error of its own; a test may not
      self.assertNotIn(" failed: ", "\n".join(line for line in session.logs.splitlines() if line.startswith("harness: the ")))
    file = self.folder / "starts.jsonl"
    starts = [json.loads(line) for line in file.read_text().splitlines()] if file.exists() else []
    return answer, session, starts


def archive(files) -> bytes:
  out = io.BytesIO()
  with zipfile.ZipFile(out, "w") as z:
    for name, data in files.items():
      z.writestr(name, data)
  return out.getvalue()


def workbook(cells: str) -> bytes:
  return archive({"[Content_Types].xml": "<x/>", "xl/workbook.xml": "<x/>",
                  "xl/worksheets/sheet1.xml": f"<worksheet><sheetData><row>{cells}</row></sheetData></worksheet>"})
