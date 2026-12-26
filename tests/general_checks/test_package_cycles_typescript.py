"""Tests for TypeScript/JavaScript package cross-reference cycle detection."""

from __future__ import annotations

import json
from pathlib import Path

from code_health.checks.dependency_direction import invoke as dependency_direction
from code_health.checks.dependency_direction.typescript import find_package_cycles
from code_health.core.config import TypeScriptPackageCycleLimits, load_config
from code_health.core.context import load_scan_context


def _write(repo: Path, rel: str, content: str) -> None:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _run(repo: Path, ts_config: dict | None = None):
    section: dict = {"package-cycles": True}
    if ts_config:
        section.update(ts_config)
    config_lines = [
        "[dependency-direction.typescript]",
        f"package-cycles = {str(section['package-cycles']).lower()}",
    ]
    if "allow-cycles" in section:
        config_lines.append(f"allow-cycles = {json.dumps(section['allow-cycles'])}")
    if "ignore-cycles" in section:
        config_lines.append(f"ignore-cycles = {json.dumps(section['ignore-cycles'])}")
    if "tsconfig" in section:
        config_lines.append(f"tsconfig = {json.dumps(section['tsconfig'])}")
    _write(repo, ".code-health.toml", "\n".join(config_lines) + "\n")
    return dependency_direction(load_scan_context(repo, load_config(repo)))


def test_subpackage_cycle_without_file_cycle(tmp_path: Path) -> None:
    _write(tmp_path, "src/a/one.ts", 'import { x } from "../b/two";\nexport { x };\n')
    _write(tmp_path, "src/b/two.ts", "export const x = 1;\n")
    _write(
        tmp_path, "src/b/three.ts", 'import { y } from "../a/four";\nexport { y };\n'
    )
    _write(tmp_path, "src/a/four.ts", "export const y = 2;\n")

    result = _run(tmp_path)
    assert [b.rule for b in result.blockers] == ["typescript-package-cycle"]
    blocker = result.blockers[0]
    assert "src/a <-> src/b" in blocker.message
    assert "src/a/one.ts -> src/b/two.ts" in blocker.message
    assert "src/b/three.ts -> src/a/four.ts" in blocker.message


def test_side_effect_require_and_dynamic_import(tmp_path: Path) -> None:
    for index, statement in enumerate(
        (
            'import "../b/register";\n',
            'const mod = require("../b/register");\n',
            'export const load = () => import("../b/register");\n',
        )
    ):
        case_dir = tmp_path / f"case_{index}"
        _write(case_dir, "src/a/entry.ts", statement)
        _write(case_dir, "src/b/register.ts", "export const ready = true;\n")
        _write(
            case_dir,
            "src/b/back.ts",
            'import { v } from "../a/value";\nexport { v };\n',
        )
        _write(case_dir, "src/a/value.ts", "export const v = 1;\n")

        result = _run(case_dir)
        assert [b.rule for b in result.blockers] == ["typescript-package-cycle"]
        assert "src/a/entry.ts -> src/b/register.ts" in result.blockers[0].message


def test_mts_and_cts_extension_resolution(tmp_path: Path) -> None:
    _write(tmp_path, "src/a/one.ts", 'import { m } from "../b/mod";\nexport { m };\n')
    _write(tmp_path, "src/b/mod.mts", "export const m = 1;\n")
    _write(
        tmp_path, "src/b/back.ts", 'import { c } from "../a/helper";\nexport { c };\n'
    )
    _write(tmp_path, "src/a/helper.cts", "export const c = 2;\n")

    result = _run(tmp_path)
    assert [b.rule for b in result.blockers] == ["typescript-package-cycle"]
    message = result.blockers[0].message
    assert "src/a/one.ts -> src/b/mod.mts" in message
    assert "src/b/back.ts -> src/a/helper.cts" in message


def test_parent_child_directory_cycle(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "src/index.ts",
        'import { util } from "./lib/util";\nexport { util };\n',
    )
    _write(
        tmp_path,
        "src/lib/util.ts",
        'import { rootVal } from "../shared";\nexport const util = rootVal;\n',
    )
    _write(tmp_path, "src/shared.ts", "export const rootVal = 1;\n")

    result = _run(tmp_path)
    assert [b.rule for b in result.blockers] == ["typescript-package-cycle"]
    assert "src <-> src/lib" in result.blockers[0].message


def test_root_directory_package_cycle(tmp_path: Path) -> None:
    _write(tmp_path, "index.ts", 'import { b } from "./sub/b";\nexport { b };\n')
    _write(tmp_path, "sub/b.ts", 'import { v } from "../val";\nexport const b = v;\n')
    _write(tmp_path, "val.ts", "export const v = 1;\n")

    result = _run(tmp_path)
    assert [b.rule for b in result.blockers] == ["typescript-package-cycle"]
    assert ". <-> sub" in result.blockers[0].message


def test_tsconfig_paths_alias_and_comments(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "tsconfig.json",
        """{
  // Line comment allowed in JSONC
  "compilerOptions": {
    /* Block comment */
    "baseUrl": ".",
    "paths": {
      "@/*": ["src/*"],
      "@site": ["https://example.com/ignored"]
    }
  }
}
""",
    )
    _write(
        tmp_path, "src/a/index.ts", 'import { b } from "@/b/service";\nexport { b };\n'
    )
    _write(tmp_path, "src/b/service.ts", "export const b = 1;\n")
    _write(
        tmp_path, "src/b/other.ts", 'import { b } from "../a/index";\nexport { b };\n'
    )

    result = _run(tmp_path)
    assert [b.rule for b in result.blockers] == ["typescript-package-cycle"]
    assert "src/b/service.ts" in result.blockers[0].message


