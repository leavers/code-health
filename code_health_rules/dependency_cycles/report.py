"""Report sibling cycles with one real file import per step."""

from __future__ import annotations

import posixpath
from collections import Counter
from itertools import pairwise

from code_health.rules import Blocker, Result

from .graph import MAX_CYCLE_SETS, Graph, _CycleSearch, strong_components

# Escape only the line boundaries recognized by str.splitlines().
_LINE_BREAK_ESCAPES = {
    ord(char): repr(char)[1:-1] for char in "\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029"
}


def _cycle_blocker(lang: str, graph: Graph, chain: list[str]) -> Blocker:
    """Display short sibling names while retaining full paths in the evidence."""
    scope = posixpath.dirname(chain[0]) or "."
    edges = [graph.examples[pair] for pair in pairwise(chain)]
    names = [
        posixpath.basename(node) + ("/" if node != edge.source else "")
        for node, edge in zip(chain, edges)
    ]
    names.append(names[0])
    files = ", ".join(f"{e.source}:{e.line} -> {e.target}" for e in edges)
    message = f"{lang} scope {scope}/ cycle: {' -> '.join(names)} (files: {files})"
    return Blocker(
        rule="dependency-cycle",
        message=message.translate(_LINE_BREAK_ESCAPES),
        path=edges[0].source,
        line=edges[0].line,
        order=(len(edges), tuple(sorted(chain[:-1]))),
    )


def report_cycles(
    lang: str, graphs: dict[str, Graph], allowed: set[frozenset[str]]
) -> Result:
    """Share one cycle limit across all scopes and summarize non-exempt cycles."""
    search = _CycleSearch(limit=MAX_CYCLE_SETS)
    components = []
    for scope, graph in sorted(graphs.items()):
        for component in strong_components(graph.adj):
            search.run_component(component, graph.adj)
            components.append((scope, component))

    result = Result()
    groups = {node: comp[0] for _, comp in components for node in comp}
    counts: Counter[str] = Counter()
    for nodes, chain in search.result.items():
        if nodes in allowed:
            continue
        graph = graphs[posixpath.dirname(chain[0])]
        result.blockers.append(_cycle_blocker(lang, graph, chain))
        counts[groups[chain[0]]] += 1
    result.blockers.sort(key=lambda b: b.order or (0, ()))
    for scope, component in components:
        if count := counts[component[0]]:
            noun = "cycle" if count == 1 else "cycles"
            note = (
                f"{lang} scope {scope or '.'}/ SCC ({len(component)} nodes, "
                f"{count} reported {noun}): {', '.join(component)}"
            )
            result.notes.append(note.translate(_LINE_BREAK_ESCAPES))
    return result
