"""Command-line interface for code-health."""

from __future__ import annotations

import sys

HELP = """code-health — opinionated structural checks

Usage:
  code-health [PATH]
  code-health check [CHECK ...] [PATH]
  code-health list [PATH]
  code-health <check> [PATH]

Options:
  --no-gitignore         ignore .gitignore, info/exclude, and global ignore
  --allow-custom-checks  allow executing [custom-checks.<name>] commands
  --jobs N               maximum parallel checks
  --format json          print JSON instead of text
  --output FILE          write the report to a file
  -h, --help             show this help

Exit codes:
  0  complete with 0 blockers
  1  complete with 1 or more blockers
  2  usage, configuration, authorization, or enabled GTK tool preflight error
  4  runtime, git, parse coverage, or custom-check execution error
"""


def main(argv: list[str] | None = None) -> int:
    """Run the CLI entry point."""
    args = sys.argv[1:] if argv is None else argv
    if not args or "-h" in args or "--help" in args:
        sys.stdout.write(HELP)
        return 0
    sys.stderr.write(
        f"code-health: unknown argument {args[0]}\nRun code-health --help.\n"
    )
    return 2
