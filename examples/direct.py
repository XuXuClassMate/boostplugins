"""Call a capability plugin directly, with your own model.

A plugin reaches your model through a ``complete(body, messages, **over) -> (text, usage)``
function. Back it with any OpenAI-compatible endpoint (LM Studio, vLLM, llama.cpp server,
or a hosted API). No proxy needed.

Run a local server first, then:
    OPENAI_BASE_URL=http://127.0.0.1:1234/v1 MODEL=your-local-model python examples/direct.py
"""
import json
import os
from urllib.request import Request, urlopen

import boostplugins

BASE = os.environ.get("OPENAI_BASE_URL", "http://127.0.0.1:1234/v1").rstrip("/")
KEY = os.environ.get("OPENAI_API_KEY", "not-needed-for-local")
MODEL = os.environ.get("MODEL", "your-local-model")


def complete(body, messages, **over):
    payload = {k: v for k, v in body.items() if k not in ("stream", "n", "messages")}
    payload.update(over)
    payload["messages"] = messages
    payload["stream"] = False
    payload.setdefault("model", MODEL)
    req = Request(
        BASE + "/chat/completions",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {KEY}"},
    )
    r = json.load(urlopen(req, timeout=900))
    msg = r["choices"][0]["message"]
    return msg.get("content") or "", r.get("usage", {})


question = "If 3 apples cost $1.20, how much do 7 apples cost? Give the amount in dollars."
body = {"model": MODEL, "temperature": 0}
msgs = [{"role": "user", "content": question}]

print("routed to:", boostplugins.route(question))  # -> "math"

text, usage = boostplugins.plugin_math(
    complete, body, msgs,
    fallback=lambda b: complete(b, msgs),  # used if the model writes no program
)
print(text)
