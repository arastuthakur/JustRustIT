"""Phase 2: Static analysis orchestrator generating symbol index, graphs, and reports."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from just_rust_it.adapters.registry import AdapterRegistry
from just_rust_it.checkpoint import CheckpointState
from just_rust_it.config import MigrationConfig
from just_rust_it.graph import GraphAnalysisResult, build_graphs
from just_rust_it.io_utils import atomic_write_json, atomic_write_text, read_json, read_text_safe
from just_rust_it.models import ParsedFileAST, ProjectSnapshot, UnresolvedItem

logger = logging.getLogger("just_rust_it")


@dataclass
class AnalysisBundle:
    """Complete Phase 2 output consumed by planning, generation, and packaging."""

    snapshot: ProjectSnapshot
    parsed_files: list[ParsedFileAST]
    graphs: GraphAnalysisResult
    risks: list[UnresolvedItem]


class StaticAnalyzer:
    """Phase 2: Runs language adapters across discovered files and builds whole-program graphs."""

    def __init__(self, config: MigrationConfig, registry: AdapterRegistry) -> None:
        self.config = config
        self.registry = registry

    def analyze(
        self,
        snapshot: ProjectSnapshot,
        checkpoint: CheckpointState | None = None,
    ) -> AnalysisBundle:
        out = self.config.output_dir
        cache_dir = out / ".cache_asts"
        all_files_map = {f.rel_path: f for f in snapshot.files}

        parsed_files: list[ParsedFileAST] = []
        for f_rec in snapshot.files:
            if f_rec.role not in ("source", "header", "test"):
                continue
            adapter = self.registry.adapter_for_file(f_rec)
            if adapter is None:
                continue

            cache_path = cache_dir / (f_rec.rel_path.replace("/", "__") + ".json")
            if (
                self.config.incremental
                and checkpoint is not None
                and checkpoint.file_checksums.get(f_rec.rel_path) == f_rec.sha256
                and cache_path.exists()
            ):
                logger.debug("Incremental cache hit for %s", f_rec.rel_path)
                parsed = ParsedFileAST.from_dict(read_json(cache_path))
            else:
                text, _ = read_text_safe(Path(f_rec.abs_path))
                parsed = adapter.parse_file(f_rec, text)
                parsed.imports = adapter.resolve_imports(parsed, all_files_map)
                atomic_write_json(cache_path, parsed.to_dict())

            parsed_files.append(parsed)

        graphs = build_graphs(parsed_files)

        # Assess risks across all parsed files
        risks: list[UnresolvedItem] = []
        for parsed in parsed_files:
            adapter = self.registry.adapter_for_file(parsed.file_record)
            if adapter is not None:
                risks.extend(adapter.assess_migration_risks(parsed))

        # Write analysis artifacts atomically
        all_symbols = [s.to_dict() for p in parsed_files for s in p.symbols]
        atomic_write_json(
            out / "analysis" / "symbol_index.json",
            {
                "total_symbols": len(all_symbols),
                "symbols": all_symbols,
            },
        )
        atomic_write_json(
            out / "analysis" / "dependency_graph.json",
            {
                "file_dependency_graph": graphs.file_dependency_graph,
                "module_dependency_graph": graphs.module_dependency_graph,
            },
        )
        atomic_write_json(out / "analysis" / "function_call_graph.json", graphs.function_call_graph)
        atomic_write_json(out / "analysis" / "module_map.json", graphs.module_map)
        atomic_write_json(out / "analysis" / "entry_points.json", graphs.entry_points)
        atomic_write_text(
            out / "analysis" / "migration_risks.md",
            self._render_risks_md(snapshot, graphs, risks),
        )
        atomic_write_text(
            out / "analysis" / "project_overview.md",
            self._render_overview_md(snapshot, parsed_files, graphs, risks),
        )

        return AnalysisBundle(
            snapshot=snapshot,
            parsed_files=parsed_files,
            graphs=graphs,
            risks=risks,
        )

    def _render_overview_md(
        self,
        snapshot: ProjectSnapshot,
        parsed_files: list[ParsedFileAST],
        graphs: GraphAnalysisResult,
        risks: list[UnresolvedItem],
    ) -> str:
        total_syms = sum(len(p.symbols) for p in parsed_files)
        langs = ", ".join(f"{k} ({v} files)" for k, v in snapshot.languages.items()) or "none"
        lines = [
            f"# Project Overview: `{snapshot.project_name}`",
            "",
            f"- **Source Root**: `{snapshot.source_root}`",
            f"- **Snapshot SHA-256**: `{snapshot.snapshot_sha256}`",
            f"- **Languages**: {langs}",
            f"- **Total Discovered Files**: {snapshot.total_files} ({snapshot.total_lines} lines)",
            f"- **Analyzed Source/Header/Test Files**: {len(parsed_files)}",
            f"- **Extracted Symbols**: {total_syms}",
            f"- **Entry Points**: {graphs.entry_points['count']}",
            f"- **Circular Dependencies Detected**: {len(graphs.circular_dependencies)}",
            f"- **Identified Migration Risks**: {len(risks)}",
            "",
            "## Topological Migration Order (Foundational -> High-Level)",
            "",
        ]
        for idx, fpath in enumerate(graphs.topological_file_order, start=1):
            tier = graphs.file_tiers.get(fpath, 0)
            lines.append(f"{idx}. `{fpath}` (tier {tier})")
        lines.append("")
        if snapshot.external_dependencies:
            lines.append("## External Dependencies")
            lines.append("")
            for dep in snapshot.external_dependencies:
                lines.append(f"- `{dep.name}` ({dep.ecosystem}) {dep.version_spec} — from `{dep.source_file}`")
            lines.append("")
        return "\n".join(lines)

    def _render_risks_md(
        self,
        snapshot: ProjectSnapshot,
        graphs: GraphAnalysisResult,
        risks: list[UnresolvedItem],
    ) -> str:
        lines = [
            f"# Migration Risks: `{snapshot.project_name}`",
            "",
            f"Total identified risks: **{len(risks)}**",
            f"Circular file dependency groups: **{len(graphs.circular_dependencies)}**",
            "",
        ]
        if graphs.circular_dependencies:
            lines.append("## Circular Dependencies")
            lines.append("")
            for cyc in graphs.circular_dependencies:
                lines.append(f"- Cycle: {' <-> '.join(f'`{c}`' for c in cyc)}")
            lines.append("")
        if risks:
            lines.append("## Language & Construct Risks")
            lines.append("")
            for r in risks:
                lines.append(
                    f"- **[{r.severity.upper()}]** `{r.file_path}:{r.line_number}` (`{r.category}`): {r.reason}. Strategy: {r.suggested_strategy}"
                )
            lines.append("")
        return "\n".join(lines)
