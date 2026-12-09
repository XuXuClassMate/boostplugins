"""Smoke tests that need no model — only the sandbox and the pure helpers.

    pip install -e ".[dev]"
    pytest
"""
import boostplugins as bp


def test_version():
    assert isinstance(bp.__version__, str) and bp.__version__


def test_route_returns_known_capability():
    cap = bp.route("Compute 2 + 2 and give the number.")
    assert cap in {"math", "code", "check", "cot"}


def test_sandbox_runs_safe_code():
    ok, out = bp.run_python("print(6 * 7)")
    assert ok
    assert out.strip() == "42"


def test_sandbox_refuses_os_access():
    ok, out = bp.run_python("import os\nos.system('echo hi')")
    assert not ok
    assert "not allowed" in out


def test_sandbox_refuses_file_open():
    ok, out = bp.run_python("open('/etc/passwd').read()")
    assert not ok


def test_find_constraints_runs():
    cons = bp.find_constraints("Write exactly 3 sentences in all lowercase. Do not include the word 'the'.")
    assert isinstance(cons, list)


def test_code_blocks_extracts_python():
    blocks = bp.code_blocks("here:\n```python\nprint(1)\n```\ndone")
    assert blocks == ["print(1)\n"]
