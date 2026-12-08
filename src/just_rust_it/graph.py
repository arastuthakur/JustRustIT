"""Whole-program dependency graph, call graph, Tarjan SCC cycle detection, and topological ordering."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from just_rust_it.models import ParsedFileAST, SymbolRecord


@dataclass
class GraphAnalysisResult:
    """Outputs of dependency, call, module, and entry-point graph construction."""

    file_dependency_graph: dict[str, Any]
    module_dependency_graph: dict[str, Any]
    function_call_graph: dict[str, Any]
    module_map: dict[str, Any]
    entry_points: dict[str, Any]
    topological_file_order: list[str]
    file_tiers: dict[str, int]
    circular_dependencies: list[list[str]] = field(default_factory=list)


def tarjan_scc(nodes: list[str], edges: dict[str, set[str]]) -> list[list[str]]:
    """Tarjan's strongly connected components algorithm (returns SCCs in reverse topological order)."""
    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    def strongconnect(node: str) -> None:
        nonlocal index_counter
        indices[node] = index_counter
        lowlink[node] = index_counter
        index_counter += 1
        stack.append(node)
        on_stack.add(node)

        for neighbor in sorted(edges.get(node, set())):
            if neighbor not in indices:
                strongconnect(neighbor)
                lowlink[node] = min(lowlink[node], lowlink[neighbor])
            elif neighbor in on_stack:
                lowlink[node] = min(lowlink[node], indices[neighbor])

        if lowlink[node] == indices[node]:
            component: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                component.append(w)
                if w == node:
                    break
            sccs.append(sorted(component))

    for n in sorted(nodes):
        if n not in indices:
            strongconnect(n)

    return sccs


def compute_topological_tiers(
    nodes: list[str], dependencies: dict[str, set[str]]
) -> tuple[list[str], dict[str, int], list[list[str]]]:
    """Compute bottom-up migration order (dependencies before dependents) and detect cycles.

    `dependencies[u]` contains nodes `v` that `u` depends on (so `v` must be migrated before `u`).
    """
    node_set = set(nodes)
    clean_deps: dict[str, set[str]] = {
        n: {d for d in dependencies.get(n, set()) if d in node_set} for n in nodes
    }
    sccs = tarjan_scc(nodes, clean_deps)

    cycles: list[list[str]] = []
    node_to_scc: dict[str, int] = {}
    for idx, comp in enumerate(sccs):
        for n in comp:
            node_to_scc[n] = idx
        if len(comp) > 1 or (len(comp) == 1 and comp[0] in clean_deps.get(comp[0], set())):
            cycles.append(comp)

    # Tarjan emits sinks (nodes with zero dependencies) first.
    scc_tier: dict[int, int] = {}
    for idx, comp in enumerate(sccs):
        dep_tiers = [
            scc_tier[node_to_scc[d]]
            for n in comp
            for d in clean_deps.get(n, set())
            if node_to_scc[d] != idx
        ]
        scc_tier[idx] = (max(dep_tiers) + 1) if dep_tiers else 0

    file_tiers: dict[str, int] = {n: scc_tier[node_to_scc[n]] for n in nodes}
    ordered_nodes = sorted(nodes, key=lambda n: (file_tiers[n], n))
    return ordered_nodes, file_tiers, cycles


