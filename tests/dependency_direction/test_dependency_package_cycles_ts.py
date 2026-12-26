from __future__ import annotations

import json
from pathlib import Path

from code_health.checks.dependency_direction import invoke as dependency_direction
from code_health.checks.dependency_direction.cycles import PackageCycleQuery
from code_health.checks.dependency_direction.typescript import (
    find_package_cycles as _ts_find_cycles,
)
from code_health.core.config import TypeScriptPackageCycleLimits, load_config
from code_health.core.context import load_scan_context


def find_ts_package_cycles(
    files: list[str], read_text, root: Path, limits: TypeScriptPackageCycleLimits
) -> list:
    return _ts_find_cycles(
        PackageCycleQuery(files=files, read_text=read_text, root=root, limits=limits)
    )


def _write_ts(repo: Path, rel: str, content: str) -> None:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _run_ts(repo: Path, ts_config: dict | None = None):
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
    _write_ts(repo, ".code-health.toml", "\n".join(config_lines) + "\n")
    return dependency_direction(load_scan_context(repo, load_config(repo)))


def test_ts_subpackage_cycle_without_file_cycle(tmp_path: Path) -> None:
    _write_ts(
        tmp_path, "src/a/one.ts", 'import { x } from "../b/two";\nexport { x };\n'
    )
    _write_ts(tmp_path, "src/b/two.ts", "export const x = 1;\n")
    _write_ts(
        tmp_path, "src/b/three.ts", 'import { y } from "../a/four";\nexport { y };\n'
    )
    _write_ts(tmp_path, "src/a/four.ts", "export const y = 2;\n")

    result = _run_ts(tmp_path)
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
        _write_ts(case_dir, "src/a/entry.ts", statement)
        _write_ts(case_dir, "src/b/register.ts", "export const ready = true;\n")
        _write_ts(
            case_dir,
            "src/b/back.ts",
            'import { v } from "../a/value";\nexport { v };\n',
        )
        _write_ts(case_dir, "src/a/value.ts", "export const v = 1;\n")

        result = _run_ts(case_dir)
        assert [b.rule for b in result.blockers] == ["typescript-package-cycle"]
        assert "src/a/entry.ts -> src/b/register.ts" in result.blockers[0].message


def test_mts_and_cts_extension_resolution(tmp_path: Path) -> None:
    _write_ts(
        tmp_path, "src/a/one.ts", 'import { m } from "../b/mod";\nexport { m };\n'
    )
    _write_ts(tmp_path, "src/b/mod.mts", "export const m = 1;\n")
    _write_ts(
        tmp_path, "src/b/back.ts", 'import { c } from "../a/helper";\nexport { c };\n'
    )
    _write_ts(tmp_path, "src/a/helper.cts", "export const c = 2;\n")

    result = _run_ts(tmp_path)
    assert [b.rule for b in result.blockers] == ["typescript-package-cycle"]
    message = result.blockers[0].message
    assert "src/a/one.ts -> src/b/mod.mts" in message
    assert "src/b/back.ts -> src/a/helper.cts" in message


def test_parent_child_directory_cycle(tmp_path: Path) -> None:
    _write_ts(
        tmp_path,
        "src/index.ts",
        'import { util } from "./lib/util";\nexport { util };\n',
    )
    _write_ts(
        tmp_path,
        "src/lib/util.ts",
        'import { rootVal } from "../shared";\nexport const util = rootVal;\n',
    )
    _write_ts(tmp_path, "src/shared.ts", "export const rootVal = 1;\n")

    result = _run_ts(tmp_path)
    assert [b.rule for b in result.blockers] == ["typescript-package-cycle"]
    assert "src <-> src/lib" in result.blockers[0].message


def test_root_directory_package_cycle(tmp_path: Path) -> None:
    _write_ts(tmp_path, "index.ts", 'import { b } from "./sub/b";\nexport { b };\n')
    _write_ts(
        tmp_path, "sub/b.ts", 'import { v } from "../val";\nexport const b = v;\n'
    )
    _write_ts(tmp_path, "val.ts", "export const v = 1;\n")

    result = _run_ts(tmp_path)
    assert [b.rule for b in result.blockers] == ["typescript-package-cycle"]
    assert ". <-> sub" in result.blockers[0].message


