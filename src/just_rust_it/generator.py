"""Phase 4: Generates Cargo.toml, preserved Rust module hierarchy, and translated .rs files."""

from __future__ import annotations

import logging
from collections import defaultdict
from pathlib import Path
from typing import Any

from just_rust_it.adapters.base import ModuleGenerationContext
from just_rust_it.adapters.registry import AdapterRegistry
from just_rust_it.analyzer import AnalysisBundle
from just_rust_it.config import MigrationConfig
from just_rust_it.io_utils import atomic_write_json, atomic_write_text, compute_sha256_text
from just_rust_it.llm_client import LocalLLMClient
from just_rust_it.models import (
    DependencyMapping,
    FileMapping,
    GeneratedRustModule,
    SymbolMapping,
    UnresolvedItem,
)
from just_rust_it.planner import MigrationPlan

logger = logging.getLogger("just_rust_it")


class RustGenerator:
    """Phase 4: Synthesizes a structured Rust crate from the MigrationPlan."""

    def __init__(self, config: MigrationConfig, registry: AdapterRegistry) -> None:
        self.config = config
        self.registry = registry
        self.llm = LocalLLMClient(
            config.llm_provider,
            config.llm_model,
            config.llm_endpoint,
            offline=config.offline,
        )

    def generate(self, bundle: AnalysisBundle, plan: MigrationPlan) -> list[GeneratedRustModule]:
        out = self.config.output_dir
        rust_root = out / "rust_project"
        parsed_by_path = {p.file_record.rel_path: p for p in bundle.parsed_files}
        internal_mod_map = {fm.source_path: fm.module_path for fm in plan.file_mappings}

        generated_modules: list[GeneratedRustModule] = []
        all_sym_mappings: list[SymbolMapping] = []
        all_unresolved: list[UnresolvedItem] = list(bundle.risks)
        seen_unres_ids: set[str] = {u.item_id for u in all_unresolved}

        entry_module_paths: list[tuple[str, str]] = []  # (module_path, call_suffix_with_args)
        for fm in plan.file_mappings:
            parsed = parsed_by_path.get(fm.source_path)
            if parsed is None:
                continue
            adapter = self.registry.adapter_for_file(parsed.file_record)
            if adapter is None:
                continue

            ctx = ModuleGenerationContext(
                rust_path=fm.rust_path,
                module_path=fm.module_path,
                preserve_names=self.config.preserve_names,
                preserve_structure=self.config.preserve_structure,
                internal_module_map=internal_mod_map,
                crate_name=plan.crate_name,
                has_main_entry=bool(parsed.entry_points),
            )
            gen_mod = adapter.generate_rust_module(parsed, ctx)
            if fm.rust_path == "src/main.rs":
                gen_mod.rust_code = (
                    "#![allow(dead_code, unused_variables, unused_imports, non_camel_case_types, non_snake_case, non_upper_case_globals, unused_parens, unused_mut)]\n"
                    + gen_mod.rust_code.replace("use crate::", f"use {plan.crate_name}::")
                )

            if self.llm.is_enabled() and gen_mod.is_partial:
                refined = self.llm.refine_rust_function(
                    "\n".join(s.body_source for s in parsed.symbols[:5]),
                    gen_mod.rust_code,
                    f"Module {fm.module_path}",
                )
                if refined and "fn " in refined:
                    gen_mod.rust_code = refined + "\n"

            target_rs = rust_root / fm.rust_path
            atomic_write_text(target_rs, gen_mod.rust_code)
            fm.checksum_rust = compute_sha256_text(gen_mod.rust_code)
            fm.status = "partial" if gen_mod.is_partial else "generated"

            generated_modules.append(gen_mod)
            all_sym_mappings.extend(gen_mod.symbol_mappings)
            for u in gen_mod.unresolved_items:
                if u.item_id not in seen_unres_ids:
                    seen_unres_ids.add(u.item_id)
                    all_unresolved.append(u)

            if parsed.entry_points:
                ep_id = parsed.entry_points[0]
                ep_sym = next((s for s in parsed.symbols if s.symbol_id == ep_id), None)
                if ep_sym is not None and ep_sym.kind == "method" and ep_sym.parent_symbol:
                    owner_name = ep_sym.parent_symbol.split("::")[-1].split("#")[0].split(".")[-1]
                    arg_list = ", ".join("Default::default()" for _ in ep_sym.parameters if not _.is_variadic)
                    entry_module_paths.append((fm.module_path, f"{owner_name}::{ep_sym.name}({arg_list})"))
                else:
                    fn_nm = ep_sym.name if ep_sym and ep_sym.name != "__main__" else "main"
                    arg_list = (
                        ", ".join("Default::default()" for _ in ep_sym.parameters if not _.is_variadic)
                        if ep_sym is not None
                        else ""
                    )
                    entry_module_paths.append((fm.module_path, f"{fn_nm}({arg_list})"))

        # Generate mod.rs tree and lib.rs / main.rs
        self._emit_module_tree(rust_root, plan, entry_module_paths)

        # Generate Cargo.toml
        cargo_toml = self._render_cargo_toml(plan, bundle, bool(entry_module_paths))
        atomic_write_text(rust_root / "Cargo.toml", cargo_toml)

        # Update migration artifacts with final symbol mappings, unresolved items, and manifest
        # Preserve any symbol mappings from symbols not re-emitted by generator
        emitted_ids = {sm.source_symbol_id for sm in all_sym_mappings}
        for sm in plan.symbol_mappings:
            if sm.source_symbol_id not in emitted_ids:
                all_sym_mappings.append(sm)
        all_sym_mappings.sort(key=lambda s: (s.source_file, s.source_qualified_name))

        plan.symbol_mappings = all_sym_mappings
        plan.unresolved_items = sorted(all_unresolved, key=lambda u: (u.file_path, u.line_number, u.item_id))

        status_counts = defaultdict(int)
        for fm in plan.file_mappings:
            status_counts[fm.status] += 1

        plan.manifest["summary"] = {
            "total_files": len(plan.file_mappings),
            "pending": status_counts["pending"],
            "generated": status_counts["generated"],
            "partial": status_counts["partial"],
            "validated": status_counts["validated"],
            "blocked": status_counts["blocked"],
            "total_symbols": len(plan.symbol_mappings),
            "unresolved_items": len(plan.unresolved_items),
        }
        plan.manifest["files"] = [fm.to_dict() for fm in plan.file_mappings]

        atomic_write_json(out / "migration" / "file_mapping.json", [fm.to_dict() for fm in plan.file_mappings])
        atomic_write_json(out / "migration" / "symbol_mapping.json", [sm.to_dict() for sm in plan.symbol_mappings])
        atomic_write_json(out / "migration" / "unresolved_items.json", [u.to_dict() for u in plan.unresolved_items])
        atomic_write_json(out / "migration" / "migration_manifest.json", plan.manifest)

        return generated_modules

    def _emit_module_tree(
        self,
        rust_root: Path,
        plan: MigrationPlan,
        entry_module_paths: list[tuple[str, str]],
    ) -> None:
        """Create mod.rs in every directory and wire root lib.rs (+ main.rs when entry points exist)."""
        # Collect child modules per directory relative to src/
        dir_children: dict[Path, set[str]] = defaultdict(set)
        src_root = rust_root / "src"
        src_root.mkdir(parents=True, exist_ok=True)

        for fm in plan.file_mappings:
            rel_to_src = Path(fm.rust_path).relative_to("src")
            parts = rel_to_src.parts
            if len(parts) == 1:
                stem = rel_to_src.stem
                if stem not in ("lib", "main", "mod"):
                    dir_children[Path(".")].add(stem)
            else:
                # Register top-level dir in root lib.rs and nested dirs in parent mod.rs
                for depth in range(len(parts) - 1):
                    parent_dir = Path(*parts[:depth]) if depth > 0 else Path(".")
                    dir_children[parent_dir].add(parts[depth])
                leaf_dir = Path(*parts[:-1])
                leaf_stem = Path(parts[-1]).stem
                if leaf_stem != "mod":
                    dir_children[leaf_dir].add(leaf_stem)

        # Write mod.rs for every non-root directory
        for d, children in sorted(dir_children.items()):
            if d == Path("."):
                continue
            mod_file = src_root / d / "mod.rs"
            existing_prefix = ""
            if mod_file.exists():
                existing_prefix = mod_file.read_text(encoding="utf-8").rstrip() + "\n\n"
            mod_decls = "\n".join(f"pub mod {c};" for c in sorted(children))
            atomic_write_text(mod_file, f"{existing_prefix}{mod_decls}\n")

        # Write src/lib.rs
        root_mods = sorted(dir_children.get(Path("."), set()))
        lib_lines = [
            f"//! Root library crate `{plan.crate_name}` generated by just-rust-it.",
            "#![allow(dead_code, unused_variables, unused_imports, non_camel_case_types, non_snake_case, non_upper_case_globals, unused_parens, unused_mut)]",
            "",
        ]
        for m in root_mods:
            lib_lines.append(f"pub mod {m};")
        atomic_write_text(src_root / "lib.rs", "\n".join(lib_lines) + "\n")

        # Write src/main.rs if project has entry point(s) and src/main.rs wasn't directly generated
        if entry_module_paths:
            mod_path, call_expr = entry_module_paths[0]
            existing_main = src_root / "main.rs"
            if mod_path == "main" and existing_main.exists():
                # Ensure `fn main()` exists in src/main.rs; if so, keep it intact as binary entry
                main_src = existing_main.read_text(encoding="utf-8")
                if "fn main(" not in main_src:
                    main_src += f"\nfn main() {{\n    // Entry point `{call_expr}`\n}}\n"
                    atomic_write_text(existing_main, main_src)
            else:
                main_body = (
                    "#![allow(dead_code, unused_variables, unused_imports, non_camel_case_types, non_snake_case, non_upper_case_globals, unused_parens, unused_mut)]\n\n"
                    f"fn main() {{\n"
                    f"    // Entry point delegated to `{mod_path}::{call_expr}`\n"
                    f"    {plan.crate_name}::{mod_path}::{call_expr};\n"
                    f"}}\n"
                )
                atomic_write_text(existing_main, main_body)

    def _render_cargo_toml(
        self, plan: MigrationPlan, bundle: AnalysisBundle, has_bin: bool
    ) -> str:
        # Only add external crate dependencies that are directly used in generated code
        # or mapped non-stdlib crates (commenting manual-port ones so Cargo.toml stays valid).
        lines = [
            "[package]",
            f'name = "{plan.crate_name}"',
            'version = "0.1.0"',
            'edition = "2021"',
            f'description = "Migrated from {bundle.snapshot.project_name} via just-rust-it"',
            "",
            "[dependencies]",
        ]
        added_crates: set[str] = set()
        for dm in plan.dependency_mappings:
            if dm.status == "mapped" and dm.rust_crate and dm.rust_crate not in added_crates:
                # Only include crates actually referenced in generated code to keep offline cargo check clean
                if any(dm.rust_crate in Path(self.config.output_dir / "rust_project" / fm.rust_path).read_text(encoding="utf-8") for fm in plan.file_mappings if (self.config.output_dir / "rust_project" / fm.rust_path).exists()):
                    ver = dm.version_hint or "*"
                    lines.append(f'{dm.rust_crate} = "{ver}" # from {dm.source_package}')
                    added_crates.add(dm.rust_crate)
                else:
                    lines.append(f'# {dm.rust_crate} = "{dm.version_hint or "*"}" # mapped from {dm.source_package} (uncomment when wired)')
            elif dm.status == "manual_port_required":
                lines.append(f"# UNRESOLVED dependency: {dm.source_package} ({dm.source_ecosystem}) - {dm.notes}")
        lines.append("")
        return "\n".join(lines)
