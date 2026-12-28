"""Errors with CLI-visible exit semantics."""


class UsageError(Exception):
    """Invalid command-line usage or unauthorized check selection (exit 2)."""


class ConfigError(Exception):
    """Malformed .code-health.toml or failed tool preflight (exit 2)."""


class GitError(Exception):
    """A Git command or ignore-file read failed (exit 4)."""


class ExecutionError(Exception):
    """Runtime, I/O, parse, or external-command failure (exit 4)."""
