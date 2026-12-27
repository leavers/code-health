set shell := ["sh", "-eu", "-c"]
set positional-arguments
set dotenv-load
set dotenv-filename := ".agents/local/.env"

mod rules 'rules.just'

rules_dir := env("CODE_HEALTH_RULES_DIR", ".code-health/rules")

# List all available commands.
[default]
default:
    @just --list

# Format Python and TOML files.
format:
    @uv run --locked ruff format .
    @tombi format

# Check formatting without modifying files.
check-format:
    @uv run --locked ruff format --check .
    @tombi format --check

# Run lint and type checks.
lint:
    @uv run --locked ruff check .
    @uv run --locked ty check

# Run unit tests.
test *args:
    @uv run --locked pytest -q "$@"

# Build distribution archives.
build:
    @uv build

# Run code-health self-check using the rules project runtime and this SDK.
health *args:
    @uv run --project "{{rules_dir}}" --locked --no-dev --with-editable "{{justfile_directory()}}" python -m code_health check --allow-rules "$@"

# Run all checks matching CI (format, lint, type check, tests, build, self-check).
check: check-format lint test build health

# Run all checks for both engine and rules.
check-all: check rules::check
