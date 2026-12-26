# Custom Checks Protocol (v1)

Project-specific checks are configured in `.code-health.toml` under `[custom-checks.<name>]`.

## Configuration & Trust Boundary

```toml
[custom-checks.architecture]
command = ["uv", "run", "scripts/check_architecture.py"]
includes = ["src/**/*.py"]
excludes = ["src/generated/**"]
timeout = 60

[custom-checks.architecture.options]
forbidden-token = "TODO"
```

- `command` is executed directly without a shell (`start_new_session=True`) from the repository root with `GIT_DIR`, `GIT_WORK_TREE`, and `GIT_INDEX_FILE` cleared.
- Running any selected custom check requires passing `--allow-custom-checks`, acknowledging that `.code-health.toml` commands from the target workspace are trusted.
- `code-health list` inspects configuration names without launching any command.

## Stdin / Stdout JSON Contract

`code-health` spawns the command once per run (even when `files` is empty), writes one UTF-8 JSON object matching `schemas/input-v1.json` to stdin, and closes stdin:

```json
{"version":1,"check":"architecture","files":["src/app.py"],"options":{"forbidden-token":"TODO"}}
```

The command must exit with status `0` and write one JSON object matching `schemas/output-v1.json` to stdout (any diagnostics belong on stderr):

```json
{"version":1,"blockers":[{"rule":"forbidden-token","message":"Found forbidden token","path":"src/app.py","line":1,"column":1}]}
```

Non-zero exit codes, invalid JSON, unsupported versions, missing required fields, or timeouts are reported as execution failures (exit code `4`).
