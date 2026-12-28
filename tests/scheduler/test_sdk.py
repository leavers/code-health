"""Tests for the code_health.rules public SDK."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from code_health import rules
from code_health.core import models
from code_health.core.config import load_config
from code_health.core.context import load_scan_context
from code_health.rules import (
    Blocker,
    ConfigError,
    Context,
    Coverage,
    ExecutionError,
    Options,
    Result,
    Task,
    matches_patterns,
    normalize_segments,
)


def test_sdk_exports() -> None:
    expected = frozenset(
        "Blocker ConfigError Context Coverage ExecutionError "
        "Options Result Task matches_patterns normalize_segments".split()
    )
    assert expected.issubset(set(rules.__all__))
    for name in expected:
        assert hasattr(rules, name)
    assert issubclass(ConfigError, Exception)
    assert issubclass(ExecutionError, Exception)
    assert matches_patterns("src/app.py", ["src/**/*.py"])
    assert normalize_segments("a/./b/../c") == "a/c"
    for removed in ("Category", "CustomCheck", "CheckResult", "blocker_id"):
        assert not hasattr(models, removed)


def test_blocker_order_and_result_to_dict() -> None:
    b_reg_a = Blocker(rule="r", message="m", path="a.py", line=2)
    b_reg_b = Blocker(rule="r", message="m", path="b.py", line=1)
    b_ord_2 = Blocker(rule="c", message="two", order=(2, ("x", "y")))
    b_ord_1 = Blocker(rule="c", message="one", order=(2, ("a", "b")))
    res = Result(
        blockers=[b_ord_2, b_reg_b, b_ord_1, b_reg_a],
        notes=["note1"],
        errors=["err1"],
        coverage=Coverage(
            languages={"python": {"files": 2, "missing": 1}}, missing=["b.py"]
        ),
        data={"secret": 123},
        reducer=lambda _ctx, own, _children: own,
    )
    assert [b.message for b in res.sorted_blockers()] == ["m", "m", "one", "two"]
    payload = res.to_dict()
    assert set(payload) == {"blockers", "notes", "errors", "coverage"}
    blockers_payload = payload["blockers"]
    assert isinstance(blockers_payload, list)
    assert all(
        "order" not in item and "cycle_order" not in item for item in blockers_payload
    )


def test_result_merge_sums_coverage_and_drops_reducer() -> None:
    r1 = Result(
        blockers=[Blocker(rule="r1", message="m1")],
        notes=["n1"],
        errors=["e1"],
        coverage=Coverage(
            languages={"python": {"files": 2, "missing": 1}},
            missing=["a.py", "b.py"],
        ),
        incomplete=False,
        data="payload1",
        reducer=lambda _ctx, own, _children: own,
    )
    r2 = Result(
        blockers=[Blocker(rule="r2", message="m2")],
        notes=["n2"],
        errors=[],
        coverage=Coverage(
            languages={
                "python": {"files": 3, "missing": 0},
                "zig": {"files": 1, "missing": 1},
            },
            missing=["b.py", "c.py"],
        ),
        incomplete=True,
        data="payload2",
    )
    merged = Result.merge([r1, r2])
    assert len(merged.blockers) == 2
    assert merged.notes == ["n1", "n2"]
    assert merged.errors == ["e1"]
    assert merged.incomplete is True
    assert merged.data is None
    assert merged.reducer is None
    assert merged.coverage is not None
    assert merged.coverage.languages == {
        "python": {"files": 5, "missing": 1},
        "zig": {"files": 1, "missing": 1},
    }
    assert merged.coverage.missing == ["a.py", "b.py", "c.py"]
    assert Result.merge([Result()]).coverage is None


def test_options_and_task_defaults() -> None:
    opts = Options()
    assert opts.enabled is True
    assert opts.includes == []
    assert opts.excludes == []

    @dataclass(slots=True)
    class CustomSettings(Options):
        threshold: int = 5

    class CustomTask(Task[CustomSettings]):
        options_type = CustomSettings

    assert Task.options_type is Options
    assert CustomTask.options_type is CustomSettings
    base = Task()
    with pytest.raises(NotImplementedError):
        base.run(None)  # type: ignore[arg-type]


def test_context_delegation_and_spawn_validation(tmp_path: Path) -> None:
    root_opts = Options(includes=["src/**"])
    sub_opts = Options(includes=["sub/**"])
    merged_opts = Options(includes=["src/**", "sub/**"])
    root_cfg = SimpleNamespace(sections={"my-rule": root_opts}, layers=[])
    sub_cfg = SimpleNamespace(sections={"my-rule": sub_opts}, layers=[])
    merged_cfg = SimpleNamespace(
        sections={"my-rule": merged_opts},
        layers=[("", root_cfg), ("sub", sub_cfg)],
    )

    class FakeScan:
        repo = tmp_path
        config = merged_cfg
        root_config = root_cfg

        def section_for(self, name: str, rel: str) -> Options:
            assert name == "my-rule"
            return sub_opts if rel.startswith("sub") else root_opts

        def governing_base(self, rel: str) -> str:
            return "sub" if rel.startswith("sub") else ""

        def files_for(self, name: str) -> list[str]:
            return ["common.txt"] if name == "common" else ["src/a.py"]

        def unfiltered_paths(self) -> list[str]:
            return ["src/a.py", "ignored.py"]

        def all_present_files(self) -> list[str]:
            return ["src/a.py", ".git/HEAD"]

        def read_text(self, rel: str) -> str:
            return f"content:{rel}"

    dispatched: list[tuple[Task[object], ...]] = []
    ctx: Context[Options] = Context(
        FakeScan(),  # type: ignore[arg-type]
        "my-rule",
        dispatched.append,
    )
    assert ctx.repo == tmp_path
    assert ctx.config is root_opts
    assert ctx.merged_config is merged_opts
    assert ctx.config is not ctx.merged_config
    assert ctx.config_for("top.py") is root_opts
    assert ctx.config_for("sub/x.py") is sub_opts
    assert ctx.layers == [("", root_opts), ("sub", sub_opts)]
    assert ctx.governing_base("sub/x.py") == "sub"
    assert ctx.files_for() == ["src/a.py"]
    assert ctx.common_files() == ["common.txt"]
    assert ctx.unfiltered_paths() == ["src/a.py", "ignored.py"]
    assert ctx.all_present_files() == ["src/a.py", ".git/HEAD"]
    assert ctx.read_text("a.py") == "content:a.py"
    assert ctx.spawn() is None
    assert dispatched == []

    child = Task()
    assert ctx.spawn(child) is None
    assert dispatched == [(child,)]

    with pytest.raises(TypeError, match="Task instances"):
        ctx.spawn("not-a-task")  # type: ignore[arg-type]

    # Legacy underscored attribute fallback must not be used.
    legacy_cfg = SimpleNamespace(sections={}, my_rule=root_opts, layers=[])
    legacy_scan = SimpleNamespace(
        repo=tmp_path,
        config=legacy_cfg,
        root_config=legacy_cfg,
    )
    legacy_ctx: Context[Options] = Context(
        legacy_scan,  # type: ignore[arg-type]
        "my-rule",
        dispatched.append,
    )
    with pytest.raises(KeyError, match="my-rule"):
        _ = legacy_ctx.config
    with pytest.raises(KeyError, match="my-rule"):
        _ = legacy_ctx.merged_config


def test_context_root_layer_and_merged_config_distinct(tmp_path: Path) -> None:
    @dataclass(slots=True)
    class LayeredSettings(Options):
        threshold: int = 10
        tags: list[str] = field(default_factory=list)

        @classmethod
        def merge(cls, parent: dict[str, Any], child: dict[str, Any]) -> dict[str, Any]:
            merged = dict(parent)
            for key, value in child.items():
                prior = merged.get(key)
                if key == "tags" and isinstance(value, list):
                    merged[key] = [*(prior if isinstance(prior, list) else []), *value]
                else:
                    merged[key] = value
            return merged

    (tmp_path / ".code-health.toml").write_text(
        '[sample-rule]\nthreshold = 10\ntags = ["root"]\n',
        encoding="utf-8",
    )
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / ".code-health.toml").write_text(
        '[sample-rule]\nthreshold = 2\ntags = ["sub"]\n',
        encoding="utf-8",
    )
    scan = load_scan_context(
        tmp_path, load_config(tmp_path, {"sample-rule": LayeredSettings})
    )
    ctx: Context[LayeredSettings] = Context(scan, "sample-rule", lambda _tasks: None)

    assert ctx.config.threshold == 10
    assert ctx.config.tags == ["root"]
    assert ctx.config_for("top.py").threshold == 10
    assert ctx.config_for("top.py").tags == ["root"]
    assert ctx.config_for("sub/a.py").threshold == 2
    assert ctx.config_for("sub/a.py").tags == ["root", "sub"]
    assert [(b, s.threshold, s.tags) for b, s in ctx.layers] == [
        ("", 10, ["root"]),
        ("sub", 2, ["root", "sub"]),
    ]
    assert ctx.merged_config.threshold == 2
    assert ctx.merged_config.tags == ["root", "sub"]

    nested_only = tmp_path / "nested_only"
    (nested_only / "only").mkdir(parents=True)
    (nested_only / "only" / ".code-health.toml").write_text(
        '[sample-rule]\nthreshold = 7\ntags = ["nested"]\n',
        encoding="utf-8",
    )
    nested_scan = load_scan_context(
        nested_only, load_config(nested_only, {"sample-rule": LayeredSettings})
    )
    nested_ctx: Context[LayeredSettings] = Context(
        nested_scan, "sample-rule", lambda _tasks: None
    )
    assert nested_ctx.config.enabled is False
    assert nested_ctx.config.threshold == 10
    assert nested_ctx.config_for("only/a.py").enabled is True
    assert nested_ctx.config_for("only/a.py").threshold == 7
    assert nested_ctx.merged_config.enabled is True
    assert nested_ctx.merged_config.threshold == 7
    assert nested_ctx.merged_config.tags == ["nested"]
