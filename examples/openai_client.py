"""Use boostplugins through the proxy, with the official OpenAI SDK.

1) Start a local OpenAI-compatible server (e.g. LM Studio) on :1234.
2) Start the proxy:   python -m boostplugins.proxy    (listens on :1235 by default)
3) Point the OpenAI client at the proxy and pick a virtual model "<model>@<strategy>".

    pip install openai
    python examples/openai_client.py
"""
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:1235/v1", api_key="not-needed")

# Append @auto / @math / @code / @check / @sc5 / @verify / @think to any model id.
resp = client.chat.completions.create(
    model="your-local-model@auto",
    messages=[{"role": "user", "content": "Write a Python function is_prime(n), then 3 tests for it."}],
    temperature=0,
)
print(resp.choices[0].message.content)
