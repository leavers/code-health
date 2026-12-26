"""Configuration parsing and validation tests."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from code_health.core.config import BUILTIN_CHECKS, Config, load_config, parse_config
from code_health.core.errors import ConfigError

from ..support import gtk


def test_defaults_enable_seven_builtins_and_disable_gtk_rules(tmp_path: Path) -> None:
    config = load_config(tmp_path)

    assert len(BUILTIN_CHECKS) == 8
    assert config.readability.enabled is True
    assert config.parameter_sanity.enabled is True
    assert config.comment_coverage.enabled is True
    assert config.duplication.enabled is True
    assert config.directory_structure.enabled is True
    assert config.document_quality.enabled is True
    assert config.dependency_direction.enabled is True
    assert config.gtk_rules.configured is False
    assert config.gtk_rules.is_enabled is False
    assert config.custom_checks == {}


def test_gtk_rules_three_state_semantics() -> None:
    absent = parse_config({})
    assert absent.gtk_rules.configured is False
    assert absent.gtk_rules.is_enabled is False

    present_default = parse_config({"gtk-rules": gtk()})
    assert present_default.gtk_rules.configured is True
    assert present_default.gtk_rules.enabled is True
    assert present_default.gtk_rules.is_enabled is True

    explicit_false = parse_config({"gtk-rules": gtk(enabled=False)})
    assert explicit_false.gtk_rules.configured is True
    assert explicit_false.gtk_rules.enabled is False
    assert explicit_false.gtk_rules.is_enabled is False


def test_builtin_checks_support_enabled_false_and_reject_non_bool() -> None:
    config = parse_config(
        {
            "readability": {"enabled": False, "includes": ["src/**"]},
            "duplication": {"enabled": False, "excludes": ["gen/**"]},
        }
    )

    assert config.readability.enabled is False
    assert config.readability.includes == ["src/**"]
    assert config.duplication.enabled is False
    assert config.duplication.excludes == ["gen/**"]

    with pytest.raises(ConfigError, match="boolean"):
        parse_config({"readability": {"enabled": "false"}})


def test_legacy_keys_severity_and_singular_exclude_are_rejected() -> None:
    with pytest.raises(ConfigError, match="unknown"):
        parse_config({"gtk-rules": gtk(severity="blocker")})

    with pytest.raises(ConfigError, match="unknown"):
        parse_config({"gtk-rules": gtk(exclude=["src/generated/**"])})


def test_custom_checks_parse_and_preserve_option_keys() -> None:
    config = parse_config(
        {
            "custom-checks": {
                "my-arch": {
                    "command": ["uv", "run", "scripts/arch.py"],
                    "includes": ["src/**/*.zig"],
                    "excludes": ["src/gen/**"],
                    "timeout": 45,
                    "options": {"forbidden-imports": ["legacy"]},
                }
            }
        }
    )

    check = config.custom_checks["my-arch"]
    assert check.name == "my-arch"
    assert check.command == ["uv", "run", "scripts/arch.py"]
    assert check.includes == ["src/**/*.zig"]
    assert check.excludes == ["src/gen/**"]
    assert check.timeout == 45.0
    assert check.options == {"forbidden-imports": ["legacy"]}
    assert check.enabled is True


def test_custom_checks_reject_invalid_names_commands_and_collisions() -> None:
    with pytest.raises(ConfigError, match="built-in"):
        parse_config({"custom-checks": {"readability": {"command": ["echo"]}}})

    with pytest.raises(ConfigError, match="reserved"):
        parse_config({"custom-checks": {"check": {"command": ["echo"]}}})

    with pytest.raises(ConfigError, match="command"):
        parse_config({"custom-checks": {"arch": {"command": []}}})

    with pytest.raises(ConfigError, match="timeout"):
        parse_config({"custom-checks": {"arch": {"command": ["echo"], "timeout": 0}}})

    with pytest.raises(ConfigError, match="options"):
        parse_config(
            {
                "custom-checks": {
                    "arch": {"command": ["echo"], "options": {"when": date(2026, 1, 1)}}
                }
            }
        )


def test_unknown_keys_and_invalid_values_rejected() -> None:
    with pytest.raises(ConfigError, match="extra"):
        parse_config({"readability": {}, "extra": 1})

    with pytest.raises(ConfigError, match="integer"):
        parse_config({"readability": {"max-function-lines": 80.5}})

    with pytest.raises(ConfigError, match="lint_rules"):
        parse_config({"gtk-rules": gtk(**{"lint-rules": [" "]})})


def test_load_config_reads_toml_and_defaults_on_missing(tmp_path: Path) -> None:
    assert isinstance(load_config(tmp_path), Config)
    (tmp_path / ".code-health.toml").write_text(
        "[duplication]\nmin-lines = 4\n[common]\nincludes = ['docs/**']\n",
        encoding="utf-8",
    )

    loaded = load_config(tmp_path)
    assert loaded.duplication.min_lines == 4
    assert loaded.common.includes == ["docs/**"]


def test_nested_config_layers_merge_and_scope(tmp_path: Path) -> None:
    (tmp_path / ".code-health.toml").write_text(
        '[common]\nexcludes = ["dist/"]\n[directory-structure]\nmax-code-files = 5\n',
        encoding="utf-8",
    )
    (tmp_path / "sub" / "inner").mkdir(parents=True)
    (tmp_path / "sibling").mkdir()
    (tmp_path / "sub" / ".code-health.toml").write_text(
        "[common]\n"
        'excludes = ["generated/"]\n'
        "[directory-structure]\n"
        "max-code-files = 2\n",
        encoding="utf-8",
    )
    config = load_config(tmp_path)
    assert config.directory_structure.max_code_files == 2
    assert "generated/" in config.common.excludes

    (tmp_path / "sub" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "sub" / "inner" / "b.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "sub" / "generated" / "c.py").parent.mkdir()
    (tmp_path / "sub" / "generated" / "c.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "sibling" / "generated").mkdir()
    (tmp_path / "sibling" / "generated" / "c.py").write_text(
        "x = 1\n", encoding="utf-8"
    )

    from code_health.core.context import load_scan_context

    ctx = load_scan_context(tmp_path, config)
    files = ctx.files_for("directory-structure")
    # Child exclude `generated/` is relative to `sub/`, not repo root.
    assert "sub/generated/c.py" not in files
    assert "sibling/generated/c.py" in files
    assert ctx.section_for("directory-structure", "sub/inner/b.py").max_code_files == 2
    assert (
        ctx.section_for("directory-structure", "sibling/generated/c.py").max_code_files
        == 5
    )


def test_legacy_config_name_and_nested_custom_checks_rejected(tmp_path: Path) -> None:
    (tmp_path / "code-health.toml").write_text("", encoding="utf-8")
    with pytest.raises(ConfigError, match=r"\.code-health\.toml"):
        load_config(tmp_path)
    (tmp_path / "code-health.toml").unlink()

    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / ".code-health.toml").write_text(
        '[custom-checks.foo]\ncommand = ["true"]\n', encoding="utf-8"
    )
    with pytest.raises(ConfigError, match="root"):
        load_config(tmp_path)


def test_nested_common_excludes_relative_to_layer(tmp_path: Path) -> None:
    (tmp_path / ".code-health.toml").write_text(
        '[common]\nincludes = ["**/*.py"]\n', encoding="utf-8"
    )
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / ".code-health.toml").write_text(
        '[common]\nexcludes = ["local_only.py"]\n', encoding="utf-8"
    )
    (tmp_path / "local_only.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "sub" / "local_only.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "sub" / "keep.py").write_text("x = 1\n", encoding="utf-8")

    from code_health.core.context import load_scan_context

    files = load_scan_context(tmp_path, load_config(tmp_path)).files_for("readability")
    assert "local_only.py" in files
    assert "sub/local_only.py" not in files
    assert "sub/keep.py" in files


def test_nested_config_governs_own_directory_not_config_file(
    tmp_path: Path,
) -> None:
    from code_health.checks.directory_structure import invoke as directory_structure
    from code_health.core.context import load_scan_context

    (tmp_path / "ui").mkdir()
    for name in ("a.blp", "b.blp", "c.css"):
        (tmp_path / "ui" / name).write_text("x\n", encoding="utf-8")
    (tmp_path / "ui" / ".code-health.toml").write_text(
        "[directory-structure]\nmax-code-files = 3\n", encoding="utf-8"
    )
    ctx = load_scan_context(tmp_path, load_config(tmp_path))
    assert ctx.section_for("directory-structure", "ui").max_code_files == 3
    result = directory_structure(ctx)
    assert result.blockers == []


def test_dependency_direction_package_cycle_defaults_and_parsing() -> None:
    defaults = parse_config({})
    for lang in ("python", "zig", "typescript"):
        sub = getattr(defaults.dependency_direction, lang)
        assert sub.package_cycles is False
        assert sub.allow_cycles == []
        assert sub.ignore_cycles == []
    assert defaults.dependency_direction.zig.include_zig_tests is False
    assert defaults.dependency_direction.typescript.tsconfig == "tsconfig.json"

    parsed = parse_config(
        {
            "dependency-direction": {
                "python": {
                    "package-cycles": True,
                    "allow-cycles": [["src/a", "src/b"]],
                    "ignore-cycles": ["legacy"],
                }
            }
        }
    )
    py = parsed.dependency_direction.python
    assert py.package_cycles is True
    assert py.allow_cycles == [["src/a", "src/b"]]
    assert py.ignore_cycles == ["legacy"]
    with pytest.raises(ConfigError):
        parse_config(
            {"dependency-direction": {"python": {"allow-cycles": [["/abs", "b"]]}}}
        )


@pytest.mark.parametrize(
    "bad_allow",
    [
        [["only-one"]],
        [["a", "a"]],
        [["./a", "a"]],
        [[]],
        [["a", "  "]],
    ],
)
def test_invalid_allow_cycles_rejected_by_parse_and_cli(
    tmp_path: Path, bad_allow: list[list[str]]
) -> None:
    from code_health.cli import main

    with pytest.raises(ConfigError):
        parse_config({"dependency-direction": {"python": {"allow-cycles": bad_allow}}})

    formatted = ", ".join(
        "[" + ", ".join(f'"{item}"' for item in entry) + "]" for entry in bad_allow
    )
    (tmp_path / ".code-health.toml").write_text(
        f"[dependency-direction.python]\nallow-cycles = [{formatted}]\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_config(tmp_path)
    assert main(["check", str(tmp_path)]) == 2


def test_nested_allow_cycles_duplicate_and_root_escape_rejected(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / ".code-health.toml").write_text(
        '[dependency-direction.python]\nallow-cycles = [["a", "b", "a"]]\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="duplicate"):
        load_config(tmp_path)

    (tmp_path / "sub" / ".code-health.toml").write_text(
        '[dependency-direction.python]\nallow-cycles = [["../../out", "a"]]\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="escapes"):
        load_config(tmp_path)


def test_nested_dependency_direction_merges_and_rebases_allow_cycles(
    tmp_path: Path,
) -> None:
    from code_health.core.context import load_scan_context

    (tmp_path / ".code-health.toml").write_text(
        "[dependency-direction.python]\n"
        "package-cycles = true\n"
        'allow-cycles = [["src/a", "src/b"]]\n'
        'ignore-cycles = ["root-pat"]\n',
        encoding="utf-8",
    )
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / ".code-health.toml").write_text(
        "[dependency-direction.python]\n"
        'allow-cycles = [["c", "d"], ["b", "a"]]\n'
        'ignore-cycles = ["sub-pat"]\n',
        encoding="utf-8",
    )

    config = load_config(tmp_path)
    py = config.dependency_direction.python
    assert py.package_cycles is True
    assert py.allow_cycles == [["src/a", "src/b"], ["src/c", "src/d"]]
    assert py.ignore_cycles == ["root-pat", "sub-pat"]
    assert all(
        not pkg.startswith("src/src/") for entry in py.allow_cycles for pkg in entry
    )

    ctx = load_scan_context(tmp_path, config)
    root_py = ctx.config_for("top.py").dependency_direction.python
    sub_py = ctx.config_for("src/c/mod.py").dependency_direction.python
    assert root_py.allow_cycles == [["src/a", "src/b"]]
    assert set(map(tuple, sub_py.allow_cycles)) == {
        ("src/a", "src/b"),
        ("src/c", "src/d"),
    }


def test_nested_package_cycles_false_preserves_parent_allow_cycles(
    tmp_path: Path,
) -> None:
    (tmp_path / ".code-health.toml").write_text(
        "[dependency-direction.python]\n"
        "package-cycles = true\n"
        'allow-cycles = [["src/a", "src/b"]]\n',
        encoding="utf-8",
    )
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / ".code-health.toml").write_text(
        "[dependency-direction.python]\npackage-cycles = false\n",
        encoding="utf-8",
    )

    py = load_config(tmp_path).dependency_direction.python
    assert py.package_cycles is False
    assert py.allow_cycles == [["src/a", "src/b"]]


def test_zig_and_typescript_package_cycle_options_and_tsconfig_rebase(
    tmp_path: Path,
) -> None:
    (tmp_path / ".code-health.toml").write_text(
        "[dependency-direction.zig]\npackage-cycles = true\ninclude-zig-tests = true\n",
        encoding="utf-8",
    )
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / ".code-health.toml").write_text(
        "[dependency-direction.typescript]\n"
        "package-cycles = true\n"
        'tsconfig = "configs/tsconfig.json"\n',
        encoding="utf-8",
    )

    dd = load_config(tmp_path).dependency_direction
    assert dd.zig.package_cycles is True
    assert dd.zig.include_zig_tests is True
    assert dd.typescript.package_cycles is True
    assert dd.typescript.tsconfig == "sub/configs/tsconfig.json"

    with pytest.raises(ConfigError, match="tsconfig"):
        parse_config({"dependency-direction": {"typescript": {"tsconfig": "  "}}})


def test_dependency_direction_rejects_absolute_paths(tmp_path: Path) -> None:
    from code_health.cli import main

    (tmp_path / ".code-health.toml").write_text(
        '[dependency-direction.python]\nallow-cycles = [["/abs", "b"]]\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="relative"):
        load_config(tmp_path)
    assert main(["check", str(tmp_path)]) == 2

    (tmp_path / ".code-health.toml").write_text(
        '[dependency-direction.typescript]\ntsconfig = "/etc/tsconfig.json"\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="relative"):
        load_config(tmp_path)
    assert main(["check", str(tmp_path)]) == 2
