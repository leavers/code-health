"""Tests for code_health.loader discovery, validation, and isolation."""

from __future__ import annotations

import importlib
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pytest

from code_health.errors import ConfigError, ExecutionError, UsageError
from code_health.loader import API_VERSION, discover, load_rules
from code_health.rules import Task

from ..support import (
    isolated_loader_state,
    marker_rule_source,
    write_replacing_rule,
    write_rule_package,
    write_rules_root,
    write_sentinel_init,
)


def _run_rule_marker(rule_cls: type[Task]) -> str:
    """Top-level helper for multiprocessing worker execution."""
    return str(getattr(rule_cls, "MARKER"))


def _write_marker_repo(repo: Path, rule_id: str, marker: str) -> None:
    write_rule_package(repo, rule_id, marker_rule_source(marker))


@pytest.fixture(autouse=True)
def _isolate_sys_state() -> object:
    with isolated_loader_state():
        yield


def test_discover_reads_manifests_without_executing_python(tmp_path: Path) -> None:
    sentinel = tmp_path / "imported.txt"
    rule_dir = write_rule_package(
        tmp_path,
        "alpha-rule",
        "raise RuntimeError('must not execute during discover')\n",
        description="Alpha check",
    )
    write_sentinel_init(rule_dir, sentinel)
    pkg_dir = tmp_path / ".code-health" / "rules" / "code_health_rules"
    shared = pkg_dir / "shared"
    shared.mkdir(parents=True)
    (shared / "__init__.py").write_text("raise RuntimeError('shared')\n")
    hidden = pkg_dir / "_internal"
    hidden.mkdir(parents=True)
    (hidden / "rule.toml").write_text(
        'id = "bad"\napi-version = 1\ndescription = "x"\n'
    )

    manifests = discover(tmp_path)

    assert list(manifests) == ["alpha-rule"]
    manifest = manifests["alpha-rule"]
    assert manifest.api_version == API_VERSION
    assert manifest.description == "Alpha check"
    assert manifest.import_path == "code_health_rules.alpha_rule.rule"
    assert manifest.search_root == tmp_path / ".code-health" / "rules"
    assert manifest.path == pkg_dir / "alpha_rule"
    assert not sentinel.exists()


