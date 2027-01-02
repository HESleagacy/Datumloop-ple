"""The whole harness with the real Pi, and a model server that fails on purpose.

No model and no network: the server is `chaos.Server`, on this machine. Needs Pi, from
`npm ci` in this folder, or its path in PI_FOR_TESTS. Without it the tests are skipped.
"""

import json
import os
import pathlib
import re
import time
import unittest
from unittest import mock

from tests import chaos
from tests.support import ROOT, TaskCase

import harness

PI = os.environ.get("PI_FOR_TESTS") or str(ROOT / "node_modules" / ".bin" / "pi")
# What LiteLLM passes on when Vertex AI limits the tokens per minute
QUOTA = {"status": 429, "error": "litellm.RateLimitError: Quota exceeded for aiplatform.googleapis.com/"
                                 "online_prediction_input_tokens_per_minute_per_base_model."}
DOWN = {"status": 503, "error": "overloaded"}
DEGRADED = {"status": 400, "error": {"status": 400, "detail": "Function id 'x': DEGRADED function cannot be invoked"}}
REFUSED = {"status": 400, "error": "messages.2: the arguments of a tool call are not valid JSON"}
DONE = "All done. The result is in out/result.csv."
# Models of the contest and the setting that holds the address of each, a development model, and one that
# nobody told the harness about
MODELS = {
    "claude-opus-5-5": "ANTHROPIC_BASE_URL", "claude-opus-5-6": "ANTHROPIC_BASE_URL", "claude-sonnet-5-6": "ANTHROPIC_BASE_URL",
    "gemini-helium": "GOOGLE_GEMINI_BASE_URL", "gemini-3.8-flash": "GOOGLE_GEMINI_BASE_URL",
    "gemini-4-neon": "GOOGLE_GEMINI_BASE_URL", "glm-5.2": "MODEL_BASE_URL", "gpt-oss-120b": "MODEL_BASE_URL",
    "nvidia/nemotron-3.5-super-vl-120b-a12b": "MODEL_BASE_URL", "someone/else": "MODEL_BASE_URL"}


