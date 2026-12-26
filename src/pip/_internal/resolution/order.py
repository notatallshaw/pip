"""Install dependencies before the packages that require them."""

from collections.abc import Iterator

from pip._internal.req.req_install import InstallRequirement
from pip._internal.req.req_set import RequirementSet

# None is the root. Each project lists its direct dependencies, including
# those already installed, which may connect two packages to install.
DependencyGraph = dict[str | None, list[str | None]]


def installation_order(
    graph: DependencyGraph, req_set: RequirementSet
) -> list[InstallRequirement]:
    if not req_set.requirements:
        return []

    weights = get_topological_weights(graph, set(req_set.requirements))
    # RequirementSet keys are canonical project names. Break ties by name.
    names = sorted(
        req_set.requirements, key=lambda name: (weights[name], name), reverse=True
    )
    return [req_set.requirements[name] for name in names]


def get_topological_weights(
    graph: DependencyGraph, requirement_keys: set[str]
) -> dict[str | None, int]:
    """Peel off leaves, then order the remaining cycles and their dependents."""
    weights: dict[str | None, int] = {}
    parents: dict[str | None, list[str | None]] = {node: [] for node in graph}
    remaining = {node: len(children) for node, children in graph.items()}
    for node, children in graph.items():
        for child in children:
            parents[child].append(node)

    leaves = [node for node in graph if node is not None and not graph[node]]
    while leaves:
        weight = len(remaining) - 1
        next_leaves = []
        for leaf in leaves:
            if leaf in requirement_keys:
                weights[leaf] = weight

            del remaining[leaf]
            for parent in parents[leaf]:
                remaining[parent] -= 1
                if parent is not None and not remaining[parent]:
                    next_leaves.append(parent)
        leaves = next_leaves

    if len(weights) < len(requirement_keys):
        order = _order_cycles(graph, parents, remaining)
        for weight, node in enumerate(order, start=1):
            if node in requirement_keys:
                weights[node] = weight

    return weights


def _order_cycles(
    graph: DependencyGraph, parents: DependencyGraph, remaining: dict[str | None, int]
) -> Iterator[str]:
    """Group mutually dependent packages in dependent-first order."""
    # Kosaraju's first pass records finish order without recursing on long paths.
    finished = []
    visited: set[str | None] = {None}
    stack: list[tuple[str | None, Iterator[str | None]]] = [(None, iter(graph[None]))]
    while stack:
        node, children = stack[-1]
        for child in children:
            if child in remaining and child not in visited:
                visited.add(child)
                stack.append((child, iter(graph[child])))
                break
        else:
            stack.pop()
            if node is not None:
                finished.append(node)

    # In reverse finish order, following parent edges reaches exactly one
    # unassigned component. Keep traversal order within each component.
    groups: list[list[str]] = []
    group_for: dict[str, list[str]] = {}
    for node in reversed(finished):
        if node not in group_for:
            group: list[str] = []
            groups.append(group)
            group_for[node] = group
            pending = [node]
            while pending:
                for parent in parents[pending.pop()]:
                    if parent is not None and parent not in group_for:
                        group_for[parent] = group
                        pending.append(parent)

        group_for[node].append(node)

    for group in groups:
        yield from group
