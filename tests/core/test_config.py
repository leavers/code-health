"""Generic configuration parsing, layering, hook, and validation tests."""

from __future__ import annotations

import posixpath
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from code_health.core.config import (
    CommonOptions,
    Config,
    configured_names,
    load_config,
    parse_config,
)
from code_health.core.context import load_scan_context
from code_health.core.errors import ConfigError
from code_health.rules import Options


@dataclass(slots=True)
class SimpleSettings:
    """Minimal dummy settings matching the SDK Options contract."""

    enabled: bool = True
    includes: list[str] = field(default_factory=list)
    excludes: list[str] = field(default_factory=list)
    limit: int = 5
    ratio: float = 1.0
    label: str | None = None


@dataclass(frozen=True, slots=True)
class FrozenSettings:
    """Frozen dummy settings to verify non-mutating enabled resolution."""

    enabled: bool = True
    includes: list[str] = field(default_factory=list)
    excludes: list[str] = field(default_factory=list)
    name: str = "default"


@dataclass(slots=True)
class ValidatedSettings:
    """Dummy settings with a validate() hook requiring non-empty canonical."""

    enabled: bool = True
    includes: list[str] = field(default_factory=list)
    excludes: list[str] = field(default_factory=list)
    canonical: str = ""
    min_items: int = 2
    tags: list[str] = field(default_factory=list)

    def validate(self) -> None:
        if not self.canonical.strip():
            raise ConfigError("canonical must be non-empty")
        if self.min_items < 2:
            raise ConfigError("min_items must be at least 2")


@dataclass(slots=True)
class SubTable:
    """Nested dataclass for hook merge/prepare tests."""

    strict: bool = False
    allow_pairs: list[list[str]] = field(default_factory=list)
    ignore: list[str] = field(default_factory=list)
    config_path: str = "default.json"


@dataclass(slots=True)
class HookedSettings:
    """Dummy settings implementing prepare() and merge() class hooks."""

    enabled: bool = True
    includes: list[str] = field(default_factory=list)
    excludes: list[str] = field(default_factory=list)
    sub: SubTable = field(default_factory=SubTable)

    @classmethod
    def prepare(cls, raw: dict[str, Any], base: str) -> None:
        sub = raw.get("sub")
        if not isinstance(sub, dict):
            return
        if "config_path" in sub and isinstance(sub["config_path"], str):
            sub["config_path"] = _rebase(sub["config_path"], base, "sub.config-path")
        if "allow_pairs" in sub and isinstance(sub["allow_pairs"], list):
            sub["allow_pairs"] = [
                _rebase_pair(entry, base) for entry in sub["allow_pairs"]
            ]

    @classmethod
    def merge(cls, parent: dict[str, Any], child: dict[str, Any]) -> dict[str, Any]:
        merged = dict(parent)
        for key, value in child.items():
            if key in ("includes", "excludes") and isinstance(value, list):
                prior = merged.get(key)
                merged[key] = [*(prior if isinstance(prior, list) else []), *value]
            elif key == "sub" and isinstance(value, dict):
                merged["sub"] = _merge_sub(merged.get("sub"), value)
            else:
                merged[key] = value
        return merged

    def validate(self) -> None:
        if not self.sub.config_path.strip():
            raise ConfigError("sub.config-path must be non-empty")


@dataclass(slots=True)
class BadMergeSettings:
    """Dummy settings whose merge hook returns a non-dict."""

    enabled: bool = True
    includes: list[str] = field(default_factory=list)
    excludes: list[str] = field(default_factory=list)

    @classmethod
    def merge(cls, _parent: dict[str, Any], _child: dict[str, Any]) -> Any:
        return ["not-a-dict"]


def _rebase(raw_path: str, base: str, label: str) -> str:
    stripped = raw_path.strip()
    if not stripped or posixpath.isabs(stripped) or stripped.startswith("/"):
        raise ConfigError(f"{label} path {raw_path!r} must be relative and non-empty")
    resolved = posixpath.normpath(posixpath.join(base, stripped) if base else stripped)
    if resolved == ".." or resolved.startswith(("../", "/")):
        raise ConfigError(f"{label} path {raw_path!r} escapes repository root")
    return resolved