@unittest.skipUnless(pathlib.Path(PI).exists(), "Pi is not installed")
class Chaos(TaskCase):

  def setUp(self):
    super().setUp()
    fast = {"maxRetries": 2, "baseDelayMs": 50, "maxAgentDelayMs": 200}
    for name, value in (("PI", PI), ("SETTINGS", {**harness.SETTINGS, "retry": fast}), ("OUTAGE_WAITS_SEC", (0.2,)),
                        ("SILENCE_SHARE", 0), ("SILENCE_MIN_SEC", 1)):
      self.addCleanup(setattr, harness, name, getattr(harness, name))
      setattr(harness, name, value)

  async def solve(self, fails, model="nvidia/nemotron-3.5-super-vl-120b-a12b", seconds=9000, check=False, critic=False):
    """Plays a model that writes the file and then says so, except where `fails` has a say.

    The other parts are as in submission.yaml. `critic` has the table read as if it were a memo.
    """
    def rule(number, body):
      said = json.dumps(body["messages"])
      failure = fails(number, body, said)
      if failure:
        return failure
      if harness.PROBE in said:
        return {"say": "READY"}
      if any(sign in said for sign in chaos.TOOL_REPLIES):
        return {"say": DONE}
      return {"say": "I will write it.", "write": {"out/result.csv": "a\n1\n"}}

    switches = dict(re.findall(r'^  (HPLE_\w+): "([01])"$', (ROOT / "submission.yaml").read_text(), re.M))
    os.environ.update(switches, HPLE_SELF_CHECK=str(int(check)), MODEL_NAME=model)

    async def is_letter(_):
      return critic

    for name in set(MODELS.values()):
      os.environ.pop(name, None)
    with chaos.Server(rule) as server:
      os.environ.update(MODEL_BASE_URL=server.url, ANTHROPIC_API_KEY="none", GEMINI_API_KEY="none")
      own = MODELS.get(model, "MODEL_BASE_URL")
      if own != "MODEL_BASE_URL":
        os.environ[own] = server.url.removesuffix("/v1")
      session = self.session("Write out/result.csv.", seconds)
      with mock.patch.object(harness.Supervisor, "is_letter", is_letter):
        answer = await harness.solve(session)
    self.levels, self.logs = server.levels, session.logs
    self.assertTrue((self.workdir / "out" / "result.csv").exists())
    self.assertEqual(answer, DONE)
    return json.loads(re.search(r"harness-ple: (.*)", session.logs)[1]), server.bodies

  async def test_short_failures_stay_inside_the_session(self):
    for failure in (QUOTA, DOWN, DEGRADED, {"drop": True}, {"cut": True, "say": "I will"},
                    {"hang": 60}, {"hang": 60, "say": "I will"}):
      with self.subTest(failure):
        tally, _ = await self.solve(lambda number, *_: failure if number in (0, 2) else None)
        self.assertEqual((tally["passes"], tally["auto_retry_start"], tally.get("outages")), (1, 2, None))

  async def test_what_the_model_is_told_and_shown(self):
    steps = [["bash", {"command": "echo FIRST; seq 1 30000; exit 3"}], ["write", {"path": "out/result.csv", "content": "a\n1\n"}],
             ["edit", {"path": "out/result.csv", "edits": [{"oldText": "1", "newText": "2"}]}]]
    def act(_, body, said):
      done = sum(m["role"] == "tool" for m in body["messages"])
      return {"call": steps[done]} if done < len(steps) else None
    _, bodies = await self.solve(act)
    system = json.dumps(next(m for m in bodies[0]["messages"] if m["role"] in ("system", "developer")))
    self.assertIn("You work alone", system)
    self.assertIn("edits[].oldText must match exactly", system)
    for words in ("coding assistant", "Pi documentation", "PI_*"):
      self.assertNotIn(words, system)
    shown = [json.dumps(m["content"]) for b in bodies for m in b["messages"] if m["role"] == "tool"]
    self.assertTrue(any("FIRST" in t and "29999" in t and "code 3" in t for t in shown))
    self.assertTrue(any("Changed lines" in t and "+2 2" in t for t in shown))

  async def test_a_long_outage(self):
    for first in (0, 1):  # from the first request on, or from the second
      with self.subTest(first):
        began = time.monotonic()
        tally, bodies = await self.solve(lambda number, *_: DOWN if number >= first and time.monotonic() - began < 8 else None)
        self.assertGreaterEqual(tally["outages"], 1)
        self.assertGreater(tally["lost_sec"], 3)
        self.assertEqual(tally["unsteady"], 1)
        task = sum("Write out/result.csv." in json.dumps(m) for m in bodies[-1]["messages"])
        self.assertEqual(task, 1)  # there, and not sent again after each failure

  async def test_a_conversation_too_large_for_the_rate_limit(self):
    tally, _ = await self.solve(lambda _, body, said: QUOTA if '"role": "tool"' in said and "fresh start" not in said else None)
    self.assertEqual((tally["restarts"], tally.get("plain")), (1, None))

  async def test_a_conversation_that_is_refused(self):
    tally, _ = await self.solve(lambda _, body, said: REFUSED if '"role": "tool"' in said and "fresh start" not in said else None)
    self.assertEqual((tally["restarts"], tally.get("plain")), (1, None))

  async def test_a_thinking_level_that_is_refused(self):
    tally, bodies = await self.solve(lambda _, body, said: REFUSED if "reasoning_effort" in body else None)
    self.assertEqual((tally["plain"], tally.get("restarts")), (1, None))
    self.assertNotIn("reasoning_effort", bodies[-1])

  async def test_a_tool_that_is_refused(self):
    tally, _ = await self.solve(lambda _, body, said: REFUSED if "tools" in body and "reasoning_effort" in body else None)
    self.assertEqual((tally["plain"], tally.get("restarts")), (1, None))

  async def test_a_reader_of_memos(self):
    down = [DOWN] * 4  # longer than Pi repeats a request by itself
    look = {"call": ["read", {"path": "out/result.csv"}]}
    def second(_, body, said):
      if harness.PROBE in said or "An engineer has finished the task" not in said:
        return None
      if "a\\n1" not in said:
        return look
      return down.pop() if down else {"say": "1. It is 1, and it should be 2."}

    tally, bodies = await self.solve(second, critic=True)
    self.assertEqual((tally["critics"], tally["critic_points"], tally["critic_undone"]), (1, 1, 0))
    self.assertEqual((tally["outages"], tally.get("restarts")), (1, None))
    texts = [json.dumps(b["messages"]) for b in bodies]
    reads = next(n for n, t in enumerate(texts) if "An engineer has finished the task" in t)
    tools = {tool["function"]["name"] for tool in bodies[reads]["tools"]}
    self.assertIn("bash", tools)
    self.assertFalse(tools & {"write", "edit"})
    self.assertNotIn("I will write it.", texts[reads])  # a conversation of its own
    self.assertIn("it should be 2", texts[-1])  # the engineer hears of it
    self.assertIn("I will write it.", texts[-1])  # in the first session

  async def test_the_same_for_every_model(self):
    # The model that this harness was developed with may not be the only one it works for. One script, with a
    # reply that gets too long, has to end the same way with all of them.
    for critic, passes in ((False, 3), (True, 4)):
      for model in MODELS:
        (self.workdir / "out/result.csv").unlink(missing_ok=True)
        cuts = ["work"]

        def rule(_, body, said):
          if harness.PROBE in said:
            return None
          if "An engineer has finished the task" in said:
            return {"say": "1. It is 1, and it should be 2."}
          return {"say": "Let me think about", "stop": "length"} if cuts and cuts.pop() else None

        with self.subTest((model, critic)):
          tally, _ = await self.solve(rule, model=model, check=True, critic=critic)
          names = "passes resumes critics self_checks tools outages unsteady"
          self.assertEqual({name: tally.get(name, 0) for name in names.split()}, {
              "passes": passes, "resumes": 1, "critics": int(critic), "self_checks": int(not critic), "tools": 1, "outages": 0, "unsteady": 0})

  async def test_what_the_newest_models_refuse(self):
    # Rules from Anthropic's and Google's pages, as far as a request shows them, at the level of submission.yaml
    self.addCleanup(setattr, harness, "THINKING", harness.THINKING)
    harness.THINKING = re.search(r'HPLE_THINKING: "(\w+)"', (ROOT / "submission.yaml").read_text())[1]
    for model in ("claude-opus-5-5", "claude-opus-5-6", "claude-sonnet-5-6", "gemini-4-neon", "gemini-helium", "gemini-3.8-flash"):
      with self.subTest(model):
        (self.workdir / "out/result.csv").unlink(missing_ok=True)
        _, bodies = await self.solve(lambda *_: None, model=model, check=True)
        for body in bodies:
          if "contents" in body:
            self.assertEqual(body["generationConfig"]["thinkingConfig"]["thinkingLevel"], "HIGH")
            self.assertNotIn("thinkingBudget", body["generationConfig"]["thinkingConfig"])
            continue
          self.assertEqual((body["thinking"]["type"], body["output_config"]["effort"]), ("adaptive", "high"))
          self.assertFalse({"temperature", "top_p", "top_k", "tool_choice"} & set(body))
          self.assertNotEqual(body["messages"][-1]["role"], "assistant")
          self.assertEqual(body["max_tokens"], 128000)

  async def test_thoughts_of_a_changed_conversation(self):
    # A server that signs each thought for what came before it, and refuses it after a change, as Claude does
    def thoughts(body):
      return [(n, b) for n, m in enumerate(body["messages"]) if isinstance(m["content"], list) for b in m["content"] if b["type"] == "thinking"]

    def rule(_, body, said):
      for n, block in thoughts(body):
        if block["signature"] != chaos.signature(body, n):
          return {"status": 400, "error": f"messages.{n}.content.0: Invalid `signature` in `thinking` block. It is bound to a different conversation."}
      signed = {"signs": chaos.signature(body, len(body["messages"]))}
      calls = said.count('"type": "tool_result"')
      if calls == 1 or calls == 2 and "handed in, test" in said:
        return {**signed, "call": ["read", {"path": "out/result.csv"}]}
      return {**signed, "say": DONE} if calls else {**signed, "write": {"out/result.csv": "a\n1\n"}}

    argv, began = harness.Agent.argv, []

    def changed(agent, *given, **more):  # as if the tools or the system prompt were others in the second turn
      began.append(1)
      return [*argv(agent, *given, **more)[:-1], f"Turn {len(began)}"]

    for changes, left in ((False, 4), (True, 1)):
      with self.subTest(changes), mock.patch.object(harness.Agent, "argv", changed if changes else argv):
        (self.workdir / "out/result.csv").unlink(missing_ok=True)
        tally, bodies = await self.solve(rule, model="claude-opus-5-6", check=True)
        self.assertEqual([tally.get(n) for n in ("passes", "resumes", "restarts", "plain", "auto_retry_start")], [2, None, None, None, None])
        self.assertEqual((len(bodies), len(thoughts(bodies[-1]))), (5, left))

  async def test_a_reply_that_the_provider_stops(self):
    # A filter stops the first reply of the work. That is no outage.
    for model, reason in (("gemini-4-neon", "RECITATION"), ("claude-opus-5-5", "refusal"), ("glm-5.2", "content_filter")):
      with self.subTest(model):
        (self.workdir / "out/result.csv").unlink(missing_ok=True)
        first = [{"say": "I will", "stop": reason}]
        tally, bodies = await self.solve(lambda _, body, said: first.pop() if first and harness.PROBE not in said else None, model=model)
        self.assertEqual([tally.get(n, 0) for n in ("resumes", "restarts", "outages", "unsteady")], [1, 0, 0, 0])
        self.assertIn("did not let your last reply through", json.dumps(bodies[-1]["messages"]))

  async def test_a_session_in_which_every_reply_is_stopped(self):
    def rule(_, body, said):
      stuck = any(sign in said for sign in chaos.TOOL_REPLIES) and "fresh start" not in said
      return {"stop": "MALFORMED_FUNCTION_CALL"} if stuck else None

    tally, bodies = await self.solve(rule, model="gemini-4-neon")
    self.assertEqual((tally["restarts"], tally.get("outages"), tally["unsteady"]), (1, None, 0))
    self.assertIn("cannot be continued", json.dumps(bodies[-1]["messages"]))  # and not that its replies were too long

  async def test_failures_in_the_words_of_each_interface(self):
    google = "Quota exceeded for quota metric 'Generate Content API requests per minute' and limit 'per minute'"
    for model, failure in (("claude-opus-5-5", {"status": 529, "error": "Overloaded"}), ("gemini-3.8-flash", {"status": 429, "error": google}),
                           ("gemini-4-neon", {"status": 503, "error": "The model is overloaded. Please try again later."}),
                           ("claude-opus-5-5", {"cut": True, "say": "I will"}), ("gemini-4-neon", {"cut": True, "say": "I will"})):
      with self.subTest((model, failure)):
        tally, _ = await self.solve(lambda number, *_: failure if number in (0, 2) else None, model=model)
        self.assertEqual((tally["passes"], tally["auto_retry_start"], tally.get("outages")), (1, 2, None))

  async def test_a_model_that_never_answers(self):
    self.addCleanup(setattr, harness, "MAX_OUTAGE_SEC", harness.MAX_OUTAGE_SEC)
    harness.MAX_OUTAGE_SEC = 1
    with self.assertRaisesRegex(RuntimeError, "before the model answered"):
      await self.solve(lambda *_: DOWN, seconds=None)


if __name__ == "__main__":
  unittest.main()
