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

When renaming a rule, add the optional field `replaces = "old-name"` to the new `rule.toml`. It accepts one valid, non-reserved rule ID different from the new ID. Only one manifest may claim a given former ID. If that ID is absent, `check` and the single-rule command reject requests for it. Both `check` and `list` reject configuration sections using it, including nested sections. These errors name the replacement and exit 2 before importing any rules. The engine never redirects the old name. If the original manifest is still deployed, its ID selects the original rule.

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

## Migrating path filters

`experiments/` is no longer excluded by default. To skip only the top-level directory, add `/experiments/` to the root `.gitignore`. To skip directories with that name at any depth, use `experiments/`. In a Git worktree the default scan uses `git check-ignore --no-index`, so ignore patterns also apply to tracked files. For example, `*.pdf` followed by `!*.pdf/` on a separate line keeps directories named `*.pdf` visible while ignoring PDF files inside them.

To exclude these directories even with `--no-gitignore`, add `experiments/` to `[common].excludes`. An explicit root `excludes` list replaces the common defaults.

## Migrating to `dependency-cycles`

This is a breaking change to the shared rules. Upgrade the engine before deploying the new manifest, since older engines reject `replaces`. Replace the old deployment and update the project together.

1. Rename `[dependency-direction]` and its language tables to `[dependency-cycles]` and `[dependency-cycles.python]`, `[dependency-cycles.typescript]` or `[dependency-cycles.zig]`. Update CLI invocations and automation. The standalone `find_package_cycles` queries have been removed. To consume findings, run `code-health check dependency-cycles --allow-rules --format json` and look for `dependency-cycle` blockers.
2. Delete `ignore-cycles` and `package-cycles` everywhere, even when empty or `false`. Keep `includes`, `excludes`, `python.import-roots`, `typescript.tsconfig` and `zig.include-zig-tests` as needed.
3. Run once without exemptions. Review prior `allow-cycles` entries against the new reports and add back only the exact cycles you intend to allow.

### Reading a cycle

The rule checks Python, TypeScript with JavaScript, and Zig separately. Each resolved import between distinct files contributes one edge at their nearest common ancestor directory. Its endpoints are the two immediate children containing those files. Either endpoint can be a file or a directory. Physical directories determine grouping, regardless of `__init__.py`. The repository root appears as `./`.

```text
zig scope src/ cycle: main.zig -> sub/ -> main.zig (files: src/main.zig:1 -> src/sub/a.zig, src/sub/b.zig:2 -> src/main.zig)
```

Here two different files in `sub/` participate in the cycle with `main.zig`. The blocker points to the first import and lists one real import per step. At each level the rule reports each distinct set of nodes forming a simple cycle once, ordered by length and then sorted node paths. Notes summarize the reported cycles by strongly connected component.

### Allowing an exact cycle

Use `allow-cycles` under `[dependency-cycles]` for all languages or under a language table for that language alone. Each entry lists at least two distinct sibling paths in any order. Use paths relative to the declaring `.code-health.toml`, without trailing slashes or a repeated closing node. Nested settings inherit parent exemptions and add their own within the subtree. The rule converts entries to repository-relative paths before matching.

```toml
[dependency-cycles]
allow-cycles = [["src/api", "src/storage"]]

[dependency-cycles.zig]
allow-cycles = [["src/main.zig", "src/sub"]]
```

The Zig entry allows the example above. A cycle through `main.zig`, `sub/` and a third sibling still produces a finding, as does a cycle inside `sub/`. In `src/.code-health.toml` the equivalent Zig entry is `allow-cycles = [["main.zig", "sub"]]`.

### Resolver settings

For Python, set `dependency-cycles.python.import-roots = ["tests"]` for a project-specific search path. The rule also reads pytest's `pythonpath` in the root `pyproject.toml`. Use `dependency-cycles.typescript.tsconfig` to select the TypeScript configuration.

Zig imports inside test blocks are opt-in through `dependency-cycles.zig.include-zig-tests`. Top-level imports in standalone test files are checked by default. The scanner reads literal `build.zig` bindings without running the build. Files inherit bindings along relative imports from their module root. For a file shared by several roots, the scanner keeps only bindings that all those roots resolve to the same target. For files unreachable from known roots, it uses globally unambiguous names. Ambiguous bindings, generated sources and computed names can leave gaps in the graph.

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
