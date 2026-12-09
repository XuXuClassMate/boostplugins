"""Math capability — program-aided reasoning (PAL).

The model writes ONE complete Python program that computes the answer and prints it;
a sandbox runs the program; the model then answers from the printed result. If the
program errors it is sent back once for a fix; if no program is produced it falls back
to the ``fallback`` caller (typically plain step-by-step reasoning).

Entry point:
    run(complete, body, msgs, fallback) -> (text, [usage, ...])
"""
from .._core import plugin_math as run, MATH_ASK, MATH_FINAL  # noqa: F401

NAME = "math"
SUMMARY = "Program-aided math: the model writes Python, a sandbox runs it, the model answers from the output."

__all__ = ["run", "NAME", "SUMMARY", "MATH_ASK", "MATH_FINAL"]
