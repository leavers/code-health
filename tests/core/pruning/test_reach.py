"""Tests for exact gitignore reachability helpers in code_health.paths.reach."""

from __future__ import annotations

import pytest
from pathspec import PathSpec

from code_health.paths.reach import (
    negated_spec_reaches,
    pattern_reaches_dir,
    spec_reaches_sub,
)


def test_negated_spec_reaches_strips_exactly_one_bang() -> None:
    """`!!sub/a/!external/sub.py` targets literal `!sub`, not `sub`."""
    spec = PathSpec.from_lines("gitignore", ["!!sub/a/!external/sub.py"])
    assert negated_spec_reaches(spec, "!sub/a/!external") is True
    assert negated_spec_reaches(spec, "sub/a/external") is False


@pytest.mark.parametrize(
    ("pattern", "rel", "expected"),
    [
        ("sub/a/*", "sub/a", True),
        ("sub/a/*", "sub/a/external", False),
        ("sub/a/*.py", "sub/a/external", False),
        ("sub/a/*.py", "sub/a", True),
        ("sub/a/foo", "sub/a/foo", True),
        ("sub/a/foo.py", "sub/a/foo.py", True),
        ("sub/a/", "sub/a", True),
        ("/", "any/deep/dir", True),
        ("*", "any/deep/dir", True),
        ("**/foo.py", "deep/nested", True),
    ],
)
def test_pattern_reaches_dir_trailing_segment_semantics(
    pattern: str, rel: str, expected: bool
) -> None:
    assert pattern_reaches_dir(pattern, rel) is expected


@pytest.mark.parametrize(
    ("patterns", "sub_rel", "expected"),
    [
        (["sub/a/**/*.py", "!sub/a/external/**"], "sub/a/external", False),
        (
            ["sub/a/**/*.py", "!sub/a/external/**", "sub/a/external/keep.py"],
            "sub/a/external",
            True,
        ),
        # Partial negation `!sub/a/external/*.py` does not cover deeper files.
        (["sub/a/**/*.py", "!sub/a/external/*.py"], "sub/a/external", True),
        (["sub/a/**/*.py", "!sub/a/*"], "sub/a/external", True),
    ],
)
def test_spec_reaches_sub_ordered_negations(
    patterns: list[str], sub_rel: str, expected: bool
) -> None:
    assert (
        spec_reaches_sub(PathSpec.from_lines("gitignore", patterns), sub_rel)
        is expected
    )


@pytest.mark.parametrize(
    "pattern",
    [
        "*.py",
        "**/*.py",
        "sub/**/*.py",
        "sub/a/*.py",
        "sub/a/[ab].py",
        "sub/a/[!x].py",
        "sub/a/[^x]ervice.py",
        "sub/a/f?.py",
        "sub/**/x/*.py",
        "sub/a/b.txt",
        "sub/a/b.txt/",
    ],
)
def test_differential_never_prune_matching_descendant(pattern: str) -> None:
    """If pathspec matches some descendant `rel + suffix`, reach must be True."""
    ps = PathSpec.from_lines("gitignore", [pattern])
    for rel in ["sub/a", "sub/a/b", "sub/a/b.txt", "other", "sub"]:
        for suffix in ["x.py", "b.txt", "b.txt/inner", "inner/x.py", "b"]:
            candidate = f"{rel}/{suffix}"
            if ps.match_file(candidate):
                assert pattern_reaches_dir(pattern, rel) is True, (
                    pattern,
                    rel,
                    candidate,
                )


@pytest.mark.parametrize(
    ("pattern", "rel", "expected"),
    [
        ("sub/a/external[!x]b/c/*.py", "sub/a/external", True),
        ("sub/a/external[!x]b/c/*.py", "sub/a/external/b", True),
        ("sub/a/external[!x]b/c/*.py", "sub/a/external/b/c", True),
        ("sub/a/external[.-0]*.py", "sub/a/external", True),
        ("sub/a/external[ab]*.py", "sub/a/external", False),
        ("sub/a/external[!x]*.py", "sub/a/external", True),
        ("a[!x]*/b/", "a", True),
    ],
)
def test_r14_pattern_reaches_dir_slash_class_edges(
    pattern: str, rel: str, expected: bool
) -> None:
    """R14: positive ranges containing `/` and slash-eating tails stay reachable."""
    assert pattern_reaches_dir(pattern, rel) is expected
