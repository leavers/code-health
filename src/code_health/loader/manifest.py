"""Rule manifest discovery without executing external Python code."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from code_health.errors import ConfigError

RULES_PACKAGE = "code_health_rules"
DOT_CONFIG_DIR = ".code-health"
RULES_SUBDIR = "rules"
MANIFEST_FILENAME = "rule.toml"
API_VERSION = 1
RULE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
RESERVED_IDS = frozenset({"check", "list", "common"})
MANIFEST_FIELDS = frozenset({"id", "api-version", "description", "replaces"})


@dataclass(frozen=True, slots=True)
class Manifest:
    """Validated metadata read from a rule package's rule.toml file."""

    id: str
    module_name: str
    api_version: int
    description: str
    path: Path
    search_root: Path
    replaces: str | None = None

    @property
    def import_path(self) -> str:
        """Return the logical Python import path for this rule's module."""
        return f"{RULES_PACKAGE}.{self.module_name}.rule"


def missing_rule_label(name: str, manifests: dict[str, Manifest]) -> str:
    """Include a declared replacement in diagnostics for an absent rule."""
    for manifest in manifests.values():
        if manifest.replaces == name:
            return f"{name} (replaced by {manifest.id})"
    return name


def _logical_abs(path: Path) -> Path:
    """Return an absolute path without resolving symlinks."""
    return Path(os.path.abspath(path))


def _check_dir(path: Path, label: str) -> bool:
    """Validate an optional directory path without resolving symlinks."""
    if path.is_symlink() and not path.exists():
        raise ConfigError(f"broken {label} symlink: {path}")
    if not path.exists():
        return False
    if not path.is_dir():
        raise ConfigError(f"{label} path is not a directory: {path}")
    return True


def find_package_dir(repo: Path) -> tuple[Path, Path] | None:
    """Locate repo/.code-health/rules/code_health_rules without importing it.

    Returns logical (search_root, package_dir) paths without resolving symlinks.
    """
    repo_abs = _logical_abs(repo)
    dot_dir = repo_abs / DOT_CONFIG_DIR
    if not _check_dir(dot_dir, DOT_CONFIG_DIR):
        return None
    rules_root = dot_dir / RULES_SUBDIR
    if not _check_dir(rules_root, RULES_SUBDIR):
        return None
    package_dir = rules_root / RULES_PACKAGE
    if not _check_dir(package_dir, "rules package"):
        return None
    return rules_root, package_dir


def _read_manifest_toml(manifest_path: Path) -> dict[str, object]:
    """Read and parse one rule.toml file."""
    if not manifest_path.is_file():
        raise ConfigError(f"invalid rule manifest: {manifest_path}")
    try:
        raw = manifest_path.read_text(encoding="utf-8")
        data = tomllib.loads(raw)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ConfigError(f"invalid rule manifest {manifest_path}: {error}") from error
    return data


def _validate_manifest_fields(
    data: dict[str, object], entry: Path, manifest_path: Path
) -> tuple[str, int, str]:
    """Validate rule.toml keys, id, compatibility version, and description."""
    unknown = sorted(set(data) - MANIFEST_FIELDS)
    if unknown:
        joined = ", ".join(unknown)
        raise ConfigError(f"{manifest_path}: unknown manifest field(s): {joined}")

    rule_id = data.get("id")
    if not isinstance(rule_id, str) or not RULE_ID_RE.fullmatch(rule_id):
        raise ConfigError(f"{manifest_path}: invalid rule id {rule_id!r}")
    if rule_id in RESERVED_IDS:
        raise ConfigError(f"{manifest_path}: reserved rule id {rule_id!r}")
    expected_dir = rule_id.replace("-", "_")
    if entry.name != expected_dir:
        raise ConfigError(
            f"{manifest_path}: directory {entry.name!r} does not match "
            f"rule id {rule_id!r} (expected {expected_dir!r})"
        )

    api_version = data.get("api-version")
    if type(api_version) is not int:
        raise ConfigError(
            f"{manifest_path}: api-version must be an integer, got {api_version!r}"
        )
    if api_version != API_VERSION:
        raise ConfigError(
            f"{manifest_path}: incompatible api-version {api_version} "
            f"(expected {API_VERSION})"
        )

    description = data.get("description")
    if not isinstance(description, str) or not description.strip():
        raise ConfigError(f"{manifest_path}: description must be a non-empty string")
    return rule_id, api_version, description.strip()


def _parse_manifest(entry: Path, search_root: Path) -> Manifest | None:
    """Parse a rule directory manifest, or return None if no rule.toml exists."""
    if entry.name.startswith(("_", ".")):
        return None
    if entry.is_symlink() and not entry.exists():
        raise ConfigError(f"broken rule symlink: {entry}")
    if not entry.is_dir():
        return None
    manifest_path = entry / MANIFEST_FILENAME
    if manifest_path.is_symlink() and not manifest_path.exists():
        raise ConfigError(f"broken rule manifest symlink: {manifest_path}")
    if not manifest_path.exists():
        return None
    data = _read_manifest_toml(manifest_path)
    rule_id, api_version, description = _validate_manifest_fields(
        data, entry, manifest_path
    )
    replaces = data.get("replaces")
    if replaces is not None and (
        not isinstance(replaces, str)
        or not RULE_ID_RE.fullmatch(replaces)
        or replaces in RESERVED_IDS
        or replaces == rule_id
    ):
        raise ConfigError(f"{manifest_path}: invalid replaces {replaces!r}")
    return Manifest(
        id=rule_id,
        module_name=entry.name,
        api_version=api_version,
        description=description,
        path=entry,
        search_root=search_root,
        replaces=replaces,
    )


def discover_manifests(repo: Path) -> dict[str, Manifest]:
    """Discover and validate rule manifests for repo without importing rule code."""
    located = find_package_dir(repo)
    if located is None:
        return {}
    search_root, package_dir = located

    manifests: dict[str, Manifest] = {}
    try:
        entries = sorted(package_dir.iterdir(), key=lambda path: path.name)
    except OSError as error:
        raise ConfigError(
            f"cannot read rules directory {package_dir}: {error}"
        ) from error

    replacements: dict[str, str] = {}
    for entry in entries:
        manifest = _parse_manifest(entry, search_root)
        if manifest is None:
            continue
        if manifest.id in manifests:
            raise ConfigError(f"duplicate rule id {manifest.id!r}")
        if manifest.replaces is not None:
            previous = replacements.setdefault(manifest.replaces, manifest.id)
            if previous != manifest.id:
                raise ConfigError(
                    f"{previous} and {manifest.id} both replace {manifest.replaces}"
                )
        manifests[manifest.id] = manifest

    return dict(sorted(manifests.items()))
