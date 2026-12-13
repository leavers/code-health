"""Accessibility naming and Blueprint compilation findings."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from code_health.checks.gtk_rules.blueprint.blp import _run_lint, analyze_blueprints

pytestmark = pytest.mark.skipif(
    shutil.which("blueprint-compiler") is None,
    reason="blueprint-compiler required for Blueprint a11y tests",
)

# The `child:` line of every generated template is its fourth line.
_DECLARATION_LINE = 4


def _a11y_findings(body: str, lint_rules: list[str] | None = None):
    """Compile one Blueprint template and return a11y/lint findings."""
    source = f"using Gtk 4.0;\nusing Adw 1;\ntemplate $DshPanel: Adw.Bin {{\n{body}}}\n"
    templates, findings, errors = analyze_blueprints(
        {"src/ui/panel.blp": source}, lint_rules or []
    )
    return templates, findings, errors


def test_tooltip_names_a_menu_button() -> None:
    _, findings, errors = _a11y_findings(
        "  child: MenuButton {\n"
        '    icon-name: "open-menu-symbolic";\n'
        '    tooltip-text: _("Main Menu");\n'
        "  };\n"
    )
    assert errors == []
    assert [f for f in findings if f.rule_id == "blp-a11y-name"] == []


def test_label_inside_the_control_names_it() -> None:
    _, findings, _ = _a11y_findings(
        "  child: MenuButton {\n"
        "    child: Adw.ButtonContent {\n"
        '      icon-name: "emblem-ok-symbolic";\n'
        '      label: _("Done");\n'
        "    };\n"
        "  };\n"
    )
    assert [f for f in findings if f.rule_id == "blp-a11y-name"] == []


def test_row_title_names_the_controls_inside() -> None:
    _, findings, _ = _a11y_findings(
        "  child: Adw.ActionRow {\n"
        '    title: _("Hide the Header Bar");\n'
        "    [suffix]\n"
        "    Switch {\n"
        '      valign: "center";\n'
        "    };\n"
        "  };\n"
    )
    assert [f for f in findings if f.rule_id == "blp-a11y-name"] == []


def test_unnamed_menu_button_is_reported() -> None:
    _, findings, _ = _a11y_findings(
        "  child: MenuButton menu_button {\n"
        '    icon-name: "open-menu-symbolic";\n'
        "  };\n"
    )
    a11y = [f for f in findings if f.rule_id == "blp-a11y-name"]
    assert len(a11y) == 1
    assert a11y[0].line == _DECLARATION_LINE
    assert "GtkMenuButton menu_button reaches a screen reader without a name" in (
        a11y[0].canonical or ""
    )


def test_menu_model_popover_is_skipped() -> None:
    _, findings, _ = _a11y_findings(
        "  child: MenuButton menu_button {\n"
        '    tooltip-text: _("Main Menu");\n'
        "    popover: PopoverMenu {\n"
        "      menu-model: panel_menu {\n"
        "        section {\n"
        "          item {\n"
        '            label: _("Preferences");\n'
        '            action: "win.preferences";\n'
        "          }\n"
        "        }\n"
        "      };\n"
        "    };\n"
        "  };\n"
    )
    assert [f for f in findings if f.rule_id == "blp-a11y-name"] == []


def test_explicit_role_and_hidden_controls_are_skipped() -> None:
    _, findings, _ = _a11y_findings(
        "  child: Adw.Bin {\n"
        "    child: Button {\n"
        '      icon-name: "list-add-symbolic";\n'
        "      accessible-role: checkbox;\n"
        "    };\n"
        "    [suffix]\n"
        "    Button submit_button {\n"
        '      icon-name: "go-next-symbolic";\n'
        "      visible: false;\n"
        "    };\n"
        "  };\n"
    )
    assert [f for f in findings if f.rule_id == "blp-a11y-name"] == []


def test_accessibility_block_names_the_control() -> None:
    _, findings, _ = _a11y_findings(
        "  child: Button copy_button {\n"
        '    icon-name: "edit-copy-symbolic";\n'
        "    accessibility {\n"
        '      label: _("Copy Link");\n'
        "    }\n"
        "  };\n"
    )
    assert [f for f in findings if f.rule_id == "blp-a11y-name"] == []


def test_closure_signal_handler_and_missing_descriptive_text_lint() -> None:
    templates, findings, _ = _a11y_findings(
        "  child: Button icon_btn {\n"
        '    icon-name: "document-open-symbolic";\n'
        "    clicked => $on_open() not-swapped;\n"
        "    sensitive: bind $can_open(template.visible) as <bool>;\n"
        "  };\n",
        lint_rules=["missing_descriptive_text"],
    )
    assert len(templates) == 1
    assert "can_open" in templates[0].signal_handlers
    assert "on_open" in templates[0].signal_handlers
    assert any(f.rule_id == "blp-lint" for f in findings)


def test_missing_lint_command_reports_error(tmp_path: Path) -> None:
    compiler = tmp_path / "blueprint-compiler"
    compiler.write_text("#!/bin/sh\nexit 2\n", encoding="utf-8")
    compiler.chmod(0o755)
    (tmp_path / "in").mkdir()
    (tmp_path / "in" / "panel.blp").write_text("", encoding="utf-8")

    findings, err = _run_lint(str(compiler), tmp_path / "in", ["any_rule"])

    assert findings == []
    assert err is not None
    assert "upgrade blueprint-compiler to 0.20 or later" in err
