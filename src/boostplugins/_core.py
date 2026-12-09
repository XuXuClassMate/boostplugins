"""Boost plugins: tools that do what a small model is bad at, so the model only has to decide and explain.

  math   the model writes a Python program, a sandbox runs it, the model answers from the printed result
  code   several candidate solutions (functions, LeetCode classes or stdin programs) run against the tests the
         request itself gives and tests the model writes independently; the candidate the evidence supports most
         wins; failures of the request's own tests go back for a repair with the real error
  check  constraints found in the request (length, punctuation, case, JSON, lists, endings...) are checked
         by code; violations go back to the model for a rewrite

Sandbox: model code is parsed first and rejected if it imports anything outside a small allowlist or touches
files, the network, processes or dynamic code (open, exec, eval, __import__, os, subprocess, socket...).
Allowed code runs in `python -I` in an empty temporary directory with a timeout (and CPU/file-size limits
where the OS supports them). On macOS it also runs under sandbox-exec: no network, no file writes outside its
temporary directory, no reading the home folder, no other programs (no subprocesses, no Apple Events); behind
that fence programs may also read standard input (input, sys.stdin, open(0)). Stdlib only.
"""
from __future__ import annotations

import ast
import collections
import concurrent.futures as cf
import json
import os
import re
import subprocess
import sys
import tempfile

SAFE_MODULES = {"math", "cmath", "fractions", "decimal", "statistics", "itertools", "functools", "collections",
                "heapq", "bisect", "re", "string", "datetime", "calendar", "random", "operator", "typing",
                "dataclasses", "enum", "copy", "numbers", "array", "textwrap", "unicodedata", "sympy", "numpy",
                "hashlib", "json", "abc", "contextlib", "time", "struct", "binascii", "base64", "zlib", "html",
                "ipaddress", "fnmatch", "difflib", "pprint", "shlex", "graphlib"}
BANNED_NAMES = {"open", "exec", "eval", "compile", "__import__", "input", "breakpoint", "globals", "locals",
                "vars", "getattr", "setattr", "delattr", "memoryview", "exit", "quit", "help"}
# list.remove / set.remove are everyday code, so "remove" is not banned; the modules that reach the OS are banned
# as attribute names instead (e.g. calendar.sys, numpy.lib.npyio.os)
BANNED_ATTRS = {"system", "popen", "unlink", "rmdir", "rmtree", "spawn", "fork", "kill", "chmod",
                "os", "sys", "subprocess", "shutil", "socket", "builtins", "pathlib", "io", "ctypes", "importlib",
                "_os", "_sys", "posix", "nt", "multiprocessing",
                "__subclasses__", "__globals__", "__builtins__", "__code__", "__class__", "__bases__", "__mro__",
                # numpy / sympy file I/O
                "save", "savez", "savez_compressed", "load", "loadtxt", "savetxt", "genfromtxt", "fromfile", "tofile",
                "memmap", "preview", "lambdify"}
import importlib.util as _ilu
EXTRA = [m for m in ("sympy", "numpy") if _ilu.find_spec(m) is not None]
ALLOWED_TEXT = ", ".join(["math", "fractions", "decimal", "statistics", "itertools"] + EXTRA)
CODE_RE = re.compile(r"```(?:python|py)?\s*\n(.*?)```", re.S)


SANDBOX_EXEC = "/usr/bin/sandbox-exec"
# macOS: model code runs under sandbox-exec (see _command). With that operating-system fence in place the code
# check can allow what ordinary programs need: reading standard input (input, sys.stdin, open(0)) and exit().
OS_SANDBOX = sys.platform == "darwin" and os.path.exists(SANDBOX_EXEC)
RELAXED_MODULES = {"sys"}
RELAXED_NAMES = {"input", "exit", "quit"}


def unsafe_reason(code: str, relaxed: bool = False) -> str | None:
    """Why the code must not run, or None. relaxed (only behind the OS sandbox) allows stdin programs."""
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return f"syntax error: {e.msg} (line {e.lineno})"
    modules = SAFE_MODULES | (RELAXED_MODULES if relaxed else set())
    names = BANNED_NAMES - (RELAXED_NAMES if relaxed else set())
    open0 = set()
    if relaxed:  # open(0) reads standard input
        open0 = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                 and n.func.id == "open" and n.args and isinstance(n.args[0], ast.Constant) and n.args[0].value == 0}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name.split(".")[0] not in modules:
                    return f"import of '{a.name}' is not allowed"
        elif isinstance(node, ast.ImportFrom):
            if (node.module or "").split(".")[0] not in modules:
                return f"import from '{node.module}' is not allowed"
        elif isinstance(node, ast.Name) and node.id in names and id(node) not in open0:
            return f"use of '{node.id}' is not allowed"
        elif isinstance(node, ast.Attribute) and node.attr in BANNED_ATTRS:
            return f"use of '.{node.attr}' is not allowed"
    return None


def _limits(cpu=10):
    def apply():  # POSIX only; on Windows the timeout is the limit
        try:
            import resource
            resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
            resource.setrlimit(resource.RLIMIT_FSIZE, (1 << 20, 1 << 20))
        except Exception:
            pass
    return apply


def _link_chain(path, limit=40):
    """Every symbolic link met while resolving path: a virtual environment's python is a link (often through
    a version link such as cpython-3.12 -> cpython-3.12.16), and the sandbox must let the interpreter read them."""
    out, todo = [], [os.path.abspath(path)]
    while todo and len(out) < limit:
        parts = todo.pop().split(os.sep)
        cur = os.sep
        for i, part in enumerate(parts[1:], 1):
            cur = os.path.join(cur, part)
            if os.path.islink(cur) and cur not in out:
                out.append(cur)
                todo.append(os.path.normpath(os.path.join(os.path.dirname(cur), os.readlink(cur), *parts[i + 1:])))
                break
    return out