def _rebase_pair(entry: Any, base: str) -> list[str]:
    if not isinstance(entry, list) or len(entry) < 2:
        raise ConfigError("sub.allow-pairs entries need at least 2 items")
    seen: set[str] = set()
    for item in entry:
        if not isinstance(item, str):
            raise ConfigError("sub.allow-pairs items must be strings")
        norm = _rebase(item, base, "sub.allow-pairs")
        if norm in seen:
            raise ConfigError(f"duplicate pair entry {norm!r}")
        seen.add(norm)
    return sorted(seen)


def _dedupe_pairs(prior: Any, incoming: list[Any]) -> list[list[str]]:
    seen: set[tuple[str, ...]] = set()
    out: list[list[str]] = []
    for entry in (*(prior if isinstance(prior, list) else []), *incoming):
        sig = tuple(sorted(set(entry)))
        if sig not in seen:
            seen.add(sig)
            out.append(list(sig))
    return out


def _merge_sub(prior: Any, child: dict[str, Any]) -> dict[str, Any]:
    merged = dict(prior) if isinstance(prior, dict) else {}
    for key, value in child.items():
        if key == "ignore" and isinstance(value, list):
            prev = merged.get(key)
            merged[key] = [*(prev if isinstance(prev, list) else []), *value]
        elif key == "allow_pairs" and isinstance(value, list):
            merged[key] = _dedupe_pairs(merged.get(key), value)
        else:
            merged[key] = value
    return merged


OPTIONS: dict[str, type[Any]] = {
    "alpha-rule": SimpleSettings,
    "beta-rule": SimpleSettings,
    "dir-rule": SimpleSettings,
    "frozen-rule": FrozenSettings,
    "validated-rule": ValidatedSettings,
    "hooked-rule": HookedSettings,
}


def test_absent_config_has_no_implicit_rules(tmp_path: Path) -> None:
    assert configured_names(tmp_path) == ()

    config = load_config(tmp_path, OPTIONS)
    assert isinstance(config, Config)
    assert isinstance(config.common, CommonOptions)
    assert config.sections == {}
    assert len(config.layers) == 1
    assert config.layers[0][0] == ""
    assert config.layers[0][1].sections == {}
    assert "node_modules/" in config.common.excludes


def test_configured_names_preserves_declaration_order_and_skips_rules_dir(
    tmp_path: Path,
) -> None:
    (tmp_path / ".code-health.toml").write_text(
        "[common]\nexcludes = ['dist/']\n[beta-rule]\n[alpha-rule]\n",
        encoding="utf-8",
    )
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / ".code-health.toml").write_text(
        "[dir-rule]\n[alpha-rule]\nlimit = 2\n", encoding="utf-8"
    )
    # Ignored locations: .git and .code-health/rules (including legacy name).
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / ".code-health.toml").write_text("[git-rule]\n", "utf-8")
    rules_dir = tmp_path / ".code-health" / "rules" / "local"
    rules_dir.mkdir(parents=True)
    (rules_dir / ".code-health.toml").write_text("[ignored-rule]\n", "utf-8")
    (rules_dir / "code-health.toml").write_text("[legacy-in-rules]\n", "utf-8")

    assert configured_names(tmp_path) == ("beta-rule", "alpha-rule", "dir-rule")
    loaded = load_config(tmp_path, OPTIONS)
    assert list(loaded.sections) == ["beta-rule", "alpha-rule", "dir-rule"]
    assert list(loaded.layers[0][1].sections) == ["beta-rule", "alpha-rule", "dir-rule"]


def test_parse_config_enabled_false_and_strict_types() -> None:
    config = parse_config(
        {
            "alpha-rule": {"enabled": False, "includes": ["src/**"], "ratio": 2},
            "beta-rule": {"enabled": True, "excludes": ["gen/**"], "label": "ok"},
        },
        OPTIONS,
    )

    assert config.sections["alpha-rule"].enabled is False
    assert config.sections["alpha-rule"].includes == ["src/**"]
    assert config.sections["alpha-rule"].ratio == 2.0
    assert isinstance(config.sections["alpha-rule"].ratio, float)
    assert config.sections["beta-rule"].label == "ok"

    with pytest.raises(ConfigError, match="boolean"):
        parse_config({"alpha-rule": {"enabled": "false"}}, OPTIONS)
    with pytest.raises(ConfigError, match="integer"):
        parse_config({"alpha-rule": {"limit": 5.5}}, OPTIONS)
    with pytest.raises(ConfigError, match="integer"):
        parse_config({"alpha-rule": {"limit": True}}, OPTIONS)
    with pytest.raises(ConfigError, match="array"):
        parse_config({"alpha-rule": {"includes": "src/**"}}, OPTIONS)
    with pytest.raises(ConfigError, match="non-empty"):
        parse_config({"alpha-rule": {"includes": ["   "]}}, OPTIONS)
    with pytest.raises(ConfigError, match="unknown"):
        parse_config({"alpha-rule": {"unknown-field": 1}}, OPTIONS)
    with pytest.raises(ConfigError, match="duplicate"):
        parse_config({"alpha-rule": {"max-x": 1, "max_x": 2}}, OPTIONS)


