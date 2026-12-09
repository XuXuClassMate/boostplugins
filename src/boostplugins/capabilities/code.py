"""Code capability — generate, test, select, repair (CodeT-style).

Several candidate solutions are generated (functions, LeetCode-style classes or
stdin programs). Each candidate runs against the examples the request itself gives
and against tests the model writes independently; the candidate the evidence supports
most wins (dual-execution agreement). Failures of the request's own examples go back
to the model for a repair with the real error.

Entry point:
    run(complete, body, msgs, k=CODE_K, parallel=4, quick=False) -> (text, [usage, ...])

``quick=True`` returns as soon as the first candidate passes every test (fewer calls).
``k`` is the number of candidates to generate.
"""
from .._core import plugin_code as run, CODE_K  # noqa: F401

NAME = "code"
SUMMARY = "Candidates run against the request's tests and model-written tests; the best-supported one wins; failures are repaired."

__all__ = ["run", "CODE_K", "NAME", "SUMMARY"]
