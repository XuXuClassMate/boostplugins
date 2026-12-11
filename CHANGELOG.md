# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/), and the project adheres to
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
- `BENCHMARKS.md` — methodology, run-to-run noise (~1–3 pp from eval timeouts), per-failure attribution for `code`, and the levers that did not help (k=8, sc5, `@math_sc`, extended `check`). Docs only; no code or API change.

## [0.1.1] — 2026-12-09

### Added
- `BOOST_HOST` environment variable to choose the proxy bind address (default `127.0.0.1`; set `0.0.0.0` to expose it, e.g. inside a container).

## [0.1.0] — 2026-12-09

First standalone release, extracted from NestGate's Boost proxy.

### Added
- Three capability plugins, each on its own import path under `boostplugins.capabilities`:
  - `math` — program-aided reasoning (model writes Python, sandbox runs it, model answers from the output).
  - `code` — generate candidates, run against the request's tests and model-written tests, keep the best-supported one, repair failures.
  - `check` — find verifiable constraints, check the draft in code, send violations back to fix.
- `route(prompt)` to pick a capability per request.
- An OpenAI-compatible proxy (`python -m boostplugins.proxy` / the `boostplugins` command) with universal strategies: `auto`, `cot`, `sc<N>`, `verify`, `think`.
- A code/math sandbox: static AST allowlist on all platforms; `python -I` with resource limits; macOS `sandbox-exec` OS-level fence. See `SECURITY.md`.
- Zero required dependencies; pure standard library; Python 3.10+.