def _command(path, d):
    """The interpreter command; on macOS wrapped in sandbox-exec: no network, no writes outside the temporary
    directory, no reading the home folder (except Python's own files), no other programs, no Apple Events."""
    cmd = [sys.executable, "-I", "-B", path]
    if not OS_SANDBOX:
        return cmd
    esc = lambda s: s.replace("\\", "\\\\").replace('"', '\\"')
    real = os.path.realpath
    homeset = {real(os.path.expanduser("~")), os.path.abspath(os.path.expanduser("~"))}

    def _is_home_ancestor(p):  # p is the home folder, or a directory that contains it
        return any(h == p or (h + "/").startswith(p.rstrip("/") + "/") for h in homeset)

    # every path the interpreter must read, in both its real and firmlink (/Users) forms
    forms = set()
    for p in [sys.prefix, sys.base_prefix, sys.exec_prefix] + sys.path:
        if p and os.path.exists(p):
            forms.add(real(p))
            forms.add(os.path.abspath(p))
    tmp = {real(d), os.path.abspath(d)}
    prefixes = sorted({esc(p) for p in (forms | tmp) if not _is_home_ancestor(p)})
    # allow *lookup* (metadata only) on the ancestor dirs of any allowed path that sits
    # inside the home folder, so an interpreter/venv installed under home can be reached
    # without opening the rest of home
    anc = set()
    for h in homeset:
        anc.add(esc(h))
        for p in forms:
            if (p + "/").startswith(h + "/"):
                cur = h
                for part in p[len(h):].strip("/").split("/"):
                    if not part:
                        continue
                    cur = cur + "/" + part
                    anc.add(esc(cur))
    links = [esc(l) for l in _link_chain(sys.executable)]
    readable = " ".join([f'(subpath "{p}")' for p in prefixes]
                        + [f'(literal "{l}")' for l in links])
    anc_literals = " ".join('(literal "%s")' % a for a in sorted(anc))
    anc_clause = f'(allow file-read-metadata {anc_literals})' if anc else ""
    denyhome = " ".join(f'(subpath "{esc(h)}")' for h in sorted(homeset))
    execset = sorted({esc(real(sys.base_prefix)), esc(os.path.abspath(sys.base_prefix))})
    exeset = sorted({esc(real(sys.executable)), esc(os.path.abspath(sys.executable))})
    execallow = " ".join([f'(subpath "{p}")' for p in execset] + [f'(literal "{p}")' for p in exeset])
    profile = ('(version 1)(allow default)(deny network*)(deny file-write*)'
               f'(allow file-write* (subpath "{esc(real(d))}") (literal "/dev/null") (regex #"^/dev/(tty|fd/|stdout|stderr)"))'
               f'(deny file-read* {denyhome} (subpath "/Volumes"))'
               f'(allow file-read* {readable})'
               f'{anc_clause}'
               f'(deny process-exec)(allow process-exec {execallow})'
               '(deny process-fork)(deny appleevent-send)')
    return [SANDBOX_EXEC, "-p", profile] + cmd


