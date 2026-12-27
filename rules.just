set shell := ["sh", "-eu", "-c"]
set positional-arguments
set dotenv-load
set dotenv-filename := ".agents/local/.env"

sdk_root := justfile_directory()
rules_dir := env("CODE_HEALTH_RULES_DIR", ".code-health/rules")

# List all rules module commands.
[default]
default:
    @just --list rules

# Format rules Python and TOML files.
format:
    @CODE_HEALTH_ROOT="{{sdk_root}}" just --justfile "{{rules_dir}}/justfile" --working-directory "{{rules_dir}}" format

# Check formatting of rules files without modifying them.
check-format:
    @CODE_HEALTH_ROOT="{{sdk_root}}" just --justfile "{{rules_dir}}/justfile" --working-directory "{{rules_dir}}" check-format

# Run lint and type checks on rules.
lint:
    @CODE_HEALTH_ROOT="{{sdk_root}}" just --justfile "{{rules_dir}}/justfile" --working-directory "{{rules_dir}}" lint

# Run rules unit tests.
test *args:
    @CODE_HEALTH_ROOT="{{sdk_root}}" just --justfile "{{rules_dir}}/justfile" --working-directory "{{rules_dir}}" test "$@"

# Run code-health self-check on the rules repository.
health *args:
    @CODE_HEALTH_ROOT="{{sdk_root}}" just --justfile "{{rules_dir}}/justfile" --working-directory "{{rules_dir}}" health "$@"

# Run all checks on rules.
check:
    @CODE_HEALTH_ROOT="{{sdk_root}}" just --justfile "{{rules_dir}}/justfile" --working-directory "{{rules_dir}}" check

# Show git status scoped to the rules directory.
status:
    @git -C "{{rules_dir}}" status --short -- .

# Show git diff scoped to the rules directory.
diff *args:
    @git -C "{{rules_dir}}" diff "$@" -- .