def test_rejects_unknown_reserved_custom_and_invalid_section_names(
    tmp_path: Path,
) -> None:
    with pytest.raises(ConfigError, match="extra"):
        parse_config({"alpha-rule": {}, "extra": 1}, OPTIONS)
    with pytest.raises(ConfigError, match="unknown"):
        parse_config({"missing-rule": {}}, OPTIONS)
    with pytest.raises(ConfigError, match="unknown"):
        parse_config({"alpha-rule": {}})
    with pytest.raises(ConfigError, match="reserved"):
        parse_config({"check": {}}, OPTIONS)
    with pytest.raises(ConfigError, match="reserved"):
        parse_config({"list": {}}, OPTIONS)
    with pytest.raises(ConfigError, match="custom-checks"):
        parse_config({"custom-checks": {"foo": {"command": ["true"]}}}, OPTIONS)
    with pytest.raises(ConfigError, match="invalid"):
        parse_config({"alpha_rule": {}}, OPTIONS)
    with pytest.raises(ConfigError, match="dataclass"):
        parse_config({"not-dc": {}}, {"not-dc": dict})
    invalid_options: tuple[Any, ...] = (SimpleSettings(), None, 123)
    for bad_options in invalid_options:
        with pytest.raises(ConfigError, match="dataclass"):
            parse_config({"not-dc": {}}, {"not-dc": bad_options})

    (tmp_path / ".code-health.toml").write_text(
        '[custom-checks.foo]\ncommand = ["true"]\n', encoding="utf-8"
    )
    with pytest.raises(ConfigError, match="custom-checks"):
        configured_names(tmp_path)


@pytest.mark.parametrize(
    ("rel_path", "content"),
    [
        (".code-health.toml", b"[alpha-rule]\n\xff = 1\n"),
        ("sub/.code-health.toml", b"\xff"),
        ("sub/.code-health.toml", b"not valid toml = ["),
    ],
)
def test_invalid_utf8_and_malformed_toml_raise_config_error_with_path(
    tmp_path: Path, rel_path: str, content: bytes
) -> None:
    cfg_path = tmp_path / rel_path
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    if cfg_path.parent != tmp_path:
        (tmp_path / ".code-health.toml").write_text("[alpha-rule]\n", encoding="utf-8")
    cfg_path.write_bytes(content)

    for loader in (configured_names, lambda path: load_config(path, OPTIONS)):
        with pytest.raises(ConfigError) as exc_info:
            loader(tmp_path)
        assert str(cfg_path) in str(exc_info.value)