def _run_raw(code: str, timeout: int = 15) -> tuple[int, str, str]:
    """(returncode, stdout, stderr) of code run in a fresh sandboxed interpreter; returncode -9 on timeout."""
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "prog.py")
        with open(path, "w", encoding="utf-8") as f:
            f.write(code)
        kw = {"preexec_fn": _limits(timeout)} if os.name == "posix" else {}
        env = {"PATH": os.environ.get("PATH", ""), "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""), "PYTHONIOENCODING": "utf-8"}
        try:
            p = subprocess.run(_command(path, d), cwd=d, capture_output=True, text=True, timeout=timeout, env=env, **kw)
        except subprocess.TimeoutExpired:
            return -9, "", "Timed out (the program ran too long)."
        return p.returncode, p.stdout or "", p.stderr or ""


def run_python(code: str, timeout: int = 15) -> tuple[bool, str]:
    """(ok, output-or-error). Refuses unsafe code before running anything."""
    why = unsafe_reason(code)
    if why:
        return False, f"Refused to run: {why}."
    rc, out, err = _run_raw(code, timeout)
    out = out[-2000:]
    if rc != 0:
        return False, (err[-1500:] or out or "the program failed")
    return True, out.strip() or "(the program printed nothing)"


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


def visible(text: str) -> str:
    """The answer without a reasoning channel (code drafted while thinking is not the answer)."""
    return THINK_RE.sub("", text or "").strip()


def code_blocks(text: str) -> list[str]:
    return CODE_RE.findall(visible(text))


# ----------------------------------------------------------------------------------------------- math
MATH_ASK = ("Solve the problem below by writing ONE complete Python program that computes the answer and prints it "
            "with print(). Use exact arithmetic where it matters (fractions). Only these modules can be imported: "
            + ALLOWED_TEXT + ". Put the program in a single ```python code block and nothing else.\n\nProblem:\n{q}")
MATH_FIX = "Running your program failed:\n{err}\nWrite the corrected complete program in one ```python code block."
MATH_FINAL = ("Your program printed:\n{out}\n\nUsing this result, now answer the original question. Briefly explain, "
              "and follow any answer format the original question asks for (for multiple choice, pick the option that "
              "matches the computed result).")


def plugin_math(complete, body, msgs, fallback):
    q = msgs[-1]["content"] if msgs and msgs[-1].get("role") == "user" else ""
    convo = msgs[:-1] + [{"role": "user", "content": MATH_ASK.format(q=q)}]
    usage = []
    for attempt in range(2):
        text, u = complete(body, convo)
        usage.append(u)
        blocks = code_blocks(text)
        if not blocks:
            break
        ok, out = run_python(blocks[-1])
        if ok:
            final_msgs = msgs + [{"role": "assistant", "content": f"```python\n{blocks[-1]}```"},
                                 {"role": "user", "content": MATH_FINAL.format(out=out)}]
            final, u2 = complete(body, final_msgs)
            usage.append(u2)
            return final, usage
        convo = convo + [{"role": "assistant", "content": text}, {"role": "user", "content": MATH_FIX.format(err=out)}]
    final, u3 = fallback(body)  # no usable program: plain reasoning
    usage.append(u3)
    return final, usage


# ----------------------------------------------------------------------------------------------- code
# generate -> execute -> select -> repair, for three kinds of answers:
#   function  a Python function (tests call it directly)
#   method    LeetCode style `class Solution` (tests call Solution().method(...))
#   program   a program that reads standard input and prints (tests feed input, compare output); needs the OS
#             sandbox (macOS), elsewhere such answers are returned untested
# Steps:
#   1. the model answers once as usual; an answer without a code block is returned as is
#   2. tests stated in the request are trusted: doctests (>>> f(x) / expected), "assert ..." lines, examples such
#      as "f(x) == y" / "f(x) -> y", LeetCode "Input: ... Output: ..." and "Sample Input / Sample Output" blocks
#   3. in parallel: k-1 more answers at temperature 0.8 (every second one asked to list edge cases first) and one
#      set of tests the model writes from the task alone (it never sees a solution, so its mistakes are independent)
#   4. each candidate runs in the sandbox against the trusted tests, the model's tests and the inputs of all tests
#      ("probes"). Ranking: most trusted tests passed; then agreement: candidates with identical outputs on the
#      probes form a group scored size x (1 + model tests passed) (dual execution agreement, as in CodeT)
#   5. when no candidate passes every trusted test (or none even loads), the two best are repaired with the real
#      failing test and what the code did instead, up to 3 rounds
# BOOST_TRACE=<file> appends one JSON line per request with every candidate and its results (for offline analysis).
CODE_K = 5
SAMPLE_TEMP = 0.8
CODE_PLAN = ("Before writing code, briefly list the exact requirements and the tricky edge cases of the task, and check "
             "them against any examples it gives. Then write the complete solution in one ```python code block.")
GEN_TESTS_ASK = ("\n\n---\nDo not write the solution. Instead write 6 to 10 assert-based tests that a correct solution of "
                 "the task above must pass, covering normal cases and the tricky edge cases the task allows (empty "
                 "input, boundaries, duplicates, negative numbers...). Work out every expected value carefully from the "
                 "task statement. Call it as `{call}(...)`. Put only the asserts in one ```python code block, one "
                 "assert per line.")
GEN_IO_ASK = ("\n\n---\nDo not write the solution. Instead write 4 to 6 extra test cases that a correct program must "
              "pass: small but tricky inputs that follow the input format and constraints exactly. Work out each "
              "expected output carefully by hand. Write every test exactly like this:\n<input>\n...\n</input>\n"
              "<output>\n...\n</output>")
REPAIR_ASK = ("Your code fails this test from the task:\n{test}\n{err}\n\nFind the bug, then reply with the complete "
              "corrected code in one ```python code block.")
CRASH_ASK = ("Running your code failed:\n{err}\n\nFix it and reply with the complete corrected code in one ```python "
             "code block.")
REPAIR_ROUNDS = 3
_DOCTEST = re.compile(r"^\s*>>>\s?(.*)$")
_EXAMPLE_TAIL = re.compile(r"^(?:#\s*)?(?:==>|-->|==|➞|=>|->|→|returns|should return|will return|should be|gives|is)"
                           r"\s*(.+?)[\s.,;]*$")
_SAMPLE_IO = [
    re.compile(r"(?:Sample|Example)\s+Input\s*(\d*)[^\n]*\n+(.*?)\n\s*\n\s*(?:Sample|Example)\s+Output\s*\1[^\n]*\n+(.*?)(?=\n\s*\n|\Z)", re.S),
    re.compile(r"(?:Sample |Example )?Input\s*(\d*)[^\n`]*\n+```[^\n]*\n(.*?)```\s*(?:Sample |Example )?Output\s*\1[^\n`]*\n+```[^\n]*\n(.*?)```", re.S),
]
_LC_EXAMPLE = re.compile(r"^\s*Input:\s*(.+?)\s*\n\s*Output:\s*(.+?)\s*$", re.M)
_READS_STDIN = re.compile(r"\binput\s*\(|sys\.stdin|open\(\s*0\s*[,)]")

# one harness for function and method answers: load the code, then run each test / probe with a 3 s alarm
_HARNESS = r'''
import json as _json, signal as _sg
_HAS = hasattr(_sg, "SIGALRM")
def _alarm(*_a):
    raise TimeoutError("took longer than 3 s")
if _HAS:
    _sg.signal(_sg.SIGALRM, _alarm)
def _r(x):
    try:
        s = repr(x)
    except Exception:
        s = "<unrepresentable>"
    return s if len(s) <= 300 else s[:300] + "..."
def _eq(a, b):
    if isinstance(a, float) or isinstance(b, float):
        try:
            return a == b or abs(a - b) <= 1e-6 * max(1.0, abs(a), abs(b))
        except Exception:
            return False
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return type(a) == type(b) and len(a) == len(b) and all(_eq(x, y) for x, y in zip(a, b))
    try:
        return bool(a == b)
    except Exception:
        return False
def _norm(x):
    if isinstance(x, float):
        return round(x, 9) if x == x and abs(x) != float("inf") else x
    if isinstance(x, (list, tuple)):
        return type(x)(_norm(y) for y in x)
    if isinstance(x, dict):
        return ("dict", sorted(((_r(k), _norm(v)) for k, v in x.items()), key=lambda kv: kv[0]))
    if isinstance(x, (set, frozenset)):
        return ("set", sorted(_r(_norm(y)) for y in x))
    return x
def _emit(kind, i, ok, info):
    print("\x1eNG" + _json.dumps([kind, i, ok, str(info)[:600]]), flush=True)
def _run(kind, i, src):
    if _HAS:
        _sg.alarm(3)
    try:
        g = dict(globals())
        exec(compile(src, f"<test {i}>", "exec"), g)
        v = g["_t"]()
        _emit(kind, i, True, _r(_norm(v)) if kind == "P" else "")
    except BaseException as e:
        _emit(kind, i, False, type(e).__name__ + ": " + str(e))
    finally:
        if _HAS:
            _sg.alarm(0)
if _HAS:
    _sg.alarm(5)
try:
    exec(compile(_CODE, "solution.py", "exec"), globals())
except BaseException as e:
    import traceback as _tb
    _emit("L", 0, False, "".join(_tb.format_exception_only(type(e), e)).strip()[-300:])
    raise SystemExit(1)
finally:
    if _HAS:
        _sg.alarm(0)
_emit("L", 0, True, "")
for _k, _i, _s in _TESTS:
    _run(_k, _i, _s)
'''

# harness for programs: run the whole program once per input, with stdin / open(0) fed and stdout captured
_PROGRAM_HARNESS = r'''
import builtins as _b, io as _io, json as _json, signal as _sg, sys as _sys, traceback as _tb
_HAS = hasattr(_sg, "SIGALRM")
def _alarm(*_a):
    raise TimeoutError("took longer than 3 s")
if _HAS:
    _sg.signal(_sg.SIGALRM, _alarm)
def _emit(kind, i, ok, info):
    _sys.__stdout__.write("\x1eNG" + _json.dumps([kind, i, ok, str(info)[-3000:]]) + "\n")
    _sys.__stdout__.flush()
try:
    _C = compile(_CODE, "solution.py", "exec")
except SyntaxError as e:
    _emit("L", 0, False, "SyntaxError: %s (line %s)" % (e.msg, e.lineno))
    raise SystemExit(1)
_emit("L", 0, True, "")
for _i, _inp in enumerate(_INPUTS):
    _data = (_inp if _inp.endswith("\n") else _inp + "\n").encode()
    _sys.stdin = _io.TextIOWrapper(_io.BytesIO(_data))
    _out = _io.StringIO()
    _sys.stdout = _out
    def _open(f, *a, **k):
        return _io.TextIOWrapper(_io.BytesIO(_data)) if f == 0 else _b.open(f, *a, **k)
    ok, info = True, ""
    if _HAS:
        _sg.alarm(3)
    try:
        exec(_C, {"__name__": "__main__", "open": _open})
    except SystemExit as e:
        if e.code not in (None, 0):
            ok, info = False, "exited with %r" % (e.code,)
    except BaseException as e:
        ok, info = False, _tb.format_exc(limit=-3)
    finally:
        if _HAS:
            _sg.alarm(0)
        _sys.stdout, _sys.stdin = _sys.__stdout__, _sys.__stdin__
    _emit("I", _i, ok, _out.getvalue() if ok else info)
'''


def _with_system(msgs, extra):
    out = [dict(m) for m in msgs]
    if out and out[0].get("role") == "system":
        out[0]["content"] = f"{out[0]['content']}\n\n{extra}"
    else:
        out.insert(0, {"role": "system", "content": extra})
    return out


def _parses(src, mode="eval"):
    try:
        ast.parse(src, mode=mode)
        return True
    except (SyntaxError, ValueError):
        return False


def _literalish(src):
    """An expected value we can trust: a literal (numbers, strings, lists, tuples, dicts, sets, True/False/None)."""
    try:
        ast.literal_eval(src)
        return True
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        return False


def _close_paren(s, start):
    depth, quote = 0, None
    for i in range(start, len(s)):
        ch = s[i]
        if quote:
            if ch == quote and s[i - 1] != "\\":
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth == 0:
                return i
    return None


def _split_top(s, sep=","):
    parts, depth, quote, cur = [], 0, None, ""
    for i, ch in enumerate(s):
        if quote:
            if ch == quote and s[i - 1] != "\\":
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == sep and depth == 0:
            parts.append(cur)
            cur = ""
            continue
        cur += ch
    parts.append(cur)
    return [p.strip() for p in parts if p.strip()]


def _lc_value(src):
    """A LeetCode example value (JSON-like: true/false/null) as a Python literal source, or None."""
    src = src.strip().rstrip(".")
    for parse in (json.loads, ast.literal_eval):
        try:
            return repr(parse(src))
        except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
            pass
    return None


def _as_test(stmt):
    """('eq', left, right) for `assert a == b` (gives "expected/got" messages), else ('stmt', source, None)."""
    try:
        node = ast.parse(stmt).body[0]
    except (SyntaxError, IndexError):
        return None
    if not isinstance(node, ast.Assert):
        return None
    t = node.test
    if isinstance(t, ast.Compare) and len(t.ops) == 1 and isinstance(t.ops[0], ast.Eq):
        return ("eq", ast.unparse(t.left), ast.unparse(t.comparators[0]))
    return ("stmt", ast.unparse(node), None)


def _arity(prompt, name):
    """Number of parameters (without self) of `def name(...)` in the request, None if it has no such def."""
    m = re.search(r"def\s+" + re.escape(name) + r"\s*\(", prompt)
    if not m:
        return None
    end = _close_paren(prompt, m.end() - 1)
    if end is None:
        return None
    try:
        args = ast.parse(f"def f({prompt[m.end():end]}): pass").body[0].args
    except (SyntaxError, IndexError):
        return None
    if args.vararg or args.kwonlyargs:
        return None
    names = [a.arg for a in args.posonlyargs + args.args]
    return len(names) - (names[:1] == ["self"])


def task_tests(prompt, name=None, call=None):
    """Tests the request itself states, as ('eq', call, expected) / ('stmt', source, None).

    Without a name only doctests and assert lines are read; with it also lines like `name(2) ==> true`;
    call (e.g. "Solution().twoSum" or a function name) enables "Input: a = 1, b = [2]  Output: 3" examples."""
    prompt = prompt.replace("\r\n", "\n")
    out, lines, i = [], prompt.splitlines(), 0
    while i < len(lines):
        m = _DOCTEST.match(lines[i])
        if m and m.group(1).strip():
            expr, j, want = m.group(1).strip(), i + 1, []
            while j < len(lines) and lines[j].strip() and not _DOCTEST.match(lines[j]) and not lines[j].strip().startswith('"""'):
                want.append(lines[j].strip())
                j += 1
            exp = " ".join(want)
            if exp and _parses(expr) and _literalish(exp):
                out.append(("eq", expr, exp))
            i = max(j, i + 1)
            continue
        s = lines[i].strip().strip("`")
        if s.startswith("assert "):
            t = _as_test(s)
            if t:
                out.append(t)
        elif name and (m2 := re.search(r"(?<![\w.])" + re.escape(name) + r"\(", s)):
            end = _close_paren(s, m2.start() + len(name))
            if end:
                c, tail = s[m2.start():end + 1], s[end + 1:].strip()
                t2 = _EXAMPLE_TAIL.match(tail)
                exp = t2 and (t2.group(1) if _literalish(t2.group(1)) else _lc_value(t2.group(1)))
                if exp and _parses(c):
                    out.append(("eq", c, exp))
        i += 1
    if call:
        arity = _arity(prompt, call.split(".")[-1])
        for inp, outp in _LC_EXAMPLE.findall(prompt):
            args = [re.sub(r"^[A-Za-z_]\w*\s*=\s*", "", a, count=1) for a in _split_top(inp)]
            vals = [_lc_value(a) for a in args]
            exp = _lc_value(outp)
            if vals and None not in vals and exp is not None and arity in (None, len(vals)):
                out.append(("eq", f"{call}({', '.join(vals)})", exp))
    seen, uniq = set(), []
    for t in out:
        if t not in seen:
            seen.add(t)
            uniq.append(t)
    return uniq[:20]


def sample_io(prompt):
    """("io", input, expected output) pairs from Sample Input / Sample Output blocks."""
    prompt = prompt.replace("\r\n", "\n")
    out = []
    for rx in _SAMPLE_IO:
        for _, inp, exp in rx.findall(prompt):
            if inp.strip() and exp.strip():
                out.append(("io", inp.strip("\n"), exp.strip("\n")))
        if out:
            break
    return list(dict.fromkeys(out))[:10]


def _calls_to(src, name):
    """Source of every call to name(...) or obj.name(...) in src."""
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return []
    return [ast.unparse(n) for n in ast.walk(tree) if isinstance(n, ast.Call) and (
        (isinstance(n.func, ast.Name) and n.func.id == name) or (isinstance(n.func, ast.Attribute) and n.func.attr == name))]


def entry_name(prompt, code, trusted):
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None
    defs = [n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    if not defs:
        return None
    for _, a, _ in trusted:
        for d in defs:
            if re.search(r"(?<![\w.])" + re.escape(d) + r"\(", a):
                return d
    asked = [d for d in re.findall(r"def\s+([A-Za-z_]\w*)\s*\(", prompt) if d in defs]
    if asked:
        return asked[-1]
    called = {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    top = [d for d in defs if d not in called]
    return (top or defs)[-1]


def detect(prompt, code):
    """(kind, name, call): kind is "program", "method" or "function"; call is how tests invoke the code."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        tree = None
    sol = next((n for n in (tree.body if tree else []) if isinstance(n, ast.ClassDef) and n.name == "Solution"), None)
    if sol is not None:
        methods = [f.name for f in sol.body if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and not f.name.startswith("_")]
        m = re.search(r"class\s+Solution\b[^\n]*:\s*\n\s*def\s+(\w+)\s*\(\s*self", prompt)
        name = m.group(1) if m and m.group(1) in methods else (methods[0] if methods else None)
        return "method", name, (f"Solution().{name}" if name else None)
    if _READS_STDIN.search(code):
        return "program", None, None
    name = entry_name(prompt, code, task_tests(prompt))
    return "function", name, name


def _test_src(t):
    kind, a, b = t
    if kind == "eq":
        return ("def _t():\n    _got = (" + a + ")\n    _exp = (" + b + ")\n    if not _eq(_got, _exp):\n"
                "        raise AssertionError('expected ' + _r(_exp) + ', got ' + _r(_got))\n")
    return "def _t():\n" + "\n".join("    " + line for line in a.splitlines()) + "\n"


def _show(t):
    if t[0] == "io":
        return f"Input:\n```\n{t[1]}\n```\nExpected output:\n```\n{t[2]}\n```"
    return "```python\n" + (f"assert {t[1]} == {t[2]}" if t[0] == "eq" else t[1]) + "\n```"


def same_output(got, want):
    """Program output check: line by line after stripping; numbers may differ by 1e-6 (relative)."""
    g = [l.strip() for l in got.strip().splitlines()]
    w = [l.strip() for l in want.strip().splitlines()]
    if g == w:
        return True
    if len(g) != len(w):
        return False
    for a, b in zip(g, w):
        ta, tb = a.split(), b.split()
        if len(ta) != len(tb):
            return False
        for x, y in zip(ta, tb):
            if x == y:
                continue
            try:
                fx, fy = float(x), float(y)
            except ValueError:
                return False
            if abs(fx - fy) > 1e-6 * max(1.0, abs(fy)):
                return False
    return True


def _norm_out(text):
    return "\n".join(l.strip() for l in text.strip().splitlines())


def _parse_marks(out):
    for line in out.split("\n"):  # not splitlines(): it also splits on the \x1e marker
        if line.startswith("\x1eNG"):
            try:
                yield json.loads(line[3:])
            except ValueError:
                continue


def evaluate(code, preamble, trusted, gen, probes, kind="function", timeout=None):
    """Run one candidate against all tests in one sandboxed process. None if the sandbox refuses the code."""
    full = (preamble + "\n" + code) if preamble else code
    why = unsafe_reason(full, relaxed=OS_SANDBOX)
    if why and why.startswith("syntax error"):
        return {"load": f"SyntaxError: {why[len('syntax error: '):]}", "T": {}, "G": {}, "P": {}}
    if why:
        return None
    res = {"load": None, "T": {}, "G": {}, "P": {}}
    if kind == "program":
        inputs = list(dict.fromkeys([t[1] for t in trusted + gen] + list(probes)))
        script = f"_CODE = {full!r}\n_INPUTS = {inputs!r}\n" + _PROGRAM_HARNESS
        rc, out, err = _run_raw(script, timeout or min(90, 10 + 3 * len(inputs)))
        ran = {}
        for k, i, ok, info in _parse_marks(out):
            if k == "L":
                res["load"] = "" if ok else info
            else:
                ran[inputs[i]] = (ok, info)
        for key, tests in (("T", trusted), ("G", gen)):
            for i, t in enumerate(tests):
                ok, info = ran.get(t[1], (False, "the test did not run (an earlier test may have hung)"))
                if ok and same_output(info, t[2]):
                    res[key][i] = (True, "")
                else:
                    res[key][i] = (False, ("Your program printed:\n```\n" + info[-1500:] + "\n```") if ok else
                                   ("Your program failed:\n```\n" + info[-1500:] + "\n```"))
        for i, p in enumerate(probes):
            ok, info = ran.get(p, (False, "TimeoutError: did not run"))
            res["P"][i] = (ok, _norm_out(info) if ok else info.strip().splitlines()[-1].split(":")[0] if info.strip() else "error")
    else:
        items = ([("T", i, _test_src(t)) for i, t in enumerate(trusted)] + [("G", i, _test_src(t)) for i, t in enumerate(gen)]
                 + [("P", i, f"def _t():\n    return ({p})\n") for i, p in enumerate(probes)])
        script = f"_CODE = {full!r}\n_TESTS = {items!r}\n" + _HARNESS
        rc, out, err = _run_raw(script, timeout or min(90, 10 + 3 * len(items)))
        for k, i, ok, info in _parse_marks(out):
            if k == "L":
                res["load"] = "" if ok else info
            else:
                res[k][int(i)] = (ok, info)
    if res["load"] is None:
        res["load"] = (err.strip().splitlines() or ["the program failed to start"])[-1][:300]
    return res


class Candidate:
    def __init__(self, text, code, origin):
        self.text, self.code, self.origin = text, code, origin
        self.res = None

    @property
    def runnable(self):
        return self.res is not None

    @property
    def loaded(self):
        return self.res is not None and self.res["load"] == ""

    def passed(self, kind):
        return sum(ok for ok, _ in self.res[kind].values()) if self.loaded else 0

    def sig(self, n_probes):
        if not self.loaded:
            return ("<did not load>",)
        p = self.res["P"]
        return tuple((p[i][1] if p[i][0] else "exc:" + p[i][1].split(":")[0]) if i in p else "<missing>"
                     for i in range(n_probes))

    def first_failure(self, trusted):
        for i, t in enumerate(trusted):
            ok, info = self.res["T"].get(i, (False, "the test did not run (an earlier test may have hung)"))
            if not ok:
                return t, info
        return None


def select(cands, n_trusted, n_probes):
    """Index of the best candidate: trusted tests, then agreement x model tests, then fewer exceptions, greedy first."""
    live = [i for i, c in enumerate(cands) if c.loaded]
    if not live:
        return 0
    best_t = max(cands[i].passed("T") for i in live)
    pool = [i for i in live if cands[i].passed("T") == best_t]
    groups = collections.defaultdict(list)
    for i in pool:
        groups[cands[i].sig(n_probes)].append(i)

    def score(sig):
        members = groups[sig]
        g = max(cands[i].passed("G") for i in members)
        exc = sum(1 for o in sig if str(o).startswith("exc:"))
        return (len(members) * (1 + g), -exc, -min(members))

    best = max(groups, key=score)
    members = groups[best]
    return max(members, key=lambda i: (cands[i].passed("G"), -i))


def _trace(record):
    path = os.environ.get("BOOST_TRACE")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _gen_tests(text, kind):
    out = []
    if kind == "program":
        for inp, exp in re.findall(r"<input>[ \t]*\n?(.*?)</input>\s*<output>[ \t]*\n?(.*?)</output>", text, re.S):
            if inp.strip() and exp.strip():
                out.append(("io", inp.strip("\n"), exp.strip("\n")))
        return list(dict.fromkeys(out))[:8]
    for b in code_blocks(text):
        try:
            stmts = ast.parse(b).body
        except SyntaxError:  # one bad line: keep the asserts that parse on their own
            stmts = []
            for line in b.splitlines():
                if line.strip().startswith("assert "):
                    try:
                        stmts += ast.parse(line.strip()).body
                    except SyntaxError:
                        pass
        for st in stmts:
            t = _as_test(ast.unparse(st)) if isinstance(st, ast.Assert) else None
            if t and not unsafe_reason(_test_src(t), relaxed=OS_SANDBOX):
                out.append(t)
    return list(dict.fromkeys(out))[:12]


def plugin_code(complete, body, msgs, k=CODE_K, parallel=4, quick=False):
    """quick: write the model's tests first; if the first answer passes every request test and every model test,
    answer with it (2 model calls); only otherwise write more candidates."""
    text, u = complete(body, msgs)
    usage = [u]
    blocks = code_blocks(text)
    if not blocks:
        return text, usage  # not a coding answer
    prompt = msgs[-1].get("content") if msgs and isinstance(msgs[-1].get("content"), str) else ""
    first = max(blocks, key=len)
    why = unsafe_reason(first, relaxed=OS_SANDBOX)
    if why and not why.startswith("syntax error"):
        return text, usage  # needs modules or access the sandbox does not allow: cannot be tested here
    kind, name, call = detect(prompt, first)
    # imports the request's own code uses (e.g. from typing import List) are available to every candidate;
    # LeetCode starter code uses List etc. without importing them, as the site provides them
    preamble = "\n".join(dict.fromkeys(l for b in code_blocks(prompt) for l in b.splitlines()
                                       if re.match(r"(import|from)\s+\w", l) and not unsafe_reason(l)))
    if kind == "method":
        preamble = "from typing import *\n" + preamble
    if kind == "program":
        trusted = sample_io(prompt)
    else:
        trusted = task_tests(prompt, name, call)
        trusted = [t for t in trusted if not unsafe_reason(_test_src(t), relaxed=OS_SANDBOX)]

    def sample(i):
        convo = _with_system(msgs, CODE_PLAN) if i % 2 else msgs
        return complete(body, convo, temperature=max(SAMPLE_TEMP, float(body.get("temperature") or 0)))

    def gen_tests():
        if not prompt or (kind != "program" and not call):
            return "", {}
        ask = GEN_IO_ASK if kind == "program" else GEN_TESTS_ASK.format(call=call)
        return complete(body, msgs[:-1] + [{"role": "user", "content": prompt + ask}])

    def probes_for(gen):
        if kind == "program":
            return list(dict.fromkeys(t[1] for t in trusted + gen))[:16]
        ps = []
        if name:
            for t in trusted + gen:
                ps += _calls_to(f"assert {t[1]} == {t[2]}" if t[0] == "eq" else t[1], name)
        return [p for p in dict.fromkeys(ps) if not unsafe_reason(p, relaxed=OS_SANDBOX)][:16]

    def record(cands, pick, rounds, stopped=False):
        _trace({"prompt": prompt, "kind": kind, "name": name, "trusted": [_show(t) for t in trusted],
                "gen": [_show(t) for t in gen], "gen_text": visible(gen_text)[-2000:], "probes": probes, "pick": pick,
                "rounds": rounds, "quick": quick,
                "stopped": stopped,
                "cands": [{"origin": c.origin, "code": c.code, "load": c.res["load"] if c.res else "refused",
                           "T": c.passed("T") if c.res else 0, "G": c.passed("G") if c.res else 0,
                           "sig": list(c.sig(len(probes))) if c.res else []} for c in cands]})

    cands = [Candidate(text, first, "greedy")]
    samples = [lambda i=i: sample(i) for i in range(1, k)]
    if quick:
        gen_text, gu = gen_tests()
        usage.append(gu)
        gen = _gen_tests(gen_text, kind)
        probes = probes_for(gen)
        c0 = cands[0]
        c0.res = evaluate(first, preamble, trusted, gen, probes, kind)
        if c0.loaded and (trusted or gen) and c0.passed("T") == len(trusted) and c0.passed("G") == len(gen):
            record(cands, 0, 0, stopped=True)
            return text, usage
        jobs = samples
    else:
        jobs = samples + [gen_tests]
    with cf.ThreadPoolExecutor(max_workers=max(1, min(parallel, len(jobs) or 1))) as ex:
        outs = list(ex.map(lambda f: f(), jobs))
    usage += [u for _, u in outs]
    if not quick:
        gen_text = outs[-1][0]
        gen = _gen_tests(gen_text, kind)
        probes = probes_for(gen)
        outs = outs[:-1]
    for i, (t, _) in enumerate(outs, 1):
        b = code_blocks(t)
        if b:
            cands.append(Candidate(t, max(b, key=len), "plan" if i % 2 else "sample"))

    def run_all(cs):
        todo = [c for c in cs if c.res is None]
        with cf.ThreadPoolExecutor(max_workers=max(1, min(4, len(todo)))) as ex:
            for c, r in zip(todo, ex.map(lambda c: evaluate(c.code, preamble, trusted, gen, probes, kind), todo)):
                c.res = r

    seen = {}
    for c in cands:  # identical code runs once
        seen.setdefault(c.code.strip(), c)
    run_all(list(seen.values()))
    for c in cands:
        c.res = seen[c.code.strip()].res
    rounds = 0
    while rounds < REPAIR_ROUNDS:
        live = [c for c in cands if c.loaded]
        need = (trusted and not any(c.passed("T") == len(trusted) for c in live)) or (not live and any(c.runnable for c in cands))
        if not need:
            break
        rounds += 1
        order = sorted(range(len(cands)), key=lambda i: (cands[i].loaded, cands[i].passed("T"), cands[i].passed("G"), -i), reverse=True)
        targets, codes = [], set()
        for i in order:
            c = cands[i]
            if c.runnable and c.code.strip() not in codes:
                codes.add(c.code.strip())
                targets.append(c)
            if len(targets) == 2:
                break

        def repair(c):
            if not c.loaded:
                ask = CRASH_ASK.format(err=c.res["load"])
            else:
                t, info = c.first_failure(trusted)
                ask = REPAIR_ASK.format(test=_show(t), err=info)
            return complete(body, msgs + [{"role": "assistant", "content": visible(c.text)}, {"role": "user", "content": ask}])

        with cf.ThreadPoolExecutor(max_workers=max(1, min(parallel, len(targets)))) as ex:
            fixes = list(ex.map(repair, targets))
        new = []
        for t, u in fixes:
            usage.append(u)
            b = code_blocks(t)
            if b and max(b, key=len).strip() not in seen:
                c = Candidate(t, max(b, key=len), f"repair{rounds}")
                seen[c.code.strip()] = c
                new.append(c)
        if not new:
            break
        run_all(new)
        cands += new
    pick = select(cands, len(trusted), len(probes))
    record(cands, pick, rounds)
    return cands[pick].text, usage


# ----------------------------------------------------------------------------------------------- check
NUM = r"(\d+|one|two|three|four|five|six|seven|eight|nine|ten)"
WORDNUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}


def _n(s):
    return int(s) if s.isdigit() else WORDNUM[s.lower()]


def find_constraints(prompt: str) -> list[tuple[str, dict]]:
    """Constraints we can verify by code, read from the user's request (common English phrasings)."""
    p = prompt.lower()
    found = []
    m = re.search(r"(at least|more than|no less than|minimum of)\s+" + NUM + r"\s+words", p)
    if m:
        found.append(("min_words", {"n": _n(m.group(2)) + (1 if m.group(1) == "more than" else 0)}))
    m = re.search(r"(less than|fewer than|at most|no more than|maximum of|under)\s+" + NUM + r"\s+words", p)
    if m:
        found.append(("max_words", {"n": _n(m.group(2)) - (1 if m.group(1) in ("less than", "fewer than", "under") else 0)}))
    if re.search(r"(do not|don't|without|avoid)( use| using)? (any )?commas?", p) or "no commas" in p:
        found.append(("no_comma", {}))
    if re.search(r"(all|entire|whole)[^.]{0,40}(lowercase|lower case)|in lowercase letters", p) or "no capital letters" in p:
        found.append(("lowercase", {}))
    if re.search(r"(all|entire|whole)[^.]{0,40}(capital letters|uppercase|upper case)|in all caps", p):
        found.append(("uppercase", {}))
    m = re.search(r"(?:end|finish) (?:your (?:response|answer|email|letter)|it) with (?:the )?(?:exact )?(?:phrase )?[\"“']([^\"”']+)[\"”']", prompt, re.I)
    if m:
        found.append(("ends_with", {"phrase": m.group(1).strip()}))
    if re.search(r"wrap (your )?(entire )?(response|answer|output) (with|in) double quot", p):
        found.append(("quoted", {}))
    if re.search(r"(entire )?(output|response|answer) (should|must) be (wrapped in |in )?json|in json format|valid json", p):
        found.append(("json", {}))
    m = re.search(r"exactly " + NUM + r" bullet points", p)
    if m:
        found.append(("bullets", {"n": _n(m.group(1))}))
    m = re.search(r"(?:p\.s\.|postscript)", p)
    if m and re.search(r"(add|include|end with|at the end)[^.]{0,40}(p\.s\.|postscript)", p):
        found.append(("postscript", {}))
    if "<<" in prompt and ">>" in prompt and "title" in p:
        found.append(("title", {}))
    m = re.search(r"" + NUM + r" paragraphs", p)
    if m and "***" in prompt:
        found.append(("paragraphs", {"n": _n(m.group(1))}))
    m = re.search(r"(?:highlight|use markdown to highlight) at least " + NUM + r" sections", p)
    if m:
        found.append(("highlights", {"n": _n(m.group(1))}))
    for m in re.finditer(r"include (?:the )?keywords? ([^.\n]+)", p):
        kws = [k.strip(" \"'“”") for k in re.split(r",| and ", m.group(1)) if k.strip(" \"'“”")]
        if kws:
            found.append(("keywords", {"kw": kws[:6]}))
    return found


def violations(text: str, cons) -> list[str]:
    t = THINK_RE.sub("", text or "").strip()
    low = t.lower()
    words = len(re.findall(r"\b\w+\b", t))
    out = []
    for kind, a in cons:
        if kind == "min_words" and words < a["n"]:
            out.append(f"it has {words} words but must have at least {a['n']}")
        elif kind == "max_words" and words > a["n"]:
            out.append(f"it has {words} words but must have at most {a['n']}")
        elif kind == "no_comma" and "," in t:
            out.append("it contains commas, which are not allowed")
        elif kind == "lowercase" and t != t.lower():
            out.append("it must be entirely lowercase")
        elif kind == "uppercase" and t != t.upper():
            out.append("it must be entirely in capital letters")
        elif kind == "ends_with" and not low.rstrip().endswith(a["phrase"].lower()):
            out.append(f"it must end with exactly: {a['phrase']}")
        elif kind == "quoted" and not (t.startswith('"') and t.endswith('"')):
            out.append("the whole response must be wrapped in double quotes")
        elif kind == "json":
            body = re.sub(r"^```(?:json)?\s*|\s*```$", "", t, flags=re.I).strip()
            try:
                json.loads(body)
            except ValueError:
                out.append("the whole response must be valid JSON")
        elif kind == "bullets":
            n = len(re.findall(r"^\s*[\*\-]\s", t, re.M))
            if n != a["n"]:
                out.append(f"it has {n} bullet points but must have exactly {a['n']}")
        elif kind == "postscript" and not re.search(r"p\.\s?s\.", low):
            out.append("it must end with a postscript starting with P.S.")
        elif kind == "title" and not re.search(r"<<[^\n]+>>", t):
            out.append("it must include a title wrapped in double angular brackets, like <<title>>")
        elif kind == "paragraphs":
            n = len([x for x in re.split(r"\s?\*\*\*\s?", t) if x.strip()])
            if n != a["n"]:
                out.append(f"it has {n} paragraphs separated by *** but must have exactly {a['n']}")
        elif kind == "highlights":
            n = len(re.findall(r"\*[^\n\*]+\*", t))
            if n < a["n"]:
                out.append(f"it highlights {n} sections with *markdown* but needs at least {a['n']}")
        elif kind == "keywords":
            miss = [k for k in a["kw"] if k and k not in low]
            if miss:
                out.append("it is missing these required keywords: " + ", ".join(miss))
    return out


CHECK_FIX = ("Your response breaks these requirements of the request:\n{v}\n\nRewrite the complete response so it "
             "meets ALL requirements of the original request. Output only the rewritten response.")


def plugin_check(complete, body, msgs, rounds=2):
    q = msgs[-1]["content"] if msgs and msgs[-1].get("role") == "user" else ""
    cons = find_constraints(q)
    text, u = complete(body, msgs)
    usage = [u]
    for _ in range(rounds if cons else 0):
        v = violations(text, cons)
        if not v:
            break
        fixed, u = complete(body, msgs + [{"role": "assistant", "content": text},
                                          {"role": "user", "content": CHECK_FIX.format(v="\n".join("- " + x for x in v))}])
        usage.append(u)
        if len(violations(fixed, cons)) <= len(v):
            text = fixed
    return text, usage


# ----------------------------------------------------------------------------------------------- routing
CODE_HINT = re.compile(r"\b(write|implement|fix|debug|refactor|complete)\b[^.\n]{0,60}\b(function|code|program|script|class|method)\b"
                       r"|```|\bdef \w+\(|\bpython\b|\bjavascript\b|\btypescript\b", re.I)
MATH_HINT = re.compile(r"\b(calculate|compute|how many|how much|what is the (?:value|sum|product|probability|area|volume)"
                       r"|solve|percent|probability|average|ratio|equation|interest|speed|distance)\b|\d+\s*[-+*/^=]\s*\d+", re.I)


def route(prompt: str) -> str:
    """Pick a plugin for a request: check (verifiable constraints) > code > math > cot."""
    if find_constraints(prompt):
        return "check"
    if CODE_HINT.search(prompt):
        return "code"
    if MATH_HINT.search(prompt) and len(re.findall(r"\d+(?:\.\d+)?", prompt)) >= 2:
        return "math"
    return "cot"