def test_discover_and_load_reject_direct_and_env_packages(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    direct_dir = write_rules_root(repo, "direct-rule")
    direct_sentinel = tmp_path / "direct.txt"
    write_sentinel_init(direct_dir, direct_sentinel)

    env_root = tmp_path / "env_rules"
    env_dir = write_rules_root(env_root, "env-rule")
    env_sentinel = tmp_path / "env.txt"
    write_sentinel_init(env_dir, env_sentinel)
    sys.path.insert(0, str(env_root))

    assert discover(repo) == {}
    with pytest.raises(UsageError, match="unknown rule env-rule"):
        load_rules(repo, ("env-rule",))
    with pytest.raises(UsageError, match="unknown rule direct-rule"):
        load_rules(repo, ("direct-rule",))

    # Even if an unrelated package was imported previously, discovery ignores it.
    importlib.import_module("code_health_rules.env_rule")
    assert env_sentinel.exists()
    assert discover(repo) == {}
    assert not direct_sentinel.exists()


@pytest.mark.parametrize(
    ("dir_name", "toml_text", "match"),
    [
        ("bad", "not valid toml = [", "invalid rule manifest"),
        (
            "bad",
            'id = "bad"\napi-version = 1\ndescription = "ok"\nextra = 1\n',
            "unknown manifest field",
        ),
        (
            "bad",
            'id = "Bad_Id"\napi-version = 1\ndescription = "ok"\n',
            "invalid rule id",
        ),
        (
            "check",
            'id = "check"\napi-version = 1\ndescription = "ok"\n',
            "reserved rule id",
        ),
        (
            "other_name",
            'id = "my-rule"\napi-version = 1\ndescription = "ok"\n',
            "does not match",
        ),
        (
            "bad",
            'id = "bad"\napi-version = true\ndescription = "ok"\n',
            "must be an integer",
        ),
        (
            "bad",
            'id = "bad"\napi-version = 2\ndescription = "ok"\n',
            "incompatible api-version",
        ),
        (
            "bad",
            'id = "bad"\napi-version = 1\ndescription = "   "\n',
            "non-empty string",
        ),
    ],
)
def test_discover_rejects_invalid_manifests(
    tmp_path: Path, dir_name: str, toml_text: str, match: str
) -> None:
    rule_dir = tmp_path / ".code-health" / "rules" / "code_health_rules" / dir_name
    rule_dir.mkdir(parents=True)
    (rule_dir / "rule.toml").write_text(toml_text, encoding="utf-8")

    with pytest.raises(ConfigError, match=match):
        discover(tmp_path)


@pytest.mark.parametrize("value", ["42", '"Bad_Id"', '"common"', '"new-rule"'])
def test_discover_rejects_invalid_replaces(tmp_path: Path, value: str) -> None:
    rule_dir = write_rule_package(tmp_path, "new-rule")
    with (rule_dir / "rule.toml").open("a") as manifest:
        manifest.write(f"replaces = {value}\n")
    with pytest.raises(ConfigError, match="invalid replaces"):
        discover(tmp_path)


def test_discover_rejects_duplicate_replacements(tmp_path: Path) -> None:
    write_replacing_rule(tmp_path, "alpha", replaces="old-rule")
    write_replacing_rule(tmp_path, "beta", replaces="old-rule")
    with pytest.raises(ConfigError, match="both replace old-rule"):
        discover(tmp_path)


def test_discover_rejects_invalid_utf8_manifest_with_path(tmp_path: Path) -> None:
    rule_dir = tmp_path / ".code-health" / "rules" / "code_health_rules" / "bad"
    rule_dir.mkdir(parents=True)
    manifest_path = rule_dir / "rule.toml"
    manifest_path.write_bytes(b"\xff")

    with pytest.raises(ConfigError) as exc_info:
        discover(tmp_path)
    assert str(manifest_path) in str(exc_info.value)


def test_discover_rejects_broken_symlinks_and_non_dir_roots(tmp_path: Path) -> None:
    dot_file = tmp_path / "dot_file"
    dot_file.mkdir()
    (dot_file / ".code-health").write_text("file", encoding="utf-8")
    with pytest.raises(ConfigError, match="not a directory"):
        discover(dot_file)

    dot_broken = tmp_path / "dot_broken"
    dot_broken.mkdir()
    (dot_broken / ".code-health").symlink_to(tmp_path / "missing_dot")
    with pytest.raises(ConfigError, match="broken .code-health symlink"):
        discover(dot_broken)

    rules_file = tmp_path / "rules_file"
    (rules_file / ".code-health").mkdir(parents=True)
    (rules_file / ".code-health" / "rules").write_text("file", encoding="utf-8")
    with pytest.raises(ConfigError, match="not a directory"):
        discover(rules_file)

    rules_broken = tmp_path / "rules_broken"
    (rules_broken / ".code-health").mkdir(parents=True)
    (rules_broken / ".code-health" / "rules").symlink_to(tmp_path / "missing_rules")
    with pytest.raises(ConfigError, match="broken rules symlink"):
        discover(rules_broken)

    pkg_file = tmp_path / "pkg_file"
    (pkg_file / ".code-health" / "rules").mkdir(parents=True)
    (pkg_file / ".code-health" / "rules" / "code_health_rules").write_text("file")
    with pytest.raises(ConfigError, match="not a directory"):
        discover(pkg_file)

    pkg_broken = tmp_path / "pkg_broken"
    (pkg_broken / ".code-health" / "rules").mkdir(parents=True)
    (pkg_broken / ".code-health" / "rules" / "code_health_rules").symlink_to(
        tmp_path / "missing_pkg"
    )
    with pytest.raises(ConfigError, match="broken rules package symlink"):
        discover(pkg_broken)

    rule_broken = tmp_path / "rule_broken"
    (rule_broken / ".code-health" / "rules" / "code_health_rules").mkdir(parents=True)
    (rule_broken / ".code-health" / "rules" / "code_health_rules" / "alpha").symlink_to(
        tmp_path / "missing_rule"
    )
    with pytest.raises(ConfigError, match="broken rule symlink"):
        discover(rule_broken)


def test_load_rules_validates_contract_and_error_exit_categories(
    tmp_path: Path,
) -> None:
    write_rule_package(tmp_path, "missing-rule-py")
    (
        tmp_path / ".code-health" / "rules" / "code_health_rules" / "missing_rule_py"
    ).joinpath("rule.py").unlink()
    write_rule_package(tmp_path, "no-task", rule_source="class Rule:\n    pass\n")
    write_rule_package(
        tmp_path,
        "config-boom",
        rule_source=(
            "from code_health.rules import ConfigError\n"
            "raise ConfigError('bad rule setup')\n"
        ),
    )
    write_rule_package(
        tmp_path,
        "runtime-boom",
        rule_source="raise RuntimeError('import crash')\n",
    )

    with pytest.raises(UsageError, match="unknown rule"):
        load_rules(tmp_path, ("nope",))
    with pytest.raises(ConfigError, match="missing rule.py"):
        load_rules(tmp_path, ("missing-rule-py",))
    with pytest.raises(ExecutionError, match="Rule\\(Task\\)"):
        load_rules(tmp_path, ("no-task",))
    with pytest.raises(ConfigError, match="bad rule setup"):
        load_rules(tmp_path, ("config-boom",))
    with pytest.raises(ExecutionError, match="import crash"):
        load_rules(tmp_path, ("runtime-boom",))


def test_load_rules_switches_projects_and_blocks_shadow_packages(
    tmp_path: Path,
) -> None:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_ns = tmp_path / "repo_ns"
    for repo, marker in ((repo_a, "A"), (repo_b, "B")):
        shared = repo / ".code-health" / "rules" / "code_health_rules" / "shared"
        shared.mkdir(parents=True)
        (shared / "__init__.py").write_text(f'TAG = "{marker}"\n', encoding="utf-8")
        write_rule_package(
            repo,
            "same-rule",
            rule_source=(
                "from code_health.rules import Result, Task\n"
                "from code_health_rules.shared import TAG\n\n\n"
                "class Rule(Task):\n"
                "    MARKER = TAG\n\n"
                "    def run(self, ctx):\n"
                "        return Result(notes=[TAG])\n"
            ),
        )

    loaded_a = load_rules(repo_a, ("same-rule",))
    assert getattr(loaded_a["same-rule"], "MARKER") == "A"
    root_a = str(repo_a / ".code-health" / "rules")
    assert sys.path[0] == root_a

    loaded_b = load_rules(repo_b, ("same-rule",))
    assert getattr(loaded_b["same-rule"], "MARKER") == "B"
    root_b = str(repo_b / ".code-health" / "rules")
    assert sys.path[0] == root_b
    assert root_a not in sys.path

    # Missing package __init__.py must fail before Python falls through to root_a.
    write_rule_package(repo_ns, "ns-rule")
    (repo_ns / ".code-health" / "rules" / "code_health_rules" / "__init__.py").unlink()
    sys.path.append(root_a)
    with pytest.raises(ConfigError, match="missing __init__.py"):
        load_rules(repo_ns, ("ns-rule",))


def test_load_rules_preserves_logical_symlink_path_and_retargeting(
    tmp_path: Path,
) -> None:
    ext_a = tmp_path / "ext_a"
    ext_b = tmp_path / "ext_b"
    repo = tmp_path / "repo"
    dot_dir = repo / ".code-health"
    dot_dir.mkdir(parents=True)
    for ext, marker in ((ext_a, "EXT_A"), (ext_b, "EXT_B")):
        write_rules_root(ext, "link-rule", marker_rule_source(marker))

    link = dot_dir / "rules"
    link.symlink_to(ext_a)
    manifest = discover(repo)["link-rule"]
    assert manifest.search_root == link
    assert manifest.path == link / "code_health_rules" / "link_rule"

    loaded_a = load_rules(repo, ("link-rule",))["link-rule"]
    assert getattr(loaded_a, "MARKER") == "EXT_A"
    assert sys.path[0] == str(link)
    mod_file = getattr(sys.modules["code_health_rules.link_rule.rule"], "__file__")
    assert str(mod_file).startswith(str(link))

    link.unlink()
    link.symlink_to(ext_b)
    loaded_b = load_rules(repo, ("link-rule",))["link-rule"]
    assert getattr(loaded_b, "MARKER") == "EXT_B"
    assert sys.path[0] == str(link)


def test_loader_independent_of_cwd_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "project"
    other = tmp_path / "other"
    other.mkdir()
    _write_marker_repo(repo, "cwd-rule", "CWD_OK")

    monkeypatch.chdir(tmp_path)
    manifest = discover(Path("project"))["cwd-rule"]
    expected_root = repo / ".code-health" / "rules"
    assert manifest.search_root == expected_root
    cls = load_rules(Path("project"), ("cwd-rule",))["cwd-rule"]
    assert getattr(cls, "MARKER") == "CWD_OK"
    assert sys.path[0] == str(expected_root)

    monkeypatch.chdir(other)
    assert discover(repo)["cwd-rule"].search_root == expected_root
    assert getattr(load_rules(repo, ("cwd-rule",))["cwd-rule"], "MARKER") == "CWD_OK"


def test_load_rules_works_across_forkserver_workers(tmp_path: Path) -> None:
    repo_a = tmp_path / "mp_a"
    repo_b = tmp_path / "mp_b"
    _write_marker_repo(repo_a, "mp-rule", "MP_A")
    _write_marker_repo(repo_b, "mp-rule", "MP_B")

    cls_a = load_rules(repo_a, ("mp-rule",))["mp-rule"]
    with ProcessPoolExecutor(max_workers=1) as executor:
        assert executor.submit(_run_rule_marker, cls_a).result() == "MP_A"

    cls_b = load_rules(repo_b, ("mp-rule",))["mp-rule"]
    with ProcessPoolExecutor(max_workers=1) as executor:
        assert executor.submit(_run_rule_marker, cls_b).result() == "MP_B"
