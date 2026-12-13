"""Example v1 custom check script reading stdin JSON and emitting blockers."""

from __future__ import annotations

import json
import sys
from pathlib import Path


def _scan_file(rel: str, token: str) -> list[dict[str, object]]:
    """Return blockers for lines containing the configured forbidden token."""
    text = Path(rel).read_text(encoding="utf-8", errors="replace")
    findings: list[dict[str, object]] = []
    for line_no, line in enumerate(text.splitlines(), 1):
        column = line.find(token)
        if column >= 0:
            findings.append(
                {
                    "rule": "forbidden-token",
                    "message": f"Found forbidden token {token!r}",
                    "path": rel,
                    "line": line_no,
                    "column": column + 1,
                }
            )
    return findings


def main() -> int:
    """Read v1 custom check payload on stdin and print v1 JSON blockers."""
    request = json.load(sys.stdin)
    token = str(request.get("options", {}).get("forbidden-token", "FIXME"))
    blockers: list[dict[str, object]] = []
    for rel in request.get("files", []):
        blockers.extend(_scan_file(str(rel), token))
    json.dump({"version": 1, "blockers": blockers}, sys.stdout)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