def test_rejects_keyed_and_non_string_patterns_and_invalid_options_type(
    tmp_path: Path,
) -> None:
    with pytest.raises(ConfigError, match="array"):
        parse_config({"alpha-rule": {"includes": {"a": "b"}}}, OPTIONS)
    with pytest.raises(ConfigError, match="array"):
        parse_config({"common": {"excludes": {"a": "b"}}}, OPTIONS)
    with pytest.raises(ConfigError, match="string"):
        parse_config({"alpha-rule": {"includes": [1]}}, OPTIONS)

    cfg = tmp_path / ".code-health.toml"
    cfg.write_text('[alpha-rule.includes]\nkey = "src/**"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="array"):
        load_config(tmp_path, OPTIONS)

    cfg.write_text("[alpha-rule]\nlimit = 1\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="dataclass"):
        load_config(tmp_path, {"alpha-rule": dict})


def test_legacy_config_name_rejected(tmp_path: Path) -> None:
    (tmp_path / "code-health.toml").write_text("", encoding="utf-8")
    with pytest.raises(ConfigError, match=r"\.code-health\.toml"):
        load_config(tmp_path, OPTIONS)
    with pytest.raises(ConfigError, match=r"\.code-health\.toml"):
        configured_names(tmp_path)


def test_validate_hook_invoked_and_skipped_for_nested_placeholder(
    tmp_path: Path,
) -> None:
    with pytest.raises(ConfigError, match="canonical"):
        parse_config({"validated-rule": {}}, OPTIONS)
    with pytest.raises(ConfigError, match="min_items"):
        parse_config(
            {"validated-rule": {"canonical": "use X", "min-items": 1}}, OPTIONS
        )
    with pytest.raises(ConfigError, match="canonical"):
        parse_config({"validated-rule": {"canonical": "  "}}, OPTIONS)

    # Nested-only validated rule must NOT fail validation on root placeholder.
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / ".code-health.toml").write_text(
        '[validated-rule]\ncanonical = "use Y"\ntags = ["a"]\n', encoding="utf-8"
    )
    config = load_config(tmp_path, OPTIONS)
    assert config.sections["validated-rule"].enabled is True
    assert config.sections["validated-rule"].canonical == "use Y"

    ctx = load_scan_context(tmp_path, config)
    assert ctx.section_for("validated-rule", "root.py").enabled is False
    assert ctx.section_for("validated-rule", "sub/file.py").enabled is True
    assert ctx.section_for("validated-rule", "sub/file.py").canonical == "use Y"


def test_nested_enabled_false_and_frozen_settings(tmp_path: Path) -> None:
    (tmp_path / ".code-health.toml").write_text(
        '[alpha-rule]\nlimit = 5\n[frozen-rule]\nname = "root"\n',
        encoding="utf-8",
    )
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / ".code-health.toml").write_text(
        "[alpha-rule]\nenabled = false\n[frozen-rule]\nenabled = false\n",
        encoding="utf-8",
    )

    config = load_config(tmp_path, OPTIONS)
    # Still active at root, so top-level reports enabled=True.
    assert config.sections["alpha-rule"].enabled is True
    assert config.sections["frozen-rule"].enabled is True

    ctx = load_scan_context(tmp_path, config)
    assert ctx.section_for("alpha-rule", "root.py").enabled is True
    assert ctx.section_for("alpha-rule", "sub/a.py").enabled is False
    assert ctx.section_for("frozen-rule", "root.py").enabled is True
    assert ctx.section_for("frozen-rule", "sub/a.py").enabled is False

    # Nested-only rule explicitly disabled stays disabled everywhere.
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / ".code-health.toml").write_text(
        "[beta-rule]\nenabled = false\n", encoding="utf-8"
    )
    config2 = load_config(tmp_path, OPTIONS)
    assert config2.sections["beta-rule"].enabled is False
    ctx2 = load_scan_context(tmp_path, config2)
    assert ctx2.section_for("beta-rule", "root.py").enabled is False
    assert ctx2.section_for("beta-rule", "other/x.py").enabled is False


