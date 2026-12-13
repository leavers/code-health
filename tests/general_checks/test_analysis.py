from __future__ import annotations

from code_health.analysis.documentation import declarations
from code_health.analysis.metrics import language_of, measure_file
from code_health.analysis.parameter_syntax import (
    parse_calls,
    parse_functions,
    supported,
)


def test_language_of_maps_known_and_unknown_suffixes() -> None:
    assert language_of("src/app.py") == "python"
    assert language_of("src/mod.mts") == "ts"
    assert language_of("src/mod.tsx") == "tsx"
    assert language_of("src/mod.cjs") == "js"
    assert language_of("src/main.zig") == "zig"
    assert language_of("README.md") == "markdown"
    assert language_of("data/app.blp") == "other"


def test_measure_file_extracts_units_scopes_and_parse_errors() -> None:
    python_src = (
        "def f(a: int, /, b: str, *, c: bool = False) -> int:\n"
        "    # comment\n"
        "    if a > 0:\n"
        "        for i in range(a):\n"
        "            return i\n"
        "    return 0\n"
    )
    metrics = measure_file("src/a.py", python_src, "python")
    assert metrics.coverage == {"function-size": "full"}
    assert metrics.parse_error is None
    assert len(metrics.units) == 1
    unit = metrics.units[0]
    assert unit.name == "f"
    assert unit.params == 3
    assert unit.nesting == 2
    assert unit.cognitive == 3
    assert unit.code_lines == 5
    assert {scope.kind for scope in metrics.scopes} == {"if", "loop"}

    manual = measure_file("data/ui.blp", "Window {}\n", "other")
    assert manual.coverage == {"function-size": "manual"}
    assert manual.parse_error is None

    broken = measure_file("src/bad.py", "def broken(:\n    pass\n", "python")
    assert broken.parse_error is not None
    assert "parse error" in broken.parse_error


def test_declarations_covers_python_ts_and_zig() -> None:
    py_src = (
        "def documented():\n"
        '    """ok"""\n'
        "    return 1\n\n"
        "class Box:\n"
        "    def inner_method():\n"
        "        pass\n"
    )
    py_decls = declarations(py_src, "python")
    assert [(d.identity, d.documented) for d in py_decls] == [
        ("function:documented", True),
        ("class:Box", False),
    ]

    ts_src = (
        "/** JSDoc */\nexport function greet(x: string): void {}\nfunction raw() {}\n"
    )
    ts_decls = declarations(ts_src, "ts")
    assert [(d.identity, d.documented) for d in ts_decls] == [
        ("function:greet", True),
        ("function:raw", False),
    ]

    zig_src = (
        "/// Container doc.\n"
        "const Box = struct {\n"
        "    /// Field doc.\n"
        "    value: i32,\n"
        "    pub fn get(self: Box) i32 {\n"
        "        // local struct comment\n"
        "        const Inner = struct {\n"
        "            /// Helper doc.\n"
        "            fn helper() void {}\n"
        "        };\n"
        "        _ = Inner;\n"
        "        return self.value;\n"
        "    }\n"
        "};\n"
    )
    zig_decls = declarations(zig_src, "zig")
    assert [(d.identity, d.documented) for d in zig_decls] == [
        ("struct:Box", True),
        ("field:Box.value", True),
        ("function:Box.get", False),
        ("struct:Box.get.Inner", True),
        ("function:Box.get.Inner.helper", True),
    ]


def test_parameter_syntax_extracts_internal_functions_and_bare_calls() -> None:
    assert supported("src/a.py") is True
    assert supported("src/a.zig") is True
    assert supported("README.md") is False

    py_src = (
        "@dec\n"
        "def exported(x: int) -> int:\n"
        "    return x\n\n"
        "def helper(a: int, /, b: str, *, flag: bool = True) -> None:\n"
        "    helper(a, b, flag=flag)\n"
        "    obj.method(a)\n"
    )
    tree, funcs = parse_functions("src/a.py", py_src)
    assert [f.name for f in funcs] == ["helper"]
    assert [
        (p.name, p.type_name, p.keyword_only, p.has_default)
        for p in funcs[0].parameters
    ] == [
        ("a", "int", False, False),
        ("b", "str", False, False),
        ("flag", "bool", True, True),
    ]
    calls = parse_calls("src/a.py", tree)
    assert [(c.name, len(c.arguments)) for c in calls] == [("helper", 3)]

    zig_src = (
        "pub fn entry(x: i32) void {}\n"
        "fn local(a: i32, b: anytype) void {\n"
        "    local(a, b);\n"
        "}\n"
    )
    zig_tree, zig_funcs = parse_functions("src/a.zig", zig_src)
    assert [f.name for f in zig_funcs] == ["local"]
    assert [(p.name, p.variadic) for p in zig_funcs[0].parameters] == [
        ("a", False),
        ("b", True),
    ]
    assert [c.name for c in parse_calls("src/a.zig", zig_tree)] == ["local"]