def build_graphs(parsed_files: list[ParsedFileAST]) -> GraphAnalysisResult:
    """Build file, module, and function call graphs from parsed ASTs."""
    file_nodes = sorted(p.file_record.rel_path for p in parsed_files)
    file_deps: dict[str, set[str]] = {f: set() for f in file_nodes}
    file_edges_list: list[dict[str, Any]] = []
    external_file_deps: dict[str, list[str]] = defaultdict(list)

    # Index symbols by name and qualified name for call & type resolution
    symbols_by_id: dict[str, SymbolRecord] = {}
    symbols_by_qname: dict[str, list[SymbolRecord]] = defaultdict(list)
    symbols_by_name: dict[str, list[SymbolRecord]] = defaultdict(list)

    for parsed in parsed_files:
        for sym in parsed.symbols:
            symbols_by_id[sym.symbol_id] = sym
            symbols_by_qname[sym.qualified_name].append(sym)
            symbols_by_name[sym.name].append(sym)

    # Build file-level edges from imports
    for parsed in parsed_files:
        src = parsed.file_record.rel_path
        for imp in parsed.imports:
            if imp.target_file and imp.target_file in file_deps and imp.target_file != src:
                file_deps[src].add(imp.target_file)
                file_edges_list.append({
                    "from": src,
                    "to": imp.target_file,
                    "kind": "import",
                    "raw": imp.raw_import,
                    "line": imp.line_number,
                })
            elif imp.external_package:
                external_file_deps[src].append(imp.external_package)

    # Also infer file dependencies from type references and calls across files
    for parsed in parsed_files:
        src = parsed.file_record.rel_path
        imported_targets = set(file_deps[src])
        for sym in parsed.symbols:
            for ref in (*sym.type_refs, *sym.calls):
                candidates = symbols_by_qname.get(ref) or symbols_by_name.get(ref.split(".")[-1].split("::")[-1], [])
                if len(candidates) == 1:
                    target_file = candidates[0].file_path
                    if target_file != src and target_file in file_deps and target_file not in imported_targets:
                        file_deps[src].add(target_file)
                        imported_targets.add(target_file)
                        file_edges_list.append({
                            "from": src,
                            "to": target_file,
                            "kind": "symbol_reference",
                            "raw": ref,
                            "line": sym.start_line,
                        })

    topo_order, file_tiers, cycles = compute_topological_tiers(file_nodes, file_deps)

    # Build module map and module dependency graph
    modules: dict[str, dict[str, Any]] = {}
    file_to_module: dict[str, str] = {}
    for parsed in parsed_files:
        mod_name = parsed.module_name
        file_to_module[parsed.file_record.rel_path] = mod_name
        entry = modules.setdefault(
            mod_name,
            {
                "module": mod_name,
                "package": parsed.package_name,
                "files": [],
                "languages": set(),
                "exported_symbols": [],
                "imports": set(),
            },
        )
        entry["files"].append(parsed.file_record.rel_path)
        entry["languages"].add(parsed.file_record.language)
        for sym in parsed.symbols:
            if sym.visibility == "public":
                entry["exported_symbols"].append(sym.symbol_id)
        for dep_file in file_deps[parsed.file_record.rel_path]:
            entry["imports"].add(dep_file)

    mod_nodes = sorted(modules.keys())
    mod_deps: dict[str, set[str]] = {m: set() for m in mod_nodes}
    mod_edges: list[dict[str, str]] = []
    for src_file, deps in file_deps.items():
        src_mod = file_to_module.get(src_file, src_file)
        for dst_file in deps:
            dst_mod = file_to_module.get(dst_file, dst_file)
            if src_mod != dst_mod and dst_mod not in mod_deps[src_mod]:
                mod_deps[src_mod].add(dst_mod)
                mod_edges.append({"from": src_mod, "to": dst_mod})

    mod_order, mod_tiers, mod_cycles = compute_topological_tiers(mod_nodes, mod_deps)

    serializable_modules = {
        m: {
            "module": data["module"],
            "package": data["package"],
            "files": sorted(data["files"]),
            "languages": sorted(data["languages"]),
            "exported_symbols": sorted(data["exported_symbols"]),
            "tier": mod_tiers.get(m, 0),
        }
        for m, data in sorted(modules.items())
    }

    # Build function call graph
    call_nodes: dict[str, dict[str, Any]] = {}
    call_edges: list[dict[str, Any]] = []
    adj_calls: dict[str, list[str]] = defaultdict(list)

    for sym in symbols_by_id.values():
        if sym.kind in ("function", "method"):
            call_nodes[sym.symbol_id] = {
                "symbol_id": sym.symbol_id,
                "name": sym.name,
                "qualified_name": sym.qualified_name,
                "file_path": sym.file_path,
                "signature": sym.signature,
                "parameters": [p.to_dict() for p in sym.parameters],
                "return_type": sym.return_type,
                "type_refs": sym.type_refs,
                "global_reads": sym.global_reads,
                "global_writes": sym.global_writes,
                "external_apis": sym.external_apis,
                "is_entry_point": sym.is_entry_point,
            }

    for sym in symbols_by_id.values():
        if sym.kind not in ("function", "method"):
            continue
        caller_file_deps = file_deps.get(sym.file_path, set())
        for callee_raw in sym.calls:
            short = callee_raw.split(".")[-1].split("::")[-1]
            matches = symbols_by_qname.get(callee_raw) or symbols_by_name.get(short, [])
            resolved_target: SymbolRecord | None = None
            if len(matches) == 1:
                resolved_target = matches[0]
            elif len(matches) > 1:
                # Prefer same file, then imported files
                same_file = [m for m in matches if m.file_path == sym.file_path]
                if same_file:
                    resolved_target = same_file[0]
                else:
                    dep_file_matches = [m for m in matches if m.file_path in caller_file_deps]
                    if dep_file_matches:
                        resolved_target = dep_file_matches[0]
                    else:
                        resolved_target = matches[0]

            if resolved_target is not None:
                call_edges.append({
                    "caller": sym.symbol_id,
                    "callee": resolved_target.symbol_id,
                    "callee_name": callee_raw,
                    "resolution": "internal",
                    "cross_file": resolved_target.file_path != sym.file_path,
                })
                adj_calls[sym.symbol_id].append(resolved_target.symbol_id)
            else:
                call_edges.append({
                    "caller": sym.symbol_id,
                    "callee": callee_raw,
                    "callee_name": callee_raw,
                    "resolution": "external_or_unresolved",
                    "cross_file": False,
                })

    # Entry points and statically inferable execution flow
    entry_list: list[dict[str, Any]] = []
    for parsed in parsed_files:
        for sym in parsed.symbols:
            if sym.is_entry_point or sym.symbol_id in parsed.entry_points:
                flow = _trace_execution_flow(sym.symbol_id, adj_calls, max_depth=6)
                entry_list.append({
                    "symbol_id": sym.symbol_id,
                    "name": sym.name,
                    "file_path": sym.file_path,
                    "language": sym.language,
                    "start_line": sym.start_line,
                    "reachable_functions": flow["reachable"],
                    "call_tree": flow["tree"],
                })

    return GraphAnalysisResult(
        file_dependency_graph={
            "nodes": [
                {
                    "file": f,
                    "tier": file_tiers[f],
                    "depends_on": sorted(file_deps[f]),
                    "external_dependencies": sorted(set(external_file_deps.get(f, []))),
                }
                for f in topo_order
            ],
            "edges": sorted(
                file_edges_list,
                key=lambda e: (e["from"], e["to"], e["line"]),
            ),
            "topological_order": topo_order,
            "circular_dependencies": cycles,
        },
        module_dependency_graph={
            "modules": mod_order,
            "edges": sorted(mod_edges, key=lambda e: (e["from"], e["to"])),
            "tiers": mod_tiers,
            "circular_dependencies": mod_cycles,
        },
        function_call_graph={
            "nodes": [call_nodes[k] for k in sorted(call_nodes.keys())],
            "edges": call_edges,
        },
        module_map={
            "modules": serializable_modules,
            "file_to_module": dict(sorted(file_to_module.items())),
        },
        entry_points={
            "count": len(entry_list),
            "entry_points": sorted(entry_list, key=lambda e: (e["file_path"], e["start_line"])),
        },
        topological_file_order=topo_order,
        file_tiers=file_tiers,
        circular_dependencies=cycles,
    )


def _trace_execution_flow(
    root_id: str, adj_calls: dict[str, list[str]], max_depth: int = 6
) -> dict[str, Any]:
    visited: list[str] = []
    seen: set[str] = set()

    def dfs(node: str, depth: int) -> dict[str, Any]:
        children: list[dict[str, Any]] = []
        if node not in seen:
            seen.add(node)
            visited.append(node)
            if depth < max_depth:
                for nxt in adj_calls.get(node, []):
                    children.append(dfs(nxt, depth + 1))
        else:
            return {"symbol_id": node, "cycle_ref": True, "calls": []}
        return {"symbol_id": node, "cycle_ref": False, "calls": children}

    tree = dfs(root_id, 0)
    return {"reachable": visited, "tree": tree}