def test_nested_config_layers_merge_scope_and_hyphenated_layer_rules(
    tmp_path: Path,
) -> None:
    (tmp_path / ".code-health.toml").write_text(
        '[common]\nexcludes = ["dist/"]\n[dir-rule]\nlimit = 5\n',
        encoding="utf-8",
    )
    (tmp_path / "sub" / "inner").mkdir(parents=True)
    (tmp_path / "sibling").mkdir()
    (tmp_path / "sub" / ".code-health.toml").write_text(
        '[common]\nexcludes = ["generated/"]\n[dir-rule]\nlimit = 2\n',
        encoding="utf-8",
    )
    config = load_config(tmp_path, OPTIONS)
    assert config.sections["dir-rule"].limit == 2
    assert "generated/" in config.common.excludes
    assert "dir-rule" in config.layers[1][1].layer_rules
    assert "dir_rule" not in config.layers[1][1].layer_rules

    (tmp_path / "sub" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "sub" / "inner" / "b.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "sub" / "generated").mkdir()
    (tmp_path / "sub" / "generated" / "c.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "sibling" / "generated").mkdir()
    (tmp_path / "sibling" / "generated" / "c.py").write_text(
        "x = 1\n", encoding="utf-8"
    )

    ctx = load_scan_context(tmp_path, config)
    files = ctx.files_for("dir-rule")
    assert "sub/generated/c.py" not in files
    assert "sibling/generated/c.py" in files
    assert ctx.section_for("dir-rule", "sub/inner/b.py").limit == 2
    assert ctx.section_for("dir-rule", "sibling/generated/c.py").limit == 5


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

    files = load_scan_context(tmp_path, load_config(tmp_path, OPTIONS)).files_for(
        "common"
    )
    assert "local_only.py" in files
    assert "sub/local_only.py" not in files
    assert "sub/keep.py" in files


def test_nested_config_governs_own_directory(tmp_path: Path) -> None:
    (tmp_path / "ui").mkdir()
    (tmp_path / "ui" / ".code-health.toml").write_text(
        "[dir-rule]\nlimit = 3\n", encoding="utf-8"
    )
    ctx = load_scan_context(tmp_path, load_config(tmp_path, OPTIONS))
    assert ctx.section_for("dir-rule", "ui").limit == 3
    assert ctx.section_for("dir-rule", "ui").enabled is True
    assert ctx.section_for("dir-rule", "other").enabled is False


def test_prepare_and_merge_hooks_rebase_isolate_and_reject_escapes(
    tmp_path: Path,
) -> None:
    (tmp_path / ".code-health.toml").write_text(
        "[hooked-rule.sub]\n"
        "strict = true\n"
        'allow-pairs = [["src/a", "src/b"]]\n'
        'ignore = ["root-pat"]\n',
        encoding="utf-8",
    )
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / ".code-health.toml").write_text(
        "[hooked-rule.sub]\n"
        'allow-pairs = [["c", "d"], ["b", "a"]]\n'
        'ignore = ["sub-pat"]\n'
        'config-path = "cfg.json"\n',
        encoding="utf-8",
    )
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / ".code-health.toml").write_text(
        "[hooked-rule.sub]\nstrict = false\n", encoding="utf-8"
    )

    config = load_config(tmp_path, OPTIONS)
    sub = config.sections["hooked-rule"].sub
    assert sub.allow_pairs == [["src/a", "src/b"], ["src/c", "src/d"]]
    assert sub.ignore == ["root-pat", "sub-pat"]
    assert sub.config_path == "src/cfg.json"

    ctx = load_scan_context(tmp_path, config)
    root_sub = ctx.section_for("hooked-rule", "top.py").sub
    src_sub = ctx.section_for("hooked-rule", "src/c/mod.py").sub
    other_sub = ctx.section_for("hooked-rule", "other/mod.py").sub
    assert root_sub.strict is True
    assert root_sub.allow_pairs == [["src/a", "src/b"]]
    assert root_sub.ignore == ["root-pat"]
    assert src_sub.strict is True
    assert set(map(tuple, src_sub.allow_pairs)) == {
        ("src/a", "src/b"),
        ("src/c", "src/d"),
    }
    assert other_sub.strict is False
    assert other_sub.allow_pairs == [["src/a", "src/b"]]

    # Reject escaping and absolute paths in prepare().
    (tmp_path / "src" / ".code-health.toml").write_text(
        '[hooked-rule.sub]\nallow-pairs = [["../../out", "a"]]\n', encoding="utf-8"
    )
    with pytest.raises(ConfigError, match="escapes"):
        load_config(tmp_path, OPTIONS)

    with pytest.raises(ConfigError, match="relative"):
        parse_config(
            {"hooked-rule": {"sub": {"config-path": "/etc/cfg.json"}}}, OPTIONS
        )


def test_bad_merge_hook_return_type_rejected(tmp_path: Path) -> None:
    (tmp_path / ".code-health.toml").write_text("[bad-rule]\n", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / ".code-health.toml").write_text(
        "[bad-rule]\n", encoding="utf-8"
    )
    with pytest.raises(ConfigError, match="table"):
        load_config(tmp_path, {"bad-rule": BadMergeSettings})


