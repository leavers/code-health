"""Path segment normalization without touching the filesystem."""

from __future__ import annotations


def normalize_segments(path: str) -> str:
    """Resolve `.` and `..` segments cleanly."""
    segments: list[str] = []
    for segment in path.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            segments = segments[:-1]
            continue
        segments.append(segment)
    return "/".join(segments)
