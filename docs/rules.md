# Project rules

`code-health` runs Python rules explicitly declared in `.code-health.toml`. A project supplies a directory or a local symlink at `.code-health/rules`. An installed package with the same name does not count as a deployment. To share a checkout between worktrees, add `.code-health/rules` to the local `.worktreeinclude`.

```text
.code-health/rules/
  code_health_rules/
    __init__.py
    empty_file/
      __init__.py
      rule.toml
      rule.py
```

Use a separate Python package directory for each check. A hyphen in a rule ID becomes an underscore in the directory name. In `empty_file/rule.toml` write

```toml
id = "empty-file"
api-version = 1
description = "Find empty Python files"
```

In `empty_file/rule.py` define an importable, no-argument `Rule` subclass. Keep rule imports within `code_health.rules` and your rule package. The engine distribution includes `py.typed`.

```python
from dataclasses import dataclass

from code_health.rules import Blocker, Context, Options, Result, Task


@dataclass
class Inspect(Task[Options]):
    path: str

    def run(self, ctx: Context[Options]) -> Result:
        if ctx.read_text(self.path).strip():
            return Result()
        finding = Blocker(rule="empty-file", message="Empty file", path=self.path)
        return Result(blockers=[finding])


class Rule(Task[Options]):
    def run(self, ctx: Context[Options]) -> Result:
        ctx.spawn(*(Inspect(path) for path in ctx.files_for()))
        return Result()
```

Choose the check and its scope in the project's `.code-health.toml`.

```toml
[empty-file]
includes = ["**/*.py"]
```

`code-health list` reads metadata without importing plugins. Review the deployed Python package before running `code-health check --allow-rules`. This grants the rules the same permissions as the invoking user. A repository setting cannot grant that permission. If every rule is explicitly disabled, the CLI checks manifests and common settings without asking for permission or importing code. Use `code-health check empty-file --allow-rules` to run one declared rule. The former `[custom-checks]` command protocol has been removed. Convert checks to `Task` classes and declare every desired section, including checks that previously ran by default.

## Migrating path filters and package checks

`experiments/` is no longer excluded by default. To skip only the top-level directory, add `/experiments/` to the root `.gitignore`. To skip directories with that name at any depth, use `experiments/`. In a Git worktree the default scan uses `git check-ignore --no-index`, so ignore patterns also apply to tracked files. For example, `*.pdf` followed by `!*.pdf/` on a separate line keeps directories named `*.pdf` visible while ignoring PDF files inside them.

To exclude these directories even with `--no-gitignore`, add `experiments/` to `[common].excludes`. An explicit root `excludes` list replaces the common defaults.

The shared `dependency-direction` rule now checks package cycles whenever it runs. Remove `package-cycles` from its Python, TypeScript and Zig tables, even if it was set to `false`. Keep any explicit `allow-cycles` exemptions. Each package cycle is matched separately. The reported file and line identify the first import in the displayed chain. The text report also groups reported package cycles by strongly connected component. JSON keeps the individual findings for automation.

For Zig, a package corresponds to a directory. Two files in the same directory can be separate compilation modules and still belong to one package. The scanner reads literal `build.zig` bindings without running the build. Files inherit bindings along relative imports from their module root. For a file shared by several roots, the scanner keeps only bindings that all those roots resolve to the same target. For files unreachable from known roots, it uses globally unambiguous names. Ambiguous bindings, generated sources and computed names can leave gaps in the graph. For Python, set `dependency-direction.python.import-roots = ["tests"]` for a project-specific search path. The rule also reads pytest's `pythonpath` in the root `pyproject.toml`.

File cycles retain the previous grouping. Each strongly connected component produces one closed chain. A top-level `dependency-direction.ignore-cycles` substring matching that chain or the legacy sorted list suppresses the entire file component, including other loops through its members. It does not suppress package cycles. Leave it empty for a complete audit. Zig imports inside test blocks are opt-in through `dependency-direction.zig.include-zig-tests`. Top-level imports in standalone test files are checked by default.

## Configuration and execution

- Subclass `Options` as a dataclass and assign it to `Rule.options_type` for typed settings. `enabled`, `includes` and `excludes` are inherited. Use `ctx.config` for the root and `ctx.config_for(path)` for the governing configuration, including nested layers. `ctx.layers` exposes the layers in root-first order. `ctx.merged_config` combines all layers in declaration order for legacy repository-wide analysis. `ctx.files_for()` respects the governing layer's `enabled` flag, so a rule declared only in a subtree runs there. Paths are relative to `ctx.repo`.
- Declare mandatory settings with `@dataclass(kw_only=True)` and omit their defaults. Each declared section must supply or inherit these values. A missing key is a configuration error (exit 2). Outside a nested-only rule's scope, `enabled` is false. These inactive layers keep optional defaults and copy required fields from the merged settings. Use `ctx.config_for(path)` on selected files for local values.
- Optional settings hooks are `prepare(raw, base)` and `merge(parent, child)` as class methods, plus `validate(self)`. `prepare` can rebase fields in the normalized table before merging. `merge` returns the whole combined section. Raise `ConfigError` for invalid settings or a missing prerequisite in `Rule.preflight(self, ctx)`.
- `ctx.files_for()` selects the current rule's paths. `ctx.common_files()` provides the common scope. `ctx.unfiltered_paths()` and `ctx.all_present_files()` provide broader views for cross-file evidence. The deployment directory stays out of scans and nested configuration discovery.
- `ctx.spawn(*tasks)` sends work immediately and returns `None`. Keep doing independent work or return. A worker never needs to wait for descendants. Batch small files to limit serialization overhead. The whole tree shares one flexexecutor pool. `--jobs N` overrides its default capacity and `CODE_HEALTH_SERIAL=1` runs in process.
- Children finish before the parent result is finalized. Default merging combines findings, notes, errors, coverage and incomplete status in spawn order. For a custom join, return `Result(data=..., reducer=collect)` using a module-level `collect(ctx, result, children) -> Result`. It can call `ctx.spawn` again. Use `Result.merge([result, *children])` to aggregate findings, notes and coverage. A reducer cannot silently turn a failed or incomplete check into a successful one. `data` is for intermediate values. It stays out of JSON reports.
- Keep tasks, settings, reducers and intermediate values picklable. Return plain records instead of open file handles or parser nodes. Tests should compare serial and parallel reports, including ordering and coverage.

## Developing the shared package

Link the rule checkout locally. The `just` recipes run code from this working tree against the linked rules. Use `just check` for the engine and its self-check, `just rules::check` for the rule suite, or `just check-all` for both. `just rules::status` and `just rules::diff` run Git in the rule checkout. Linked worktrees see the same rule edits. Use separate rule checkouts when versions must differ.

CI checks out a pinned, rules-only Git snapshot into the same logical directory. Keep credentials, local environments, personal configuration and unrelated dotfiles out of that snapshot. Install the rules' runtime dependencies in the executing Python environment. For the shared rules, the grammar package is pinned in the rules project's `uv.lock`.
