"""End-to-end GTK/GObject rules, Blueprint layouts, and three-state preflight."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from code_health.checks.gtk_rules import invoke
from code_health.cli import main
from code_health.core.config import Config, parse_config
from code_health.core.context import load_scan_context
from code_health.core.errors import ConfigError
from code_health.core.report import build_report, exit_code

from ..support import gtk


def _config(**overrides: object) -> Config:
    return parse_config({"gtk-rules": gtk(**overrides)})


def _scan(repo: Path, config: Config):
    return invoke(load_scan_context(repo, config))


def test_forbid_and_excludes_six_tier_filtering(tmp_path: Path) -> None:
    (tmp_path / "src" / "skip").mkdir(parents=True)
    (tmp_path / "src" / "a.zig").write_text(
        "pub fn build() void {\n    _ = gtk.Button.new();\n}\n", encoding="utf-8"
    )
    (tmp_path / "src" / "skip" / "b.zig").write_text(
        "pub fn build() void {\n    _ = gtk.Button.new();\n}\n", encoding="utf-8"
    )

    result = _scan(tmp_path, _config(excludes=["src/skip/"]))
    assert len(result.blockers) == 1
    assert result.blockers[0].rule == "forbid-call"
    assert result.blockers[0].path == "src/a.zig"
    assert result.blockers[0].unit == "build"

    with pytest.raises(ConfigError):
        parse_config({"gtk-rules": gtk(exclude=["src/skip/"])})


def test_component_architecture_and_mirror_rules(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "child.zig").write_text(
        "pub const Child = extern struct {\n"
        "    parent_instance: Parent,\n"
        "    pub const Parent = adw.Bin;\n"
        "    const Private = struct { pub var offset: c_int = 0; };\n"
        "    const C = template.Common(Self, Private);\n"
        '    pub const getGObjectType = C.defineClass("DshChild", &init, &.{});\n'
        "    fn classInit(c: *Class) void {\n"
        "        gobject.Object.virtual_methods.dispose.implement(c, &dispose);\n"
        "    }\n"
        "    pub fn widget(self: *Self) *gtk.Widget { return C.widget(self); }\n"
        "    pub fn refresh(_: *Self) void {}\n"
        "};\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "host.zig").write_text(
        'const Child = @import("child.zig").Child;\n'
        "pub const Host = extern struct {\n"
        "    parent_instance: Parent,\n"
        "    pub const Parent = adw.ApplicationWindow;\n"
        "    const Private = struct {\n"
        "        action_child: ?*Child = null,\n"
        "        title: ?*gtk.Label = null,\n"
        "        pub var offset: c_int = 0;\n"
        "    };\n"
        "    const C = template.Common(Self, Private);\n"
        '    pub const getGObjectType = C.defineClass("DshHost", &init, &.{});\n'
        '    const template_children = [_][:0]const u8{ "title" };\n'
        "    fn classInit(c: *Class) void {\n"
        "        gobject.Object.virtual_methods.dispose.implement(c, &dispose);\n"
        "    }\n"
        "    pub fn new(bad: *Child) *Self { _ = bad; return C.newInstance(); }\n"
        "    fn run(self: *Self) void {\n"
        "        const view = C.private(self).action_child orelse return;\n"
        "        view.refresh();\n"
        '        _ = gtk.Widget.activateAction(view.widget(), "win.missing", null);\n'
        "        const label = C.private(self).title orelse return;\n"
        '        gtk.Label.setText(label, "hi");\n'
        "    }\n"
        "};\n",
        encoding="utf-8",
    )

    result = _scan(tmp_path, _config())
    rules = {b.rule for b in result.blockers}
    assert {
        "non-protocol-pub-fn",
        "cross-widget-call",
        "widget-handle-escape",
        "mirrored-child-field",
        "unregistered-action",
    } <= rules


@pytest.mark.skipif(
    shutil.which("blueprint-compiler") is None,
    reason="blueprint-compiler required for Blueprint layout tests",
)
@pytest.mark.parametrize(
    ("blp_rel", "include_glob"),
    [
        ("src/ui/bar.blp", "src/ui/*.blp"),
        ("src/platform/linux/ui/nested/bar.blp", "src/platform/linux/ui/**/*.blp"),
    ],
)
def test_dsh_and_pageisle_layouts_check_missing_descriptive_text_and_sync(
    tmp_path: Path, blp_rel: str, include_glob: str
) -> None:
    blp_file = tmp_path / blp_rel
    blp_file.parent.mkdir(parents=True)
    blp_file.write_text(
        "using Gtk 4.0;\n"
        "template $DshBar: Gtk.Box {\n"
        "  Button icon_only {\n"
        '    icon-name: "document-open-symbolic";\n'
        "    visible: bind $show_btn(template.visible) as <bool>;\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "src").mkdir(exist_ok=True)
    (tmp_path / "src" / "bar.zig").write_text(
        "pub const Bar = extern struct {\n"
        "    parent_instance: Parent,\n"
        "    pub const Parent = gtk.Box;\n"
        "    const Private = struct { pub var offset: c_int = 0; };\n"
        "    const C = template.Common(Self, Private);\n"
        '    pub const getGObjectType = C.defineClass("DshBar", &init, &.{});\n'
        "    fn classInit(c: *Class) void {\n"
        '        c.setTemplate("/ui/bar.ui");\n'
        '        c.bindTemplateChild("icon_only");\n'
        '        c.bindTemplateCallback("show_btn", &showBtn);\n'
        "        gobject.Object.virtual_methods.dispose.implement(c, &dispose);\n"
        "    }\n"
        "};\n",
        encoding="utf-8",
    )

    cfg = _config(
        includes=["src/**/*.zig", include_glob],
        **{"lint-rules": ["missing_descriptive_text"]},
    )
    result = _scan(tmp_path, cfg)
    rules = {b.rule for b in result.blockers}
    assert "blp-lint" in rules
    assert "unused-template-callback" not in rules


def test_gtk_rules_three_state_and_runtime_failure_exit_codes(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "ok2.py").write_text("x = 2\n", encoding="utf-8")
    (tmp_path / "src" / "ok.py").write_text(
        '"""Doc."""\n\n\ndef ok() -> int:\n    """Return one."""\n    return 1\n',
        encoding="utf-8",
    )

    # 1. Unconfigured [gtk-rules] skips tool preflight and exits 0.
    monkeypatch.setattr("code_health.preflight.shutil.which", lambda _name: None)
    assert main(["check", str(tmp_path), "--no-gitignore"]) == 0

    # 2. Explicitly disabled [gtk-rules] skips tool preflight even when selected.
    (tmp_path / ".code-health.toml").write_text(
        '[gtk-rules]\nenabled = false\nincludes = ["src/**/*.zig"]\n',
        encoding="utf-8",
    )
    assert main(["check", "gtk-rules", str(tmp_path), "--no-gitignore"]) == 0

    # 3. Enabled [gtk-rules] with missing tools exits 2.
    (tmp_path / ".code-health.toml").write_text(
        '[gtk-rules]\nincludes = ["src/**/*.zig"]\n', encoding="utf-8"
    )
    assert main(["check", "gtk-rules", str(tmp_path), "--no-gitignore"]) == 2

    # 4. Unparsable Zig file marks coverage.missing -> exit 4.
    monkeypatch.undo()
    (tmp_path / "src" / "broken.zig").write_text("pub fn broken(\n", encoding="utf-8")
    result = _scan(tmp_path, _config())
    assert result.coverage is not None
    assert result.coverage.missing == ["src/broken.zig"]
    report = build_report("check", tmp_path, {"gtk-rules": result})
    assert exit_code(report) == 4
