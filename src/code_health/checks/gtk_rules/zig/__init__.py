"""Zig AST helpers and rules for GTK checks."""

from .init_only import init_only_findings
from .zig_ast import analyze_zig

__all__ = ["analyze_zig", "init_only_findings"]
