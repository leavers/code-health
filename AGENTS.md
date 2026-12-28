# code-health

Execution engine for project-supplied Python rules, managed with `uv`.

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
│   └── rules.md          # rule SDK, deployment and migration
├── .code-health/rules/   # ignored local rule package or CI snapshot
├── src/code_health/
│   ├── core/             # config parsing, scan context, models, reporting
│   ├── loader/           # manifest discovery and authorized imports
│   ├── paths/            # Git, pathspec fallback, and segment helpers
│   ├── rules/            # public typed rule SDK
│   ├── scheduler/        # recursive task dispatch and ordered reduction
│   ├── cli.py            # CLI argument parsing and entry point
│   ├── errors.py         # shared exceptions with CLI exit semantics
│   └── preflight.py      # selection and authorization
├── tests/                # engine suite grouped by core/, loader/, scheduler/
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

- Configuration file is `.code-health.toml` (legacy `code-health.toml` is rejected with exit 2); nested `.code-health.toml` files apply to their subtree. Declare each rule explicitly at the root or in the subtree where it should run.

- Python version is pinned to `>=3.15, <3.16` (see `.python-version` and `pyproject.toml`).
- Keep concrete algorithms, settings, dependencies and tests in the external rules package. See [the rule guide](docs/rules.md).
- Preserve CLI exit code semantics defined in `src/code_health/errors.py` and `src/code_health/cli.py`:
  - `0`: complete with 0 blockers
  - `1`: complete with 1 or more blockers
  - `2`: usage, configuration, authorization, or rule preflight error
  - `4`: runtime, git, parse coverage, or task execution error
- `list` must never import project code. Only authorize a trusted deployment with `--allow-rules`.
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
just check        # run engine checks matching CI
just rules::check # verify the linked rule project against this SDK
just check-all    # verify both projects
```

Run `just` to list all recipes.

Enable the repository hooks once per clone with `git config core.hooksPath .githooks`.

## Documentation maintenance

Update the nearest `AGENTS.md` when a directory's responsibilities or rules change, and update this file when a rule changes for the whole project. Keep each file short and link to the detailed document instead of copying it.
