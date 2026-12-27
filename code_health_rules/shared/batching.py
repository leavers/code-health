"""Deterministic path batching for spawned child tasks."""

from __future__ import annotations

from collections.abc import Iterator

DEFAULT_BATCH_SIZE = 16


def batches(
    paths: list[str], *, size: int = DEFAULT_BATCH_SIZE
) -> Iterator[tuple[str, ...]]:
    """Yield consecutive non-empty path batches of up to ``size`` entries."""
    if size < 1:
        raise ValueError("batch size must be at least 1")
    for start in range(0, len(paths), size):
        yield tuple(paths[start : start + size])
