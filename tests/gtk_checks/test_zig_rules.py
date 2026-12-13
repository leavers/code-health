from __future__ import annotations

from code_health.checks.gtk_rules.zig.zig_ast import analyze_zig


def test_analyze_zig_detects_class_shape_and_window_pointer_rules() -> None:
    source = (
        "pub const Selector = struct {\n"
        "    pub const Parent = gtk.Box;\n"
        "    const Private = struct {\n"
        "        window: ?*Window = null,\n"
        "        pub var offset: c_int = 0;\n"
        "    };\n"
        "    const C = template.Common(Self, Private);\n"
        '    pub const getGObjectType = C.defineClass("DshSel", &init, &.{});\n'
        "};\n"
    )
    info = analyze_zig("src/bad.zig", source)
    rules = {finding.rule_id for finding in info.findings}
    assert {
        "class-not-extern",
        "missing-parent-instance",
        "missing-dispose",
        "non-protocol-window-ref",
    } <= rules


def test_analyze_zig_detects_lookup_children_and_init_only_fields() -> None:
    source = (
        "pub const View = extern struct {\n"
        "    parent_instance: Parent,\n"
        "    pub const Parent = adw.Bin;\n"
        "    const Private = struct {\n"
        "        header: ?*gtk.Label = null,\n"
        "        status: ?*gtk.Label = null,\n"
        "        pub var offset: c_int = 0;\n"
        "    };\n"
        "    const C = template.Common(Self, Private);\n"
        '    pub const getGObjectType = C.defineClass("DshView", &init, &.{});\n'
        "    fn classInit(c: *Class) void {\n"
        "        gobject.Object.virtual_methods.dispose.implement(c, &dispose);\n"
        '        c.bindTemplateChildPrivate("header", .{});\n'
        '        c.bindTemplateChild("status");\n'
        "    }\n"
        "    fn init(self: *Self) void {\n"
        '        C.private(self).header.?.setText("hi");\n'
        "    }\n"
        "};\n"
    )
    info = analyze_zig("src/view.zig", source)
    assert [name for name, _ in info.classes[0].template_children] == ["header"]
    assert [name for name, _ in info.classes[0].lookup_children] == ["status"]
    rules = {(f.rule_id, f.name) for f in info.findings}
    assert ("init-only-template-child", "View.Private.header") in rules


def test_analyze_zig_detects_lifecycle_findings() -> None:
    source = (
        "fn onToggle(w: *gtk.Widget) void {\n"
        '    const val = glib.Variant.newString("dark");\n'
        '    _ = gtk.Widget.activateActionVariant(w, "app.scheme", val);\n'
        "    val.unref();\n"
        "}\n"
        "fn init(self: *Self) void {\n"
        "    const sm = adw.StyleManager.getDefault();\n"
        "    _ = gobject.signalConnectData(\n"
        '        sm, "notify::color-scheme", cb, self, null, .{}\n'
        "    );\n"
        "}\n"
        "fn startup(self: *Self) void {\n"
        "    gio.Application.virtual_methods.startup.call(Class.parent, self);\n"
        "    _ = self.prepareResources();\n"
        "}\n"
    )
    info = analyze_zig("src/life.zig", source)
    rules = {finding.rule_id for finding in info.findings}
    assert {
        "consumed-variant-unref",
        "singleton-signal-leak",
        "startup-resource-order",
    } <= rules
