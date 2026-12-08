"""Phase 3: Topological migration planning, file/symbol/dependency mapping, and manifest creation."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from just_rust_it.adapters.base import sanitize_rust_ident
from just_rust_it.adapters.registry import AdapterRegistry
from just_rust_it.analyzer import AnalysisBundle
from just_rust_it.config import MigrationConfig
from just_rust_it.io_utils import atomic_write_json, atomic_write_text
from just_rust_it.models import (
    DependencyMapping,
    FileMapping,
    ParsedFileAST,
    SymbolMapping,
    UnresolvedItem,
)


@dataclass
class MigrationPlan:
    """Complete Phase 3 migration plan."""

    crate_name: str
    file_mappings: list[FileMapping]
    symbol_mappings: list[SymbolMapping]
    dependency_mappings: list[DependencyMapping]
    unresolved_items: list[UnresolvedItem]
    manifest: dict[str, Any]


class MigrationPlanner:
    """Phase 3: Produces deterministic dependency-ordered migration plan and mappings."""

    def __init__(self, config: MigrationConfig, registry: AdapterRegistry) -> None:
        self.config = config
        self.registry = registry

    def plan(self, bundle: AnalysisBundle) -> MigrationPlan:
        out = self.config.output_dir
        crate_name, _, _ = sanitize_rust_ident(bundle.snapshot.project_name.lower().replace("-", "_"))
        if crate_name.startswith("r#"):
            crate_name = f"migrated_{crate_name[2:]}"

        parsed_by_path = {p.file_record.rel_path: p for p in bundle.parsed_files}
        topo_order = bundle.graphs.topological_file_order

        # Build FileMappings preserving directory structure and file names
        file_mappings: list[FileMapping] = []
        used_rust_paths: set[str] = set()
        for order_idx, rel_path in enumerate(topo_order, start=1):
            parsed = parsed_by_path[rel_path]
            rust_rel, mod_path, preserved, reason = self._map_file_path(
                rel_path, parsed, used_rust_paths
            )
            used_rust_paths.add(rust_rel)
            deps = next(
                (
                    n["depends_on"]
                    for n in bundle.graphs.file_dependency_graph["nodes"]
                    if n["file"] == rel_path
                ),
                [],
            )
            file_mappings.append(FileMapping(
                source_path=rel_path,
                rust_path=rust_rel,
                module_path=mod_path,
                language=parsed.file_record.language,
                preserved_name=preserved,
                rename_reason=reason,
                migration_order=order_idx,
                tier=bundle.graphs.file_tiers.get(rel_path, 0),
                dependencies=deps,
                status="pending",
                checksum_source=parsed.file_record.sha256,
            ))

        file_map_by_src = {fm.source_path: fm for fm in file_mappings}

        # Pre-populate SymbolMappings
        symbol_mappings: list[SymbolMapping] = []
        for rel_path in topo_order:
            parsed = parsed_by_path[rel_path]
            fm = file_map_by_src[rel_path]
            for sym in parsed.symbols:
                r_name, preserved, reason = sanitize_rust_ident(
                    sym.name, preserve=self.config.preserve_names
                )
                rust_kind = self._map_symbol_kind(sym.kind)
                symbol_mappings.append(SymbolMapping(
                    source_symbol_id=sym.symbol_id,
                    source_name=sym.name,
                    source_qualified_name=sym.qualified_name,
                    source_file=rel_path,
                    source_kind=sym.kind,
                    rust_name=r_name,
                    rust_qualified_name=f"{fm.module_path}::{r_name}",
                    rust_file=fm.rust_path,
                    rust_kind=rust_kind,
                    preserved_name=preserved,
                    rename_reason=reason,
                    strategy="direct" if not sym.raw_construct_flags else "adapted",
                    confidence="high" if not sym.raw_construct_flags else "medium",
                ))

        # Build DependencyMappings from manifest deps + external imports
        dep_mappings: list[DependencyMapping] = []
        seen_deps: set[tuple[str, str]] = set()
        for ext_dep in bundle.snapshot.external_dependencies:
            key = (ext_dep.ecosystem, ext_dep.name)
            if key in seen_deps:
                continue
            seen_deps.add(key)
            adapter = self.registry.get(ext_dep.ecosystem)
            mapped = adapter.map_dependency(ext_dep.name) if adapter else None
            if mapped is None:
                mapped = DependencyMapping(
                    source_ecosystem=ext_dep.ecosystem,
                    source_package=ext_dep.name,
                    rust_crate="",
                    status="manual_port_required",
                    notes="No adapter mapping available",
                )
            dep_mappings.append(mapped)

        for parsed in bundle.parsed_files:
            adapter = self.registry.adapter_for_file(parsed.file_record)
            if adapter is None:
                continue
            for imp in parsed.imports:
                if imp.target_file or not imp.external_package:
                    continue
                key = (parsed.file_record.language, imp.external_package)
                if key in seen_deps:
                    continue
                seen_deps.add(key)
                mapped = adapter.map_dependency(imp.external_package)
                if mapped is not None:
                    dep_mappings.append(mapped)

        dep_mappings.sort(key=lambda d: (d.source_ecosystem, d.source_package))
        unresolved_items = list(bundle.risks)

        manifest = {
            "schema_version": "1.0",
            "project_name": bundle.snapshot.project_name,
            "crate_name": crate_name,
            "snapshot_sha256": bundle.snapshot.snapshot_sha256,
            "preserve_names": self.config.preserve_names,
            "preserve_structure": self.config.preserve_structure,
            "circular_dependencies": bundle.graphs.circular_dependencies,
            "summary": {
                "total_files": len(file_mappings),
                "pending": len(file_mappings),
                "generated": 0,
                "partial": 0,
                "validated": 0,
                "blocked": 0,
                "total_symbols": len(symbol_mappings),
                "unresolved_items": len(unresolved_items),
            },
            "files": [fm.to_dict() for fm in file_mappings],
        }

        atomic_write_json(out / "migration" / "file_mapping.json", [fm.to_dict() for fm in file_mappings])
        atomic_write_json(out / "migration" / "symbol_mapping.json", [sm.to_dict() for sm in symbol_mappings])
        atomic_write_json(out / "migration" / "dependency_mapping.json", [dm.to_dict() for dm in dep_mappings])
        atomic_write_json(out / "migration" / "unresolved_items.json", [u.to_dict() for u in unresolved_items])
        atomic_write_json(out / "migration" / "migration_manifest.json", manifest)
        atomic_write_text(out / "migration" / "migration_rules.md", self._render_rules_md())
        atomic_write_text(
            out / "migration" / "migration_plan.md",
            self._render_plan_md(bundle, file_mappings, dep_mappings, unresolved_items),
        )

        return MigrationPlan(
            crate_name=crate_name,
            file_mappings=file_mappings,
            symbol_mappings=symbol_mappings,
            dependency_mappings=dep_mappings,
            unresolved_items=unresolved_items,
            manifest=manifest,
        )

    def _map_file_path(
        self, rel_path: str, parsed: ParsedFileAST, used_paths: set[str]
    ) -> tuple[str, str, bool, str]:
        p = Path(rel_path)
        parts = list(p.parts)
        reasons: list[str] = []
        preserved = True

        # Avoid double `src/src/...` when project puts everything under `src/` unless needed for disambiguation
        if self.config.preserve_structure:
            dir_parts = parts[:-1]
        else:
            dir_parts = []
            if parts[:-1]:
                preserved = False
                reasons.append("Flattened directory structure per --no-preserve-structure")

        sanitized_dirs: list[str] = []
        for d in dir_parts:
            sd, ok, r = sanitize_rust_ident(d, preserve=self.config.preserve_names)
            if sd.startswith("r#"):
                sd = f"{sd[2:]}_mod"
                ok = False
                r = f"Directory '{d}' is a Rust keyword"
            if not ok:
                preserved = False
                if r:
                    reasons.append(r)
            sanitized_dirs.append(sd)

        stem = p.stem
        if parsed.file_record.language == "python" and p.name == "__init__.py":
            rust_stem = "mod"
            preserved = False
            reasons.append("Python package initializer `__init__.py` mapped to Rust `mod.rs`")
        elif stem in ("lib", "mod") and sanitized_dirs:
            rust_stem = f"{stem}_impl"
            preserved = False
            reasons.append(f"Reserved Rust module filename `{stem}` disambiguated to `{rust_stem}`")
        else:
            rust_stem, ok, r = sanitize_rust_ident(stem, preserve=self.config.preserve_names)
            if rust_stem.startswith("r#"):
                rust_stem = f"{rust_stem[2:]}_mod"
                ok = False
            if not ok:
                preserved = False
                if r:
                    reasons.append(r)

        def build_paths(st: str) -> tuple[str, str]:
            sub = (*sanitized_dirs, f"{st}.rs")
            rust_rel = (Path("src") / Path(*sub)).as_posix()
            mod_segs = [*sanitized_dirs]
            if st != "mod":
                mod_segs.append(st)
            mod_path = "::".join(mod_segs) if mod_segs else "crate"
            return rust_rel, mod_path

        rust_rel, mod_path = build_paths(rust_stem)
        if rust_rel in used_paths:
            suffix = parsed.file_record.role if parsed.file_record.role == "header" else parsed.file_record.language
            rust_stem = f"{rust_stem}_{suffix}"
            preserved = False
            reasons.append(f"Disambiguated colliding module path using suffix '_{suffix}'")
            rust_rel, mod_path = build_paths(rust_stem)
            counter = 2
            while rust_rel in used_paths:
                rust_rel, mod_path = build_paths(f"{rust_stem}_{counter}")
                counter += 1

        return rust_rel, mod_path, preserved, "; ".join(reasons)

    def _map_symbol_kind(self, kind: str) -> str:
        mapping = {
            "function": "fn",
            "method": "method",
            "class": "struct",
            "struct": "struct",
            "union": "struct",
            "enum": "enum",
            "interface": "trait",
            "trait": "trait",
            "constant": "const",
            "global_var": "static_or_fn",
            "typedef": "type",
            "macro": "macro_rules",
        }
        return mapping.get(kind, kind)

    def _render_rules_md(self) -> str:
        return """# Rust Migration Rules

