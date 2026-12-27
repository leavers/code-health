"""Conservative checks for positional parameter and default-value design."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from code_health.rules import Blocker, Context, Coverage, Result, Task

from code_health_rules.parameter_sanity.config import Settings
from code_health_rules.parameter_sanity.syntax import (
    Call,
    Function,
    Parameter,
    _field,
    _text,
    _walk,
    parse_calls,
    parse_functions,
    supported,
)
from code_health_rules.shared import batches
from code_health_rules.shared.helpers import record_coverage
from code_health_rules.shared.metrics import language_of, measure_file


@dataclass(slots=True, frozen=True)
class DefaultCandidate:
    """One guarded, defaultable parameter awaiting global call-site analysis."""

    path: str
    language: str
    func_name: str
    line: int
    param_name: str
    param_index: int
    param_type: str


@dataclass(slots=True, frozen=True)
class CallSummary:
    """Picklable summary of one bare-identifier call site."""

    language: str
    name: str
    arguments: tuple[tuple[str | None, str | None], ...]


@dataclass(slots=True, frozen=True)
class BatchPayload:
    """Per-batch extracted facts merged during global reduction."""

    decl_counts: tuple[tuple[tuple[str, str], int], ...]
    candidates: tuple[DefaultCandidate, ...]
    calls: tuple[CallSummary, ...]


def _body(function: Function) -> Any | None:
    """Return a function body node."""
    return _field(function.node, "body")


def _literal(node: Any, language: str) -> str | None:
    """Return a normalized simple literal, or None for unknown expressions."""
    text = _text(node).strip()
    if language == "python":
        if text in {"True", "False", "None"} or text.lstrip("-").isdigit():
            return text.lower()
        if len(text) >= 2 and text[0] in "'\"" and text[-1] == text[0]:
            return text
    elif language in {"ts", "tsx", "js"}:
        if text in {"true", "false", "null"} or text.lstrip("-").isdigit():
            return text
        if len(text) >= 2 and text[0] in "'\"`" and text[-1] == text[0]:
            return text
    elif language == "zig":
        if text in {"true", "false", "null"} or text.lstrip("-").isdigit():
            return text
        if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
            return text
    return None


def _name(node: Any) -> str:
    """Return the source identifier text."""
    return _text(node).strip()


def _contains_identifier(node: Any, name: str) -> list[Any]:
    """Return identifier nodes with an exact name."""
    return [
        item
        for item in _walk(node)
        if item.type in {"identifier", "field_identifier"} and _name(item) == name
    ]


def _pair_destination(node: Any, parameter: Parameter) -> str | None:
    """Return a dictionary or object key receiving a parameter."""
    value = _field(node, "value")
    key = _field(node, "key")
    if value is None or key is None or _text(value) != parameter.name:
        return None
    return _text(key).strip("'\"")


def _assignment_destination(node: Any, parameter: Parameter) -> str | None:
    """Return a struct field receiving a parameter in an assignment."""
    right = _field(node, "right")
    left = _field(node, "left")
    if right is None or left is None or _text(right) != parameter.name:
        return None
    if left.type == "field_expression" and left.named_children:
        return _text(left.named_children[0])
    member = _field(left, "member")
    return _text(member) if member is not None else None


def _shorthand_destination(node: Any, parameter: Parameter) -> str | None:
    """Return a shorthand object property receiving a parameter."""
    return parameter.name if _text(node) == parameter.name else None


_DESTINATION_HANDLERS = {
    "pair": _pair_destination,
    "assignment_expression": _assignment_destination,
    "shorthand_property_identifier": _shorthand_destination,
}


def _destination_names(function: Function, parameter: Parameter) -> set[str]:
    """Find direct object, dictionary, or struct fields receiving a parameter."""
    body = _body(function)
    if body is None:
        return set()
    return {
        destination
        for node in _walk(body)
        if (handler := _DESTINATION_HANDLERS.get(node.type)) is not None
        if (destination := handler(node, parameter)) is not None
    }


def _same_type_candidates(
    function: Function,
) -> list[tuple[tuple[Parameter, ...], set[str]]]:
    """Return same-type groups with distinct direct named destinations."""
    groups: dict[str, list[Parameter]] = {}
    for parameter in function.parameters:
        if (
            parameter.variadic
            or parameter.keyword_only
            or parameter.has_default
            or parameter.name in {"self", "this", "_"}
        ):
            continue
        groups.setdefault(parameter.type_name, []).append(parameter)
    result: list[tuple[tuple[Parameter, ...], set[str]]] = []
    for parameters in groups.values():
        if len(parameters) < 3:
            continue
        destinations = {
            parameter.name: _destination_names(function, parameter)
            for parameter in parameters
        }
        flattened = [name for values in destinations.values() for name in values]
        if all(destinations.values()) and len(set(flattened)) == len(flattened):
            result.append((tuple(parameters), set(flattened)))
    return result


def _parameter_type_is_defaultable(parameter: Parameter, language: str) -> bool:
    """Return whether the language type has a simple default literal."""
    type_name = parameter.type_name
    if language == "python":
        return type_name in {"bool", "int", "str"}
    if language in {"ts", "tsx", "js"}:
        return type_name in {"boolean", "number", "string"}
    return (
        type_name == "bool"
        or type_name.startswith(("u", "i"))
        or type_name == "[]const u8"
    )


def _condition_uses_parameter(condition: Any, parameter: Parameter) -> bool:
    """Return whether a guard directly refers to one parameter."""
    return bool(_contains_identifier(condition, parameter.name))


def _branch_body(if_node: Any) -> Any | None:
    """Return the consequence block or statement."""
    return _field(if_node, "consequence") or _field(if_node, "body")


def _has_else(if_node: Any) -> bool:
    """Return whether a guard has an alternate branch."""
    return _field(if_node, "alternative") is not None or any(
        child.type == "else_clause" for child in if_node.named_children
    )


def _statement_count(node: Any | None) -> int:
    """Count direct logical statements in a body."""
    if node is None:
        return 0
    if node.type in {"block", "statement_block", "block_expression"}:
        nested = _field(node, "body") or node
        return len(nested.named_children)
    return 1


def _guard_for(function: Function, parameter: Parameter) -> Any | None:
    """Find the only small if guard that uses a parameter."""
    body = _body(function)
    if body is None:
        return None
    uses = _contains_identifier(body, parameter.name)
    guards = []
    for node in _walk(body):
        if node.type != "if_statement":
            continue
        condition = _field(node, "condition")
        if condition is not None and _condition_uses_parameter(condition, parameter):
            guards.append(node)
    if len(guards) != 1 or len(uses) != 1:
        return None
    guard = guards[0]
    if _has_else(guard):
        return None
    branch = _branch_body(guard)
    if _statement_count(branch) > 3:
        return None
    if _statement_count(body) == 0 or _statement_count(branch) * 2 >= _statement_count(
        body
    ):
        return None
    return guard


def _call_summary(call: Call) -> CallSummary:
    """Extract picklable literal argument facts from one parsed call."""
    entries: list[tuple[str | None, str | None]] = []
    for argument in call.arguments:
        if call.language == "python" and argument.type == "keyword_argument":
            name = _field(argument, "name")
            if name is None:
                continue
            value = _field(argument, "value")
            literal = _literal(value, call.language) if value is not None else None
            entries.append((_text(name), literal))
        else:
            entries.append((None, _literal(argument, call.language)))
    return CallSummary(
        language=call.language,
        name=call.name,
        arguments=tuple(entries),
    )


def _call_literal(
    summary: CallSummary, param_name: str, param_index: int
) -> str | None:
    """Return one positional or Python keyword argument literal from a summary."""
    positional = 0
    for kw_name, literal in summary.arguments:
        if kw_name is not None:
            if kw_name == param_name:
                return literal
            continue
        if positional == param_index:
            return literal
        positional += 1
    return None


def _default_value(
    candidate: DefaultCandidate,
    matching: list[CallSummary],
) -> str | None:
    """Return a common literal passed at every known direct call site."""
    if len(matching) < 2:
        return None
    values: list[str] = []
    for call in matching:
        value = _call_literal(call, candidate.param_name, candidate.param_index)
        if value is None:
            return None
        values.append(value)
    return values[0] if len(set(values)) == 1 else None


def _same_type_blocker(
    function: Function,
    parameters: tuple[Parameter, ...],
    destinations: set[str],
) -> Blocker:
    """Build one same-type parameter blocker."""
    names = ", ".join(parameter.name for parameter in parameters)
    type_name = parameters[0].type_name
    suggestion = {
        "python": "keyword-only parameters",
        "ts": "one options object",
        "tsx": "one options object",
        "js": "one options object",
        "zig": "one options struct",
    }[function.language]
    message = (
        f"{names} share type {type_name!r} and flow to distinct named destinations "
        f"({', '.join(sorted(destinations))}); use {suggestion}"
    )
    return Blocker(
        rule="parameter-sanity",
        message=message,
        path=function.path,
        line=function.line,
        unit=function.name,
        value=len(parameters),
        limit=2,
    )


def _default_blocker(candidate: DefaultCandidate, value: str) -> Blocker:
    """Build one repeated default-value blocker."""
    message = (
        f"{candidate.param_name}: {candidate.param_type} only guards a small "
        f"special case; all resolved calls pass {value}, so put it in one options "
        "value with that default"
    )
    return Blocker(
        rule="parameter-sanity",
        message=message,
        path=candidate.path,
        line=candidate.line,
        unit=candidate.func_name,
        value=1,
        limit=0,
    )


def _inspect_function(
    function: Function,
    blockers: list[Blocker],
    candidates: list[DefaultCandidate],
) -> None:
    """Collect local same-type blockers and guarded default-value candidates."""
    for parameters, destinations in _same_type_candidates(function):
        blockers.append(_same_type_blocker(function, parameters, destinations))
    for parameter in function.parameters:
        if parameter.has_default or not _parameter_type_is_defaultable(
            parameter, function.language
        ):
            continue
        if _guard_for(function, parameter) is None:
            continue
        candidates.append(
            DefaultCandidate(
                path=function.path,
                language=function.language,
                func_name=function.name,
                line=function.line,
                param_name=parameter.name,
                param_index=parameter.index,
                param_type=parameter.type_name,
            )
        )


class ParameterBatchTask(Task[Settings]):
    """Parse one batch of scoped and common files for parameter-sanity facts."""

    options_type = Settings

    def __init__(self, entries: tuple[tuple[str, bool], ...]) -> None:
        """Store ``(path, is_scoped)`` pairs for this batch."""
        self.entries = entries

    def run(self, ctx: Context[Settings]) -> Result:
        """Parse files in the batch and emit local blockers plus picklable facts."""
        blockers: list[Blocker] = []
        coverage = Coverage()
        decl_counts: dict[tuple[str, str], int] = {}
        candidates: list[DefaultCandidate] = []
        call_summaries: list[CallSummary] = []

        for path, is_scoped in self.entries:
            content = ctx.read_text(path)
            tree, functions = parse_functions(path, content)
            calls = parse_calls(path, tree)
            call_summaries.extend(_call_summary(call) for call in calls)
            if not is_scoped:
                continue
            language = functions[0].language if functions else language_of(path)
            missing = (
                tree.root_node.has_error
                and measure_file(path, content, language).parse_error is not None
            )
            record_coverage(coverage, language, path, missing=missing)
            for function in functions:
                key = (function.language, function.name)
                decl_counts[key] = decl_counts.get(key, 0) + 1
                _inspect_function(function, blockers, candidates)

        payload = BatchPayload(
            decl_counts=tuple(sorted(decl_counts.items())),
            candidates=tuple(candidates),
            calls=tuple(call_summaries),
        )
        return Result(blockers=blockers, coverage=coverage, data=payload)


def reduce_parameter_sanity(
    ctx: Context[Any],
    parent: Result,
    children: list[Result],
) -> Result:
    """Resolve global default-value blockers across all parsed batches."""
    del ctx
    merged = Result.merge((parent, *children))
    coverage = merged.coverage if merged.coverage is not None else Coverage()
    decl_counts: dict[tuple[str, str], int] = {}
    candidates: list[DefaultCandidate] = []
    calls_by_key: dict[tuple[str, str], list[CallSummary]] = {}

    for child in children:
        payload: BatchPayload | None = child.data
        if payload is None:
            continue
        for key, count in payload.decl_counts:
            decl_counts[key] = decl_counts.get(key, 0) + count
        candidates.extend(payload.candidates)
        for call in payload.calls:
            calls_by_key.setdefault((call.language, call.name), []).append(call)

    blockers = list(merged.blockers)
    for candidate in sorted(
        candidates,
        key=lambda item: (
            item.path,
            item.line,
            item.func_name,
            item.param_index,
            item.param_name,
        ),
    ):
        key = (candidate.language, candidate.func_name)
        if decl_counts.get(key, 0) != 1:
            continue
        value = _default_value(candidate, calls_by_key.get(key, []))
        if value is not None:
            blockers.append(_default_blocker(candidate, value))

    return Result(
        blockers=blockers,
        notes=merged.notes,
        errors=merged.errors,
        coverage=coverage,
        incomplete=merged.incomplete,
    )


class Rule(Task[Settings]):
    """Check scoped functions for confusing positions and repeated options."""

    options_type = Settings

    def run(self, ctx: Context[Settings]) -> Result:
        """Spawn batched parsers for scoped and common files, then reduce globally."""
        scoped_paths = set(ctx.files_for())
        common_paths = set(ctx.common_files())
        all_paths = sorted(
            path for path in (scoped_paths | common_paths) if supported(path)
        )
        if not all_paths:
            return Result(coverage=Coverage())
        tasks = [
            ParameterBatchTask(tuple((path, path in scoped_paths) for path in batch))
            for batch in batches(all_paths)
        ]
        ctx.spawn(*tasks)
        return Result(coverage=Coverage(), reducer=reduce_parameter_sanity)


__all__ = [
    "BatchPayload",
    "CallSummary",
    "DefaultCandidate",
    "ParameterBatchTask",
    "Rule",
    "reduce_parameter_sanity",
]
