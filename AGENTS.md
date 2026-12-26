# code-health

Opinionated repository structure and code-health checker managed with `uv`.

## Overview

This file is the entry point for working in this repository. Read it before changing code, then load `.agents/local/AGENTS.md` (if present) and the nearest `AGENTS.md` for the directory you change.

## Documentation layout

This repository uses a tree of `AGENTS.md` files. Read this file first, then the nearest `AGENTS.md` for the directory you change. Each file describes only its own directory and points down; it does not repeat rules from its parent.

`.agents/local/AGENTS.md` is not tracked by Git. If it exists, it takes precedence over this file for the local machine: tool paths, model choices, and personal preferences. Read it before starting work.

## Project layout

```text
.
├── .agents/
│   ├── local/            # untracked local overrides and preferences; highest priority
│   └── skills/           # untracked personal skills
├── .github/
│   └── workflows/        # CI checks workflow
├── .githooks/            # pre-commit and pre-push Git hooks
├── docs/
│   └── custom-checks.md  # custom checks v1 protocol contract
├── examples/
│   └── check.py          # example custom check script
├── schemas/              # JSON schemas for custom-check stdin/stdout (v1)
├── src/code_health/
│   ├── analysis/         # AST, documentation, metrics, and parameter syntax analysis
│   ├── checks/           # built-in checks (comment-coverage, dependency-direction,
│   │                     # directory-structure, document-quality, duplication,
│   │                     # gtk-rules, parameter-sanity, readability)
│   ├── core/             # config parsing, scan context, errors, models, reporting
│   ├── custom/           # custom-check protocol and process-group runner
│   ├── paths/            # git ignore, pathspec fallback, and segment helpers
│   ├── cli.py            # CLI argument parsing and entry point
│   ├── dimensions.py     # unified built-in/custom scheduler
│   └── preflight.py      # tool and git preflight checks
├── tests/                # pytest suite grouped by core/, custom/, dependency_direction/, general_checks/, gtk_checks/
├── .gitignore
├── .python-version
├── AGENTS.md
├── LICENSE
├── README.md
├── .code-health.toml     # repository self-check configuration (nested .code-health.toml supported)
├── justfile              # task runner entry point
├── pyproject.toml        # package, ruff, ty, pytest, and tombi configuration
└── uv.lock
```

## Constraints

- Configuration file is `.code-health.toml` (legacy `code-health.toml` is rejected with exit 2); nested `.code-health.toml` files apply to their subtree. `[custom-checks]` is root-only.

- Python version is pinned to `>=3.15, <3.16` (see `.python-version` and `pyproject.toml`).
- Keep `tree-sitter-language-pack==1.25.2` pinned unless grammar compatibility (including PEP 758 Python syntax) is re-verified.
- Preserve CLI exit code semantics defined in `src/code_health/core/errors.py` and `src/code_health/cli.py`:
  - `0`: complete with 0 blockers
  - `1`: complete with 1 or more blockers
  - `2`: usage, configuration, authorization, or enabled GTK tool preflight error
  - `4`: runtime, git, parse coverage, or custom-check execution error
- Changes to `[custom-checks.<name>]` execution or payloads must stay consistent with `docs/custom-checks.md`, `schemas/input-v1.json`, `schemas/output-v1.json`, and `examples/check.py`.
- Do not edit `README.md` without the user's permission; it is user-facing.

## Workflow

Before finishing any code change, pass `just check` (format, lint, type check, tests, build, and `code-health check`).

Design documents and implementation plans default to `.agents/local/docs/plans/<yyyy-mm-dd>.<subject>.md`, which is not tracked. Move a plan to tracked docs only when the user asks.

## Commands

```sh
just format       # format Python and TOML files
just check-format # verify formatting without modifying files
just lint         # run ruff check and ty check
just test         # run pytest suite
just build        # build sdist and wheel with uv
just health       # run code-health self-check
just check        # run all checks matching CI
```

Run `just` to list all recipes.

Enable the repository hooks once per clone with `git config core.hooksPath .githooks`.

## Documentation maintenance

Update the nearest `AGENTS.md` when a directory's responsibilities or rules change, and update this file when a rule changes for the whole project. Keep each file short and link to the detailed document instead of copying it.
