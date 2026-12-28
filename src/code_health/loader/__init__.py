"""Manifest discovery and authorized loading for external rule packages."""

from code_health.loader.imports import discover, load_rules
from code_health.loader.manifest import API_VERSION, RULES_PACKAGE, Manifest

__all__ = ["API_VERSION", "RULES_PACKAGE", "Manifest", "discover", "load_rules"]
