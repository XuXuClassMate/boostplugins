# Security

`boostplugins` **executes code written by a language model** as part of the `math` and
`code` capabilities. Read this before pointing it at anything you do not control.

## What runs, and how it is fenced

Model-written code is only ever run through `run_python()`, which applies two layers:

### 1. A static check (all platforms)

Before anything runs, the code is parsed (`ast`) and **refused** if it:

- imports any module outside a small allowlist (`math`, `fractions`, `decimal`,
  `statistics`, `itertools`, `collections`, `re`, `json`, `numpy`, `sympy`, … — see
  `SAFE_MODULES` in the source);
- uses banned builtins (`open`, `exec`, `eval`, `compile`, `__import__`, `getattr`,
  `globals`, …);
- touches banned attributes that reach the OS or escape the sandbox (`system`, `popen`,
  `unlink`, `os`, `sys`, `subprocess`, `socket`, `__subclasses__`, `__globals__`, …).

This layer runs identically on macOS, Linux and Windows. It is the primary guard.

### 2. OS and resource fences (where available)

Allowed code runs with `python -I -B` (isolated: no user site-packages, no
`PYTHONPATH`, no `.pyc`) in a fresh temporary directory, with a wall-clock timeout and,
on POSIX, CPU-time and file-size `rlimit`s. The process environment is stripped.

**On macOS only**, the interpreter is additionally wrapped in `sandbox-exec` with a
profile that denies: network access, file writes outside the temp directory, reading
your home folder and `/Volumes`, spawning other programs, and Apple Events.

**On Linux and Windows there is no OS sandbox** — `sandbox-exec` is macOS-only. There,
protection is the static check plus `-I`, the resource limits, the isolated temp dir and
the stripped environment. The static check blocks the imports and names that would reach
the network or filesystem, but it is a denylist/allowlist on source, not an OS boundary.

## Recommendations

- Treat the static check as **defense in depth, not a jail.** Run on a machine you
  trust, with data you are willing to expose to the model's code.
- On Linux, for untrusted or adversarial model output, run inside a container, VM, or a
  dedicated unprivileged user — do not rely on the AST filter alone.
- Everything in the bundled proxy binds to `127.0.0.1`. Do not expose it to a network
  without putting your own authenticated gateway in front.
- The proxy forwards any API key you set to the upstream server only.

## Reporting

Please open a GitHub issue for anything that lets model code escape the fence, read
outside its temp directory, or reach the network on macOS. A minimal reproducing program
helps most.
