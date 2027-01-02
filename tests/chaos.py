"""A model server that fails on purpose, on this machine only.

It speaks Chat Completions and the interfaces of Claude and Gemini, whichever a request
is for. `Server(rule)` asks `rule(number, body)` what to do with each one. The
conversation is in `body["messages"]` for all three:

    {"say": "text"}                       answer
    {"write": {"out/a.csv": "1"}}         call the `write` tool
    {"call": ["read", {"path": "a.csv"}]} call this tool
    {"status": 429, "error": "text"}      refuse with this HTTP status
    {"cut": True}                         break off in the middle of the answer
    {"drop": True}                        close the connection without an answer
    {"hang": 9}                           take the request, then stay silent this long
    {"hang": 9, "say": "text"}            the same in the middle of the answer
    {"say": "text", "stop": "length"}     answer until the reply is full
    {"stop": "refusal"}                   end for this reason, in the words of the interface
    {"thinks": "text"}                    think until the reply is full
    {"signs": "mark", ...}                begin with a thought that is signed so (Claude only)
    {"thinks": "text", "stop": "stop"}    send the whole answer as thinking
"""

import hashlib
import http.server
import json
import threading

# What stands in a conversation, as JSON, once a tool has replied
TOOL_REPLIES = ('"role": "tool"', '"type": "tool_result"', '"functionResponse"')


def signature(body, n):
  """What a thought in message `n` is signed for: the tools, the system prompt and all messages before it."""
  def bare(value):
    if isinstance(value, dict):
      return {k: bare(v) for k, v in value.items() if k != "cache_control"}
    if isinstance(value, list):
      return [bare(v) for v in value if not (isinstance(v, dict) and v.get("type") == "thinking")]
    return value
  before = [[m["role"], [{"type": "text", "text": m["content"]}] if isinstance(m["content"], str) else m["content"]] for m in body["messages"][:n]]
  return hashlib.sha1(json.dumps(bare([body.get("system"), body.get("tools"), before]), sort_keys=True).encode()).hexdigest()


class Chat:
  """Chat Completions, for all models but the two below."""

  def __init__(self, body):
    self.body, self.blocks, self.open = body, 0, False

  def error(self, status, text):
    return {"error": {"message": text, "code": status}}

  def level(self):
    """Returns how much the request wants the model to think."""
    return self.body.get("reasoning_effort")

  def chunk(self, delta, finish=None, **more):
    choice = {"index": 0, "delta": delta, "finish_reason": finish}
    return {"id": "x", "object": "chat.completion.chunk", "created": 0, "model": "fake", "choices": [choice], **more}

  def start(self):
    return []

  def text(self, text):
    return [self.chunk({"role": "assistant", "content": text})]

  def thought(self, text):
    return [self.chunk({"role": "assistant", "content": None, "reasoning_content": text})]

  def calls(self, calls):
    return [self.chunk({"tool_calls": [
        {"index": n, "id": name, "type": "function", "function": {"name": tool, "arguments": json.dumps(given)}}
        for n, (name, tool, given) in enumerate(calls)]})]

  def end(self, reason, tokens):
    usage = {"prompt_tokens": 100, "completion_tokens": tokens, "total_tokens": 100 + tokens}
    return [self.chunk({}, {"calls": "tool_calls"}.get(reason, reason), usage=usage), "[DONE]"]


class Claude(Chat):
  """Anthropic's Messages."""

  def error(self, status, text):
    kind = {429: "rate_limit_error", 529: "overloaded_error", 400: "invalid_request_error"}.get(status, "api_error")
    return {"type": "error", "error": {"type": kind, "message": text}}

  def level(self):
    return self.body.get("output_config", {}).get("effort")

  def start(self):
    return [{"type": "message_start", "message": {
        "id": "x", "type": "message", "role": "assistant", "model": self.body["model"], "content": [],
        "stop_reason": None, "usage": {"input_tokens": 100, "output_tokens": 1}}}]

  def close(self):
    if not self.open:
      return []
    self.open, self.blocks = False, self.blocks + 1
    return [{"type": "content_block_stop", "index": self.blocks - 1}]

  def block(self, block, delta):
    self.open = True
    return [{"type": "content_block_start", "index": self.blocks, "content_block": block},
            {"type": "content_block_delta", "index": self.blocks, "delta": delta}]

  def text(self, text):
    delta = {"type": "text_delta", "text": text}
    if self.open:
      return [{"type": "content_block_delta", "index": self.blocks, "delta": delta}]
    return self.block({"type": "text", "text": ""}, delta)

  def thought(self, text):
    return self.block({"type": "thinking", "thinking": "", "signature": ""}, {"type": "thinking_delta", "thinking": text}) + self.close()

  def signed(self, mark):
    first, second = self.block({"type": "thinking", "thinking": "", "signature": ""}, {"type": "thinking_delta", "thinking": "Hm."})
    return [first, second, {**second, "delta": {"type": "signature_delta", "signature": mark}}] + self.close()

  def calls(self, calls):
    events = self.close()
    for name, tool, given in calls:
      events += self.block({"type": "tool_use", "id": name, "name": tool, "input": {}},
                           {"type": "input_json_delta", "partial_json": json.dumps(given)}) + self.close()
    return events

  def end(self, reason, tokens):
    reason = {"stop": "end_turn", "calls": "tool_use", "length": "max_tokens"}.get(reason, reason)
    return [*self.close(), {"type": "message_delta", "delta": {"stop_reason": reason}, "usage": {"output_tokens": tokens}},
            {"type": "message_stop"}]


