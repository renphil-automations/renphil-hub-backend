"""Prerequisite graph helpers shared by flow blueprints and flow instances.

An edge is ``(task_id, prerequisite_task_id)`` — the same shape as a row of
``blueprint_task_prerequisites`` / ``task_prerequisites``. Pure functions:
no database access.
"""

from __future__ import annotations

from collections.abc import Iterable

Edge = tuple[int, int]


def prerequisites_of(edges: Iterable[Edge], node: int) -> list[int]:
    return list(dict.fromkeys(p for t, p in edges if t == node))


def dependents_of(edges: Iterable[Edge], node: int) -> list[int]:
    return list(dict.fromkeys(t for t, p in edges if p == node))


def find_cycle(edges: Iterable[Edge]) -> list[int] | None:
    """A cycle as a node path (first node repeated last), or ``None``."""
    graph: dict[int, list[int]] = {}
    for task_id, prerequisite_id in edges:
        graph.setdefault(task_id, []).append(prerequisite_id)
        graph.setdefault(prerequisite_id, [])
    WHITE, GREY, BLACK = 0, 1, 2
    color = dict.fromkeys(graph, WHITE)
    for start in graph:
        if color[start] != WHITE:
            continue
        path: list[int] = [start]
        stack = [iter(graph[start])]
        color[start] = GREY
        while stack:
            nxt = next(stack[-1], None)
            if nxt is None:
                color[path.pop()] = BLACK
                stack.pop()
            elif color[nxt] == GREY:
                return path[path.index(nxt):] + [nxt]
            elif color[nxt] == WHITE:
                color[nxt] = GREY
                path.append(nxt)
                stack.append(iter(graph[nxt]))
    return None


def indirect_path(edges: Iterable[Edge], task: int, prerequisite: int) -> list[int] | None:
    """A path ``task -> … -> prerequisite`` through at least one other node
    (the direct edge itself is ignored), or ``None``."""
    graph: dict[int, list[int]] = {}
    for t, p in edges:
        if (t, p) != (task, prerequisite):
            graph.setdefault(t, []).append(p)
    previous: dict[int, int] = {}
    queue, seen = [task], {task}
    while queue:
        node = queue.pop(0)
        for nxt in graph.get(node, []):
            if nxt in seen:
                continue
            previous[nxt] = node
            if nxt == prerequisite:
                path = [nxt]
                while path[-1] != task:
                    path.append(previous[path[-1]])
                return path[::-1]
            seen.add(nxt)
            queue.append(nxt)
    return None


def redundant_edges(edges: Iterable[Edge]) -> set[Edge]:
    """Direct edges whose prerequisite is also reached through another path."""
    edges = set(edges)
    return {edge for edge in edges if indirect_path(edges, *edge) is not None}


def bridge_edges_on_removal(edges: Iterable[Edge], node: int) -> set[Edge]:
    """Edges to add so removing ``node`` keeps every dependency it carried:
    each of its prerequisites becomes a direct prerequisite of each of its
    dependents, unless that pair is already linked, directly or through
    another path."""
    edges = set(edges)
    remaining = {(t, p) for t, p in edges if node not in (t, p)}
    candidates = {
        (s, p)
        for p in prerequisites_of(edges, node)
        for s in dependents_of(edges, node)
        if (s, p) not in edges
    }
    return {edge for edge in candidates if indirect_path(remaining | candidates, *edge) is None}


def enabled_nodes(nodes: Iterable[int], edges: Iterable[Edge], done: Iterable[int]) -> set[int]:
    """Nodes whose every direct or indirect prerequisite is in ``done``.
    Assumes the graph is acyclic."""
    prerequisites: dict[int, list[int]] = {n: [] for n in nodes}
    for task_id, prerequisite_id in set(edges):
        prerequisites.setdefault(task_id, []).append(prerequisite_id)
        prerequisites.setdefault(prerequisite_id, [])
    dependents: dict[int, list[int]] = {n: [] for n in prerequisites}
    for task_id, ps in prerequisites.items():
        for p in ps:
            dependents[p].append(task_id)
    done = set(done)
    pending_count = {n: len(ps) for n, ps in prerequisites.items()}
    ready = [n for n, count in pending_count.items() if count == 0]
    enabled: set[int] = set()
    # Topological order: a node's prerequisites are settled before it.
    while ready:
        node = ready.pop()
        if all(p in done and p in enabled for p in prerequisites[node]):
            enabled.add(node)
        for s in dependents[node]:
            pending_count[s] -= 1
            if pending_count[s] == 0:
                ready.append(s)
    return enabled