def test_custom_tsconfig_location_and_exact_alias(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "config/tsconfig.json",
        json.dumps(
            {
                "compilerOptions": {
                    "baseUrl": "../src",
                    "paths": {
                        "@pkg/*": ["*"],
                        "@exact": ["a/exact"],
                    },
                }
            }
        ),
    )
    _write(
        tmp_path, "src/a/entry.ts", 'import { x } from "@pkg/b/item";\nexport { x };\n'
    )
    _write(tmp_path, "src/b/item.ts", "export const x = 1;\n")
    _write(tmp_path, "src/b/other.ts", 'import { e } from "@exact";\nexport { e };\n')
    _write(tmp_path, "src/a/exact.ts", "export const e = 2;\n")

    result = _run(tmp_path, {"tsconfig": "config/tsconfig.json"})
    assert [b.rule for b in result.blockers] == ["typescript-package-cycle"]
    message = result.blockers[0].message
    assert "src/a/entry.ts -> src/b/item.ts" in message
    assert "src/b/other.ts -> src/a/exact.ts" in message


def test_tsconfig_paths_without_base_url_resolves_relative_to_tsconfig(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        "app/tsconfig.json",
        json.dumps({"compilerOptions": {"paths": {"~/*": ["src/*"]}}}),
    )
    _write(
        tmp_path, "app/src/a/index.ts", 'import { x } from "~/b/mod";\nexport { x };\n'
    )
    _write(
        tmp_path,
        "app/src/b/mod.ts",
        'import { y } from "../a/y";\nexport const x = y;\n',
    )
    _write(tmp_path, "app/src/a/y.ts", "export const y = 1;\n")

    result = _run(tmp_path, {"tsconfig": "app/tsconfig.json"})
    assert [b.rule for b in result.blockers] == ["typescript-package-cycle"]
    assert "app/src/a/index.ts -> app/src/b/mod.ts" in result.blockers[0].message


def test_missing_or_invalid_tsconfig_is_ignored(tmp_path: Path) -> None:
    _write(tmp_path, "tsconfig.json", "{ invalid json")
    _write(
        tmp_path, "src/a/index.ts", 'import { b } from "@/b/service";\nexport { b };\n'
    )
    _write(tmp_path, "src/b/service.ts", "export const b = 1;\n")
    _write(
        tmp_path, "src/b/other.ts", 'import { b } from "../a/index";\nexport { b };\n'
    )

    assert _run(tmp_path).blockers == []


def test_allow_cycles_set_semantics_and_ignore_cycles(tmp_path: Path) -> None:
    _write(
        tmp_path, "src/a/index.ts", 'import { b } from "../b/index";\nexport { b };\n'
    )
    _write(
        tmp_path,
        "src/b/index.ts",
        'import { a } from "../a/index";\n'
        'import { c } from "../c/index";\n'
        "export { a, c };\n",
    )
    _write(
        tmp_path, "src/c/index.ts", 'import { b } from "../b/index";\nexport { b };\n'
    )
    # Add a -> c -> b -> a direction via another edge so {a, b, c} is also a cycle.
    _write(
        tmp_path, "src/c/extra.ts", 'import { a } from "../a/index";\nexport { a };\n'
    )

    # Only allow the 3-node cycle; the 2-node sub-cycles must still be reported.
    partial = _run(
        tmp_path,
        {"allow-cycles": [["src/a", "src/b", "src/c"]]},
    )
    pkg_blockers = [b for b in partial.blockers if b.rule == "typescript-package-cycle"]
    assert len(pkg_blockers) == 2
    messages = "\n".join(b.message for b in pkg_blockers)
    assert "src/a <-> src/b" in messages
    assert "src/b <-> src/c" in messages

    # Exact 2-node allow-cycle in reverse order exempts {src/a, src/b}.
    exempt_ab = _run(
        tmp_path,
        {
            "allow-cycles": [
                ["src/a", "src/b", "src/c"],
                ["src/b", "src/a"],
            ]
        },
    )
    pkg_blockers = [
        b for b in exempt_ab.blockers if b.rule == "typescript-package-cycle"
    ]
    assert len(pkg_blockers) == 1
    assert "src/b <-> src/c" in pkg_blockers[0].message

    # ignore-cycles filters matching witness message substring.
    ignored = _run(
        tmp_path,
        {
            "allow-cycles": [
                ["src/a", "src/b", "src/c"],
                ["src/b", "src/a"],
            ],
            "ignore-cycles": ["src/b <-> src/c"],
        },
    )
    assert [b for b in ignored.blockers if b.rule == "typescript-package-cycle"] == []


def test_direct_find_package_cycles_signature_and_index_resolution(
    tmp_path: Path,
) -> None:
    files = {
        "src/a/one.ts": 'import { b } from "../b";\nexport { b };\n',
        "src/b/index.ts": 'import { a } from "../a/two";\nexport { a };\n',
        "src/a/two.ts": "export const a = 1;\n",
    }
    blockers = find_package_cycles(
        list(files),
        files.__getitem__,
        tmp_path,
        TypeScriptPackageCycleLimits(package_cycles=True),
    )
    assert len(blockers) == 1
    assert blockers[0].rule == "typescript-package-cycle"
    assert "src/a/one.ts -> src/b/index.ts" in blockers[0].message