def test_default_rule_merge_concatenates_patterns_and_overrides_scalars(
    tmp_path: Path,
) -> None:
    (tmp_path / ".code-health.toml").write_text(
        '[alpha-rule]\nincludes = ["a/**"]\nexcludes = ["x"]\nlimit = 10\n',
        encoding="utf-8",
    )
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / ".code-health.toml").write_text(
        '[alpha-rule]\nincludes = ["b/**"]\nexcludes = ["y"]\nlimit = 3\n',
        encoding="utf-8",
    )
    config = load_config(tmp_path, OPTIONS)
    alpha = config.sections["alpha-rule"]
    assert alpha.includes == ["a/**", "b/**"]
    assert alpha.excludes == ["x", "y"]
    assert alpha.limit == 3

    ctx = load_scan_context(tmp_path, config)
    assert ctx.section_for("alpha-rule", "top.py").limit == 10
    assert ctx.section_for("alpha-rule", "sub/f.py").limit == 3
    assert ctx.section_for("alpha-rule", "sub/f.py").includes == ["a/**", "b/**"]


@dataclass(slots=True, kw_only=True)
class RequiredSub:
    """Nested dataclass with a required field."""

    host: str
    port: int = 8080


@dataclass(slots=True, kw_only=True)
class RequiredSettings(Options):
    """Settings with required scalar, mutable, and nested fields."""

    threshold: int
    targets: list[str]
    sub: RequiredSub
    note: str = "default"

    def validate(self) -> None:
        if self.threshold < 1:
            raise ConfigError("threshold must be positive")


@dataclass(slots=True, kw_only=True)
class RequiredEnabledSettings:
    """Settings where even enabled has no default."""

    enabled: bool
    threshold: int


def test_nested_only_rule_with_required_fields_and_optional_defaults(
    tmp_path: Path,
) -> None:
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / ".code-health.toml").write_text(
        "[sample-rule]\n"
        "threshold = 7\n"
        'targets = ["a.py"]\n'
        'note = "sub"\n'
        'includes = ["sub/**"]\n'
        'excludes = ["sub/skip/**"]\n'
        "[sample-rule.sub]\n"
        'host = "example.com"\n'
        "port = 9000\n",
        encoding="utf-8",
    )

    config = load_config(tmp_path, {"sample-rule": RequiredSettings})
    merged = config.sections["sample-rule"]
    assert merged.enabled is True
    assert merged.threshold == 7
    assert merged.targets == ["a.py"]
    assert merged.sub == RequiredSub(host="example.com", port=9000)
    assert merged.note == "sub"
    assert merged.includes == ["sub/**"]
    assert merged.excludes == ["sub/skip/**"]

    ctx = load_scan_context(tmp_path, config)
    root_sec = ctx.section_for("sample-rule", "root.py")
    assert root_sec.enabled is False
    assert root_sec.threshold == 7
    assert root_sec.targets == ["a.py"]
    assert root_sec.sub == RequiredSub(host="example.com", port=9000)
    assert root_sec.note == "default"
    assert root_sec.includes == []
    assert root_sec.excludes == []

    # Disabled placeholder copies required mutable fields deeply.
    root_sec.targets.append("mutated.py")
    root_sec.sub.host = "mutated.local"
    assert merged.targets == ["a.py"]
    assert merged.sub.host == "example.com"

    sub_sec = ctx.section_for("sample-rule", "sub/file.py")
    assert sub_sec.enabled is True
    assert sub_sec.threshold == 7
    assert sub_sec.targets == ["a.py"]
    assert sub_sec.sub == RequiredSub(host="example.com", port=9000)
    assert sub_sec.note == "sub"
    assert sub_sec.includes == ["sub/**"]
    assert sub_sec.excludes == ["sub/skip/**"]


