"""Capability plugins, each on its own import path.

Every capability module exposes three names:

    NAME      short id used by the proxy (e.g. "math")
    SUMMARY   one-line description
    run       the capability entry point (== the matching boostplugins.plugin_* function)

To add a capability, drop a module here that exposes those three names and add it to
REGISTRY below. ``route(prompt)`` (from the shared core) decides which capability a
request should use.
"""
from .._core import route
from . import math, code, check

REGISTRY = {m.NAME: m for m in (math, code, check)}


def capabilities():
    """Return {name: module} for every registered capability."""
    return dict(REGISTRY)


__all__ = ["route", "REGISTRY", "capabilities", "math", "code", "check"]
