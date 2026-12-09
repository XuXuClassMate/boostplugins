"""boostplugins proxy: an OpenAI-compatible proxy that spends more compute at answer time,
without changing the model.

Sits between any OpenAI client and a local OpenAI-compatible server (LM Studio, vLLM, ...):

    client -> boostplugins proxy 127.0.0.1:BOOST_PORT -> upstream 127.0.0.1:LMS_PORT

For every model the upstream serves, the proxy also lists virtual models named
"<model>@<strategy>". Choosing one applies that strategy; the plain model name is passed
through untouched.

Strategies (stdlib only, no dependencies):
  think    switch on the model's native thinking mode (Gemma 4: "<|think|>" system turn; Qwen: "/think");
           other models fall back to cot. Prefix it to combine: think-sc5, think-verify
  cot      reason step by step before the final answer
  math     plugin: the model writes a Python program, a sandbox runs it, the model answers from its output
  code     plugin: several candidate solutions (code3, code8 ... to choose) run against the request's own
           examples and tests the model writes separately; the best supported one wins; failing examples go
           back for repair. code-quick: answer with the first solution when it passes every test, else as code
  check    plugin: verifiable constraints in the request (length, commas, case, JSON...) are checked by code
  auto     picks check / code / math / cot for each request
  sc<N>    self-consistency: N independent reasoned answers (temperature 0.7), majority vote on the final answer;
           for open-ended questions the model itself picks the answer most consistent with the others
  verify   draft -> the model checks the draft for errors -> final corrected answer

Environment: BOOST_PORT (default 1235), LMS_URL (default http://127.0.0.1:1234), BOOST_STRATEGIES (default
"auto,math,code,check,cot,sc5,think"), BOOST_PARALLEL (concurrent upstream requests per question, default 4).
"""
from __future__ import annotations

import collections
import concurrent.futures as cf
import json
import os
import re
import sys
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import _core as plugins

LMS = os.environ.get("LMS_URL", "http://127.0.0.1:1234").rstrip("/")
PORT = int(os.environ.get("BOOST_PORT", "1235"))
HOST = os.environ.get("BOOST_HOST", "127.0.0.1")
STRATEGIES = [s.strip() for s in os.environ.get("BOOST_STRATEGIES", "auto,math,code,check,cot,sc5,think").split(",") if s.strip()]
PARALLEL = int(os.environ.get("BOOST_PARALLEL", "4"))
TIMEOUT = 900

COT_SYSTEM = ("Think through the problem step by step before answering. Check each step. "
              "Finish with a line of the form: Final answer: <answer>")
VERIFY_PROMPT = ("Here is a draft answer to the user's last message.\n\n<draft>\n{draft}\n</draft>\n\n"
                 "Check the draft carefully for mistakes in reasoning, facts, calculations or code. "
                 "Then write the complete, corrected final answer for the user. "
                 "Finish with a line of the form: Final answer: <answer>")
PICK_PROMPT = ("Several independent answers to the user's last message follow.\n\n{answers}\n\n"
               "Write the single best final answer: the one most consistent with the majority and best reasoned. "
               "Finish with a line of the form: Final answer: <answer>")

FINAL_RE = re.compile(r"(?:final answer|the answer is|answer)\s*[:：]?\s*\(?([A-J])\)?(?![a-z])", re.I)
NUM_RE = re.compile(r"(?:final answer|answer)\s*[:：]?\s*\$?(-?[\d,]*\.?\d+)", re.I)
# Strip reasoning so it is not mistaken for the answer: non-harmony <think>...</think>
# blocks, and Harmony's non-final channels (analysis / commentary) with their content,
# leaving only the Harmony `final` channel's text.
THINK_RE = re.compile(
    r"<think>.*?</think>"
    r"|<\|channel\|>(?:analysis|commentary)<\|message\|>.*?<\|end\|>"
    r"|<\|start\|>\w*"
    r"|<\|channel\|>\w*<\|message\|>"
    r"|<\|channel\|>\w*"
    r"|<\|(?:end|message|return|call|constrain)\|>",
    re.S,
)


