"""boostplugins — model-agnostic, inference-time capability plugins for any OpenAI-style LLM.

Give a plugin a ``complete(body, messages, **over) -> (text, usage)`` function that calls
your own model, and it spends more compute at answer time to do what small models are bad at:

    math   write a Python program, run it in a sandbox, answer from the printed result
    code   generate candidate solutions, run them against the request's tests and
           model-written tests, keep the best-supported one, repair failures
    check  find verifiable constraints in the request, check them in code, send
           violations back to the model to fix

``route(prompt)`` picks a capability for a request. Nothing here changes model weights:
it is an inference-time harness, not a fine-tune. Pure standard library; the code/math
sandbox runs model-written code with ``python -I`` (plus macOS ``sandbox-exec`` / POSIX
rlimits where available) — read SECURITY.md before running untrusted model output.

Two ways to use it:

    # 1) drop-in OpenAI-compatible proxy (works with any OpenAI client + a local server)
    python -m boostplugins.proxy          # or the `boostplugins` command

    # 2) call a capability directly, with your own model
    import boostplugins
    text, usage = boostplugins.plugin_math(complete, body, msgs, fallback)
"""
from ._core import (  # noqa: F401
    route,
    run_python,
    code_blocks,
    unsafe_reason,
    plugin_math,
    plugin_code,
    plugin_check,
    find_constraints,
    violations,
    CODE_K,
)

__version__ = "0.1.0"

__all__ = [
    "route",
    "run_python",
    "code_blocks",
    "unsafe_reason",
    "plugin_math",
    "plugin_code",
    "plugin_check",
    "find_constraints",
    "violations",
    "CODE_K",
    "__version__",
]