class Gemini(Chat):
  """Google's generateContent."""

  def error(self, status, text):
    kind = {429: "RESOURCE_EXHAUSTED", 503: "UNAVAILABLE", 400: "INVALID_ARGUMENT"}.get(status, "INTERNAL")
    return {"error": {"code": status, "message": text, "status": kind}}

  def level(self):
    return self.body.get("generationConfig", {}).get("thinkingConfig", {}).get("thinkingLevel")

  def chunk(self, *parts, **more):
    return {"candidates": [{"index": 0, "content": {"role": "model", "parts": list(parts)}, **more}], "modelVersion": "fake",
            "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 10, "totalTokenCount": 110}}

  def text(self, text):
    return [self.chunk({"text": text})]

  def thought(self, text):
    return [self.chunk({"text": text, "thought": True})]

  def calls(self, calls):
    return [self.chunk({"functionCall": {"name": tool, "args": given}}) for _, tool, given in calls]

  def end(self, reason, tokens):
    reason = {"stop": "STOP", "calls": "STOP", "length": "MAX_TOKENS"}.get(reason, reason)
    return [self.chunk(finishReason=reason)]


SPOKEN = {"/chat/completions": Chat, "/messages": Claude, ":streamGenerateContent": Gemini}


class Server:

  def __init__(self, rule):
    self.rule, self.bodies, self.levels, self.lock = rule, [], [], threading.Lock()
    self.over = threading.Event()
    outer = self

    class Handler(http.server.BaseHTTPRequestHandler):
      protocol_version = "HTTP/1.1"

      def log_message(self, *_):
        pass

      def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        path = self.path.split("?")[0]
        speaker = next(kind for end, kind in SPOKEN.items() if path.endswith(end))(body)
        body.setdefault("messages", body.get("contents"))
        with outer.lock:
          number = len(outer.bodies)
          outer.bodies.append(body)
          outer.levels.append(speaker.level())
        outer.act(self, speaker, outer.rule(number, body))

    self.http = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    self.http.daemon_threads = True
    self.url = f"http://127.0.0.1:{self.http.server_address[1]}/v1"

  def __enter__(self):
    threading.Thread(target=self.http.serve_forever, daemon=True).start()
    return self

  def __exit__(self, *_):
    self.over.set()
    self.http.shutdown()
    self.http.server_close()

  def act(self, request, speaker, step):
    if step.get("hang") and not step.get("say"):
      self.over.wait(step["hang"])
      step = {"drop": True}
    if step.get("drop"):
      request.close_connection = True
      request.connection.close()
      return
    if "status" in step:
      error = step["error"]
      data = json.dumps(error if isinstance(error, dict) else speaker.error(step["status"], error)).encode()
      request.send_response(step["status"])
      request.send_header("Content-Type", "application/json")
      request.send_header("Content-Length", str(len(data)))
      request.end_headers()
      request.wfile.write(data)
      return
    request.send_response(200)
    request.send_header("Content-Type", "text/event-stream")
    request.send_header("Connection", "close")
    request.end_headers()
    request.close_connection = True

    def send(events):
      for event in events:
        name = f"event: {event['type']}\n" if "type" in event else ""
        data = event if isinstance(event, str) else json.dumps(event)
        request.wfile.write(f"{name}data: {data}\n\n".encode())
      request.wfile.flush()

    send(speaker.start())
    if "thinks" in step:
      send(speaker.thought(step["thinks"]) + speaker.end(step.get("stop", "length"), 16384))
      return
    if "signs" in step:
      send(speaker.signed(step["signs"]))
    said = step.get("say", "")
    if said:
      send(speaker.text(said[:5]))
    self.over.wait(step.get("hang", 0))
    if step.get("cut") or step.get("hang"):
      request.connection.close()
      return
    if said[5:]:
      send(speaker.text(said[5:]))
    calls = [("write", {"path": path, "content": content}) for path, content in step.get("write", {}).items()]
    calls += [step["call"]] if "call" in step else []
    if calls:
      send(speaker.calls([(f"call_{id(step)}_{n}", tool, given) for n, (tool, given) in enumerate(calls)]))
    send(speaker.end("calls" if calls else step.get("stop", "stop"), 10))