def test_tsconfig_paths_alias_comments_and_trailing_commas(tmp_path: Path) -> None:
    _write_ts(
        tmp_path,
        "tsconfig.json",
        """{
  // Line comment allowed in JSONC
  "compilerOptions": {
    /* Block comment */
    "baseUrl": ".",
    "paths": {
      "@/*": ["src/*",],
      "@site": ["https://example.com/ignored",],
      "@note": "keep, }",
    },
  },
}
""",
    )
    _write_ts(
        tmp_path, "src/a/index.ts", 'import { b } from "@/b/service";\nexport { b };\n'
    )
    _write_ts(tmp_path, "src/b/service.ts", "export const b = 1;\n")
    _write_ts(
        tmp_path, "src/b/other.ts", 'import { b } from "../a/index";\nexport { b };\n'
    )

    result = _run_ts(tmp_path)
    assert [b.rule for b in result.blockers] == ["typescript-package-cycle"]
    assert "src/b/service.ts" in result.blockers[0].message


def test_tsconfig_symlink_outside_repo_ignored(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    repo = tmp_path / "repo"
    _write_ts(
        outside,
        "tsconfig.json",
        json.dumps({"compilerOptions": {"baseUrl": ".", "paths": {"@/*": ["src/*"]}}}),
    )
    repo.mkdir()
    (repo / "tsconfig.json").symlink_to(outside / "tsconfig.json")
    _write_ts(
        repo, "src/a/index.ts", 'import { b } from "@/b/service";\nexport { b };\n'
    )
    _write_ts(repo, "src/b/service.ts", "export const b = 1;\n")
    _write_ts(
        repo, "src/b/other.ts", 'import { b } from "../a/index";\nexport { b };\n'
    )

    assert _run_ts(repo).blockers == []


def test_custom_tsconfig_location_and_exact_alias(tmp_path: Path) -> None:
    _write_ts(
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
    _write_ts(
        tmp_path, "src/a/entry.ts", 'import { x } from "@pkg/b/item";\nexport { x };\n'
    )
    _write_ts(tmp_path, "src/b/item.ts", "export const x = 1;\n")
    _write_ts(
        tmp_path, "src/b/other.ts", 'import { e } from "@exact";\nexport { e };\n'
    )
    _write_ts(tmp_path, "src/a/exact.ts", "export const e = 2;\n")

    result = _run_ts(tmp_path, {"tsconfig": "config/tsconfig.json"})
    assert [b.rule for b in result.blockers] == ["typescript-package-cycle"]
    message = result.blockers[0].message
    assert "src/a/entry.ts -> src/b/item.ts" in message
    assert "src/b/other.ts -> src/a/exact.ts" in message


def test_tsconfig_paths_without_base_url_resolves_relative_to_tsconfig(
    tmp_path: Path,
) -> None:
    _write_ts(
        tmp_path,
        "app/tsconfig.json",
        json.dumps({"compilerOptions": {"paths": {"~/*": ["src/*"]}}}),
    )
    _write_ts(
        tmp_path, "app/src/a/index.ts", 'import { x } from "~/b/mod";\nexport { x };\n'
    )
    _write_ts(
        tmp_path,
        "app/src/b/mod.ts",
        'import { y } from "../a/y";\nexport const x = y;\n',
    )
    _write_ts(tmp_path, "app/src/a/y.ts", "export const y = 1;\n")

    result = _run_ts(tmp_path, {"tsconfig": "app/tsconfig.json"})
    assert [b.rule for b in result.blockers] == ["typescript-package-cycle"]
    assert "app/src/a/index.ts -> app/src/b/mod.ts" in result.blockers[0].message


def test_missing_or_invalid_tsconfig_is_ignored(tmp_path: Path) -> None:
    _write_ts(tmp_path, "tsconfig.json", "{ invalid json")
    _write_ts(
        tmp_path, "src/a/index.ts", 'import { b } from "@/b/service";\nexport { b };\n'
    )
    _write_ts(tmp_path, "src/b/service.ts", "export const b = 1;\n")
    _write_ts(
        tmp_path, "src/b/other.ts", 'import { b } from "../a/index";\nexport { b };\n'
    )

    assert _run_ts(tmp_path).blockers == []


def test_allow_cycles_set_semantics_and_ignore_cycles(tmp_path: Path) -> None:
    _write_ts(
        tmp_path, "src/a/index.ts", 'import { b } from "../b/index";\nexport { b };\n'
    )
    _write_ts(
        tmp_path,
        "src/b/index.ts",
        'import { a } from "../a/index";\n'
        'import { c } from "../c/index";\n'
        "export { a, c };\n",
    )
    _write_ts(
        tmp_path, "src/c/index.ts", 'import { b } from "../b/index";\nexport { b };\n'
    )
    # Add a -> c -> b -> a direction via another edge so {a, b, c} is also a cycle.
    _write_ts(
        tmp_path, "src/c/extra.ts", 'import { a } from "../a/index";\nexport { a };\n'
    )

    # Only allow the 3-node cycle; the 2-node sub-cycles must still be reported.
    partial = _run_ts(
        tmp_path,
        {"allow-cycles": [["src/a", "src/b", "src/c"]]},
    )
    pkg_blockers = [b for b in partial.blockers if b.rule == "typescript-package-cycle"]
    assert len(pkg_blockers) == 2
    messages = "\n".join(b.message for b in pkg_blockers)
    assert "src/a <-> src/b" in messages
    assert "src/b <-> src/c" in messages

    # Exact 2-node allow-cycle in reverse order exempts {src/a, src/b}.
    exempt_ab = _run_ts(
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
    ignored = _run_ts(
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
    blockers = find_ts_package_cycles(
        list(files),
        files.__getitem__,
        tmp_path,
        TypeScriptPackageCycleLimits(package_cycles=True),
    )
    assert len(blockers) == 1
    assert blockers[0].rule == "typescript-package-cycle"
    assert "src/a/one.ts -> src/b/index.ts" in blockers[0].message


def _ts_ast_case(
    tmp_path: Path, code: str, target: str = "x", ext: str = "ts"
) -> list[object]:
    files = {
        f"src/a/entry.{ext}": code,
        f"src/b/{target}.ts": 'import { v } from "../a/val";\nexport const x = v;\n',
        "src/a/val.ts": "export const v = 1;\n",
    }
    return find_ts_package_cycles(
        list(files),
        files.__getitem__,
        tmp_path,
        TypeScriptPackageCycleLimits(package_cycles=True),
    )


def test_ts_ast_regex_and_template_edge_cases(tmp_path: Path) -> None:
    assert (
        len(_ts_ast_case(tmp_path, 'const re = /\\/*/;\nimport { x } from "../b/x";\n'))
        == 1
    )
    same = _ts_ast_case(
        tmp_path, 'const ok = /^https?:\\/\\//.test(u); import { x } from "../b/x";\n'
    )
    assert len(same) == 1 and "src/a/entry.ts -> src/b/x.ts" in same[0].message
    assert _ts_ast_case(tmp_path, 'const re = /from "..\\/b\\/x"/;\n') == []
    assert (
        _ts_ast_case(
            tmp_path, 'const s = `${\n  // import "../b/fake";\n  x\n}`;\n', "fake"
        )
        == []
    )
    tpl = _ts_ast_case(tmp_path, 'const s = `${import("../b/real")}`;\n', "real")
    assert len(tpl) == 1 and "src/a/entry.ts -> src/b/real.ts" in tpl[0].message


def test_ts_ast_require_dynamic_import_and_reexport(tmp_path: Path) -> None:
    fake_req = 'obj.require("../b/fake");\nconst require = myFn;\n'
    assert _ts_ast_case(tmp_path, fake_req, "fake") == []
    assert _ts_ast_case(tmp_path, 'export default "../b/fake";\n', "fake") == []
    assert _ts_ast_case(tmp_path, 'export = "../b/fake";\n', "fake") == []
    assert (
        _ts_ast_case(
            tmp_path, '// import "../b/fake";\n/* require("../b/fake"); */\n', "fake"
        )
        == []
    )
    for code, target in (
        ('require("../b/real");\n', "real"),
        ('import("../b/real2");\n', "real2"),
        ('export { x } from "../b/reexp";\n', "reexp"),
        ('import x = require("../b/eq");\n', "eq"),
    ):
        hits = _ts_ast_case(tmp_path, code, target)
        assert len(hits) == 1
        assert f"src/a/entry.ts -> src/b/{target}.ts" in hits[0].message
    tsx = _ts_ast_case(
        tmp_path, 'const el = <div>{import("../b/ui")}</div>;\n', "ui", "tsx"
    )
    assert len(tsx) == 1 and "src/a/entry.tsx -> src/b/ui.ts" in tsx[0].message


def test_tsconfig_paths_longest_prefix_and_exact_win(tmp_path: Path) -> None:
    _write_ts(
        tmp_path,
        "tsconfig.json",
        json.dumps(
            {
                "compilerOptions": {
                    "baseUrl": ".",
                    "paths": {
                        "@/*": ["src/*"],
                        "@/shared/*": ["lib/*"],
                        "@shared/exact": ["exact_src/exact.ts"],
                    },
                }
            }
        ),
    )
    _write_ts(tmp_path, "src/shared/util.ts", "export const v = 1;\n")
    _write_ts(tmp_path, "lib/util.ts", "export const v = 1;\n")
    _write_ts(tmp_path, "src/a/entry.ts", 'import "@/shared/util";\n')
    from code_health.checks.dependency_direction.typescript import (
        _load_tsconfig_paths,
        _resolve_specifier,
        _Resolver,
    )

    paths = _load_tsconfig_paths(tmp_path, "tsconfig.json")
    resolver = _Resolver(
        known={"src/a/entry.ts", "src/shared/util.ts", "lib/util.ts"}, paths=paths
    )
    assert (
        _resolve_specifier("src/a/entry.ts", "@/shared/util", resolver) == "lib/util.ts"
    )
    assert _resolve_specifier("src/a/entry.ts", "@/other", resolver) is None
    # Exact alias beats wildcard
    _write_ts(tmp_path, "exact_src/exact.ts", "export const x = 1;\n")
    r2 = _Resolver(known=resolver.known | {"exact_src/exact.ts"}, paths=paths)
    assert (
        _resolve_specifier("src/a/entry.ts", "@shared/exact", r2)
        == "exact_src/exact.ts"
    )


def test_ts_parent_import_resolves_root_index_cycle(tmp_path: Path) -> None:
    _write_ts(tmp_path, "index.ts", 'import "./sub/back";\n')
    _write_ts(tmp_path, "sub/back.ts", 'import "..";\n')
    result = dependency_direction(
        load_scan_context(
            tmp_path,
            __import__(
                "code_health.core.config", fromlist=["parse_config"]
            ).parse_config(
                {"dependency-direction": {"typescript": {"package-cycles": True}}}
            ),
        )
    )
    hits = [b for b in result.blockers if b.rule == "typescript-package-cycle"]
    assert len(hits) == 1
    assert ". <-> sub" in hits[0].message


def test_tsconfig_invalid_utf8_falls_back_without_crash(tmp_path: Path) -> None:
    from code_health.checks.dependency_direction.typescript import _load_tsconfig_paths

    (tmp_path / "tsconfig.json").write_bytes(b"{\xff\xfe")
    assert _load_tsconfig_paths(tmp_path, "tsconfig.json").entries == ()


def test_ts_import_type_counts_as_edge(tmp_path: Path) -> None:
    _write_ts(
        tmp_path,
        "src/a/a.ts",
        'import type { B } from "../b/b";\nexport type A = string;\n',
    )
    _write_ts(
        tmp_path,
        "src/b/b.ts",
        'import type { A } from "../a/a";\nexport type B = string;\n',
    )
    from code_health.core.config import parse_config

    result = dependency_direction(
        load_scan_context(
            tmp_path,
            parse_config(
                {"dependency-direction": {"typescript": {"package-cycles": True}}}
            ),
        )
    )
    assert any(b.rule == "typescript-package-cycle" for b in result.blockers)


def test_r2_nested_tsconfig_paths_resolve_from_repo_root(tmp_path: Path) -> None:
    files = {
        "app/.code-health.toml": (
            "[dependency-direction.typescript]\n"
            "package-cycles = true\n"
            'tsconfig = "tsconfig.json"\n'
        ),
        "app/tsconfig.json": json.dumps(
            {"compilerOptions": {"baseUrl": ".", "paths": {"@/*": ["src/*"]}}}
        ),
        "app/src/a/out.ts": 'import "@/b/leaf";\n',
        "app/src/a/leaf.ts": "export const x = 1;\n",
        "app/src/b/leaf.ts": "export const y = 1;\n",
        "app/src/b/back.ts": 'import "../a/leaf";\n',
    }
    for rel, text in files.items():
        _write_ts(tmp_path, rel, text)
    result = dependency_direction(load_scan_context(tmp_path, load_config(tmp_path)))
    blockers = [b for b in result.blockers if b.rule == "typescript-package-cycle"]
    assert len(blockers) == 1


def test_r2_mts_cts_sources_participate_as_package_sources(tmp_path: Path) -> None:
    files = {
        ".code-health.toml": (
            "[dependency-direction.typescript]\npackage-cycles = true\n"
        ),
        "src/a/out.mts": 'import "../b/back";\n',
        "src/a/leaf.ts": "export const x = 1;\n",
        "src/b/back.cts": 'import "../a/leaf";\n',
        "src/b/leaf.ts": "export const y = 1;\n",
    }
    for rel, text in files.items():
        _write_ts(tmp_path, rel, text)
    result = dependency_direction(load_scan_context(tmp_path, load_config(tmp_path)))
    blockers = [b for b in result.blockers if b.rule == "typescript-package-cycle"]
    assert len(blockers) == 1