# ----------------------------------------------------------------------------------------------- upstream
def upstream(path, payload=None, method="POST"):
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(LMS + path, data=data, method=method, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return json.loads(r.read())


def complete(body, messages, **over):
    p = {k: v for k, v in body.items() if k not in ("stream", "n", "messages", "stream_options")}
    p.update(over)
    p["messages"] = messages
    p["stream"] = False
    r = upstream("/v1/chat/completions", p)
    return r["choices"][0]["message"].get("content") or "", r.get("usage", {})


def visible(text):
    return THINK_RE.sub("", text).strip()


def final_of(text):
    v = visible(text)
    m = list(FINAL_RE.finditer(v))
    if m:
        return m[-1].group(1).upper()
    m = list(NUM_RE.finditer(v))
    if m:
        return m[-1].group(1).replace(",", "")
    return None


def native_think(model, messages):
    """Messages that switch on the model's own reasoning channel, or None if we do not know how."""
    m = model.lower()
    msgs = [dict(x) for x in messages]
    if "gemma" in m:  # Gemma 4 chat template: thinking is on when the system turn starts with <|think|>
        if msgs and msgs[0].get("role") == "system":
            msgs[0]["content"] = "<|think|>\n" + msgs[0]["content"]
        else:
            msgs.insert(0, {"role": "system", "content": "<|think|>"})
        return msgs
    if "qwen" in m:  # Qwen3.x soft switch
        for x in reversed(msgs):
            if x.get("role") == "user":
                x["content"] = f"{x['content']} /think"
                break
        return msgs
    return None


def with_system(messages, extra):
    msgs = [dict(m) for m in messages]
    if msgs and msgs[0].get("role") == "system":
        msgs[0]["content"] = f"{msgs[0]['content']}\n\n{extra}"
    else:
        msgs.insert(0, {"role": "system", "content": extra})
    return msgs


# ----------------------------------------------------------------------------------------------- strategies
def run_strategy(strategy, body):
    if strategy == "think" or strategy.startswith("think-"):
        thought = native_think(body.get("model", ""), body["messages"])
        rest = strategy[len("think-"):] if strategy.startswith("think-") else ""
        if thought is None:  # unknown model: plain step-by-step reasoning instead
            return run_strategy(rest or "cot", body)
        body = {**body, "messages": thought, "max_tokens": max(int(body.get("max_tokens") or 0), 4096)}
        if not rest:
            return complete(body, body["messages"])
        return run_strategy(rest, body)
    msgs = body["messages"]
    if strategy == "auto":
        last = msgs[-1]["content"] if msgs and msgs[-1].get("role") == "user" and isinstance(msgs[-1].get("content"), str) else ""
        return run_strategy(plugins.route(last), body)
    mc = re.fullmatch(r"code(\d*)(-quick)?", strategy)
    if strategy in ("math", "check") or mc:
        if strategy == "math":
            text, us = plugins.plugin_math(complete, body, msgs, lambda b: complete(b, with_system(msgs, COT_SYSTEM)))
        elif mc:  # code = 5 candidates; code3, code8 ... choose the number; -quick stops early when the first passes
            k = max(1, min(16, int(mc.group(1)))) if mc.group(1) else plugins.CODE_K
            text, us = plugins.plugin_code(complete, body, msgs, k=k, parallel=PARALLEL, quick=bool(mc.group(2)))
        else:
            text, us = plugins.plugin_check(complete, body, msgs)
        return text, _sum(*us)
    if strategy == "cot":
        return complete(body, with_system(msgs, COT_SYSTEM))
    if strategy == "verify":
        draft, u1 = complete(body, with_system(msgs, COT_SYSTEM))
        check = msgs + [{"role": "user", "content": VERIFY_PROMPT.format(draft=visible(draft))}]
        final, u2 = complete(body, check)
        return final, _sum(u1, u2)
    m = re.fullmatch(r"sc(\d+)", strategy)
    if m:
        n = max(2, int(m.group(1)))
        cot_msgs = with_system(msgs, COT_SYSTEM)
        temp = body.get("temperature")
        temp = 0.7 if temp in (None, 0) else temp
        with cf.ThreadPoolExecutor(max_workers=min(n, PARALLEL)) as ex:
            outs = list(ex.map(lambda _: complete(body, cot_msgs, temperature=temp), range(n)))
        texts = [t for t, _ in outs]
        usage = _sum(*[u for _, u in outs])
        finals = [final_of(t) for t in texts]
        votes = collections.Counter(f for f in finals if f)
        if votes:  # closed-form answers (choices, numbers): plain majority vote
            best, count = votes.most_common(1)[0]
            pick = next(t for t, f in zip(texts, finals) if f == best)
            return pick, usage
        listing = "\n\n".join(f"<answer {i + 1}>\n{visible(t)}\n</answer {i + 1}>" for i, t in enumerate(texts))
        final, u2 = complete(body, msgs + [{"role": "user", "content": PICK_PROMPT.format(answers=listing)}])
        return final, _sum(usage, u2)
    raise ValueError(f"unknown strategy {strategy}")


def _sum(*us):
    out = collections.Counter()
    for u in us:
        for k, v in (u or {}).items():
            if isinstance(v, int):
                out[k] += v
    return dict(out)


# ----------------------------------------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("boost: " + (fmt % args) + "\n")

    def _json(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _proxy_raw(self, body: bytes | None):
        req = urllib.request.Request(LMS + self.path, data=body, method=self.command,
                                     headers={"Content-Type": self.headers.get("Content-Type", "application/json")})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                self.send_response(r.status)
                for k, v in r.headers.items():
                    if k.lower() not in ("transfer-encoding", "connection", "content-length"):
                        self.send_header(k, v)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                while True:
                    chunk = r.read1(65536) if hasattr(r, "read1") else r.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
        except urllib.error.HTTPError as e:
            self._json(e.code, {"error": {"message": e.read().decode(errors="replace")[:500]}})
        except OSError as e:
            self._json(502, {"error": {"message": f"upstream not reachable: {e}"}})

    def do_GET(self):
        if self.path.rstrip("/") == "/v1/models":
            try:
                base = upstream("/v1/models", method="GET")
            except OSError as e:
                return self._json(502, {"error": {"message": str(e)}})
            data = list(base.get("data", []))
            for m in base.get("data", []):
                if "embed" in m.get("id", ""):
                    continue
                for s in STRATEGIES:
                    data.append({**m, "id": f"{m['id']}@{s}", "owned_by": "boostplugins"})
            return self._json(200, {"object": "list", "data": data})
        if self.path == "/health":
            return self._json(200, {"status": True, "strategies": STRATEGIES})
        return self._proxy_raw(None)

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
        if self.path.rstrip("/") != "/v1/chat/completions":
            return self._proxy_raw(raw)
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            return self._json(400, {"error": {"message": "invalid JSON"}})
        model = str(body.get("model", ""))
        if "@" not in model:
            return self._proxy_raw(raw)
        base_model, strategy = model.rsplit("@", 1)
        body["model"] = base_model
        t0 = time.time()
        try:
            text, usage = run_strategy(strategy, body)
        except ValueError as e:
            return self._json(400, {"error": {"message": str(e)}})
        except OSError as e:
            return self._json(502, {"error": {"message": f"upstream error: {e}"}})
        resp_id = f"boost-{int(t0 * 1000)}"
        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for piece in (text[i:i + 400] for i in range(0, len(text), 400)):
                ev = {"id": resp_id, "object": "chat.completion.chunk", "model": model,
                      "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}]}
                self._chunk(f"data: {json.dumps(ev)}\n\n")
            end = {"id": resp_id, "object": "chat.completion.chunk", "model": model,
                   "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
            self._chunk(f"data: {json.dumps(end)}\n\ndata: [DONE]\n\n")
            self.wfile.write(b"0\r\n\r\n")
            return
        self._json(200, {"id": resp_id, "object": "chat.completion", "created": int(t0), "model": model,
                         "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
                         "usage": usage, "boost": {"strategy": strategy, "secs": round(time.time() - t0, 2)}})

    def _chunk(self, s):
        b = s.encode()
        self.wfile.write(b"%x\r\n%s\r\n" % (len(b), b))
        self.wfile.flush()


USAGE = f"""boostplugins proxy — OpenAI-compatible, spends more compute at answer time.

Usage:
  boostplugins                 start the proxy (reads the environment below)
  python -m boostplugins.proxy same thing
  boostplugins --version
  boostplugins --help

Environment:
  BOOST_PORT         port to listen on          (default 1235)
  BOOST_HOST         address to bind             (default 127.0.0.1; use 0.0.0.0 in a container)
  LMS_URL            upstream OpenAI server      (default http://127.0.0.1:1234)
  BOOST_STRATEGIES   virtual strategies to list  (default "auto,math,code,check,cot,sc5,think")
  BOOST_PARALLEL     concurrent upstream calls   (default 4)

Then point any OpenAI client at http://127.0.0.1:{PORT}/v1 and pick a model
named "<model>@<strategy>", e.g. "your-model@auto".
"""


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if any(a in ("-h", "--help") for a in argv):
        print(USAGE)
        return 0
    if any(a in ("-V", "--version") for a in argv):
        from . import __version__
        print(f"boostplugins {__version__}")
        return 0
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"boostplugins proxy listening on {HOST}:{PORT} -> {LMS} strategies={STRATEGIES}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopping", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