def test_nested_only_required_rule_multiple_siblings_do_not_leak(
    tmp_path: Path,
) -> None:
    for name in ("a", "b", "c"):
        (tmp_path / name).mkdir()
    (tmp_path / "a" / ".code-health.toml").write_text(
        "[sample-rule]\n"
        "threshold = 7\n"
        'targets = ["a.py"]\n'
        'note = "from-a"\n'
        'includes = ["a/**"]\n'
        'excludes = ["a/skip/**"]\n'
        "[sample-rule.sub]\n"
        'host = "a.local"\n',
        encoding="utf-8",
    )
    (tmp_path / "b" / ".code-health.toml").write_text(
        "[sample-rule]\n"
        "threshold = 9\n"
        'targets = ["b.py"]\n'
        'note = "from-b"\n'
        'includes = ["b/**"]\n'
        'excludes = ["b/skip/**"]\n'
        "[sample-rule.sub]\n"
        'host = "b.local"\n',
        encoding="utf-8",
    )
    (tmp_path / "c" / ".code-health.toml").write_text(
        "[alpha-rule]\nlimit = 2\n", encoding="utf-8"
    )

    options = {"sample-rule": RequiredSettings, "alpha-rule": SimpleSettings}
    config = load_config(tmp_path, options)
    ctx = load_scan_context(tmp_path, config)

    for rel in ("root.py", "c/file.py"):
        disabled = ctx.section_for("sample-rule", rel)
        assert disabled.enabled is False
        assert disabled.note == "default"
        assert disabled.includes == []
        assert disabled.excludes == []

    sec_a = ctx.section_for("sample-rule", "a/file.py")
    assert sec_a.enabled is True
    assert sec_a.threshold == 7
    assert sec_a.targets == ["a.py"]
    assert sec_a.note == "from-a"
    assert sec_a.includes == ["a/**"]
    assert sec_a.excludes == ["a/skip/**"]
    assert sec_a.sub == RequiredSub(host="a.local", port=8080)

    sec_b = ctx.section_for("sample-rule", "b/file.py")
    assert sec_b.enabled is True
    assert sec_b.threshold == 9
    assert sec_b.targets == ["b.py"]
    assert sec_b.note == "from-b"
    assert sec_b.includes == ["b/**"]
    assert sec_b.excludes == ["b/skip/**"]
    assert sec_b.sub == RequiredSub(host="b.local", port=8080)


def test_missing_required_setting_raises_config_error_with_key_name(
    tmp_path: Path,
) -> None:
    options = {"sample-rule": RequiredSettings}
    with pytest.raises(ConfigError, match=r"config\.sample-rule\.threshold"):
        parse_config({"sample-rule": {}}, options)
    with pytest.raises(ConfigError, match=r"config\.sample-rule\.sub"):
        parse_config({"sample-rule": {"threshold": 7, "targets": ["x"]}}, options)
    with pytest.raises(ConfigError, match=r"config\.sample-rule\.sub\.host"):
        parse_config(
            {
                "sample-rule": {
                    "threshold": 7,
                    "targets": ["x"],
                    "sub": {"port": 9000},
                }
            },
            options,
        )

    # Declaring a rule without required fields must fail even if a sibling sets them.
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / ".code-health.toml").write_text(
        "[sample-rule]\n"
        "threshold = 7\n"
        'targets = ["x"]\n'
        "[sample-rule.sub]\n"
        'host = "ok.local"\n',
        encoding="utf-8",
    )
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / ".code-health.toml").write_text(
        "[sample-rule]\nenabled = false\n", encoding="utf-8"
    )
    with pytest.raises(ConfigError, match=r"config\.sample-rule\.threshold"):
        load_config(tmp_path, options)

    # Missing required nested dataclass key fails fast with dotted key path.
    (tmp_path / "sub" / ".code-health.toml").write_text(
        '[sample-rule]\nthreshold = 7\ntargets = ["x"]\n[sample-rule.sub]\nport = 80\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match=r"config\.sample-rule\.sub\.host"):
        load_config(tmp_path, options)

    # Child layer inheriting required fields from parent layer succeeds.
    (tmp_path / "other" / "child").mkdir()
    (tmp_path / "other" / "child" / ".code-health.toml").write_text(
        '[sample-rule]\nnote = "child"\n', encoding="utf-8"
    )
    (tmp_path / "sub" / ".code-health.toml").unlink()
    loaded = load_config(tmp_path, options)
    ctx = load_scan_context(tmp_path, loaded)
    assert ctx.section_for("sample-rule", "other/child/f.py").note == "child"
    assert ctx.section_for("sample-rule", "other/child/f.py").threshold == 7


def test_required_enabled_field_stays_false_on_disabled_placeholder(
    tmp_path: Path,
) -> None:
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / ".code-health.toml").write_text(
        "[sample-rule]\nenabled = true\nthreshold = 5\n", encoding="utf-8"
    )
    config = load_config(tmp_path, {"sample-rule": RequiredEnabledSettings})
    ctx = load_scan_context(tmp_path, config)
    assert ctx.section_for("sample-rule", "root.py").enabled is False
    assert ctx.section_for("sample-rule", "root.py").threshold == 5
    assert ctx.section_for("sample-rule", "sub/a.py").enabled is True
    assert ctx.section_for("sample-rule", "sub/a.py").threshold == 5