1. **Identity Preservation**: Keep original file names, directory hierarchy, module names, type names, function names, method names, and public signatures unless a Rust language restriction prevents it.
2. **Explicit Traceability**: Any unavoidable rename or structural adaptation must be documented in `migration/symbol_mapping.json` and `migration/file_mapping.json` with an explicit reason.
3. **Dependency-Ordered Execution**: Migrate lower-tier foundational files (tier 0) before higher-tier modules that depend on them.
4. **Memory & Thread Safety**: Prefer ownership, borrowing (`&T`, `&mut T`), `Box`, `Arc`, `Result<T, E>`, and `Option<T>`. Do not introduce `unsafe` unless strictly required (e.g. FFI), and document every `unsafe` block with a `// SAFETY:` justification.
5. **Zero Silent Omissions**: Never silently omit behavior or replace logic with silent mocks. Mark unmigrated constructs explicitly as `/* UNRESOLVED: ... */` and track them in `migration/unresolved_items.json`.
6. **Validation Gate**: Every migrated stage must be verified with `cargo check` and `cargo test` before marking a file `validated` in `migration/migration_manifest.json`.
"""

    def _render_plan_md(
        self,
        bundle: AnalysisBundle,
        file_mappings: list[FileMapping],
        dep_mappings: list[DependencyMapping],
        unresolved: list[UnresolvedItem],
    ) -> str:
        lines = [
            f"# Migration Plan: `{bundle.snapshot.project_name}`",
            "",
            f"- **Total Files in Migration Plan**: {len(file_mappings)}",
            f"- **Circular Dependency Groups**: {len(bundle.graphs.circular_dependencies)}",
            f"- **Pre-identified Unresolved Risks**: {len(unresolved)}",
            "",
            "## Dependency-Ordered File Schedule",
            "",
            "| Order | Tier | Source File | Target Rust File | Module Path | Dependencies |",
            "|---:|---:|---|---|---|---|",
        ]
        for fm in file_mappings:
            deps_str = ", ".join(f"`{d}`" for d in fm.dependencies) if fm.dependencies else "-"
            lines.append(
                f"| {fm.migration_order} | {fm.tier} | `{fm.source_path}` | `{fm.rust_path}` | `{fm.module_path}` | {deps_str} |"
            )
        lines.append("")
        lines.append("## External Dependency Strategy")
        lines.append("")
        for dm in dep_mappings:
            crate_disp = f"`{dm.rust_crate}` ({dm.version_hint})" if dm.rust_crate else "_manual port required_"
            lines.append(f"- `{dm.source_package}` ({dm.source_ecosystem}) -> {crate_disp} [{dm.status}]: {dm.notes}")
        lines.append("")
        return "\n".join(lines)
