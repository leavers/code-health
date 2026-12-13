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
    (tmp_path / "code-health.toml").write_text(
        "[duplication]\nmin-lines = 4\n[common]\nincludes = ['docs/**']\n",
        encoding="utf-8",
    )

    loaded = load_config(tmp_path)
    assert loaded.duplication.min_lines == 4
    assert loaded.common.includes == ["docs/**"]
