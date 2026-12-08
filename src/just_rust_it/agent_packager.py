"""Phase 6: Generates canonical AGENTS.md, tool-specific agent instructions, and README.md."""

from __future__ import annotations

from typing import Any

from just_rust_it.analyzer import AnalysisBundle
from just_rust_it.config import AGENT_FILE_MAP, MigrationConfig
from just_rust_it.io_utils import atomic_write_text
from just_rust_it.models import ValidationResult
from just_rust_it.planner import MigrationPlan


class AgentPackager:
    """Phase 6: Generates AI-agent handoff instructions and top-level README.md."""

    def __init__(self, config: MigrationConfig) -> None:
        self.config = config

    def package(
        self,
        bundle: AnalysisBundle,
        plan: MigrationPlan,
        validation: ValidationResult | None = None,
    ) -> list[str]:
        out = self.config.output_dir
        written: list[str] = []

        if self.config.generate_agent_instructions:
            inst_dir = out / "agent_instructions"
            # Always write canonical AGENTS.md
            agents_md = self._render_canonical_agents_md(bundle, plan, validation)
            atomic_write_text(inst_dir / "AGENTS.md", agents_md)
            written.append("agent_instructions/AGENTS.md")

            for target in self.config.target_agents:
                if target == "agents":
                    continue
                fname = AGENT_FILE_MAP.get(target)
                if not fname:
                    continue
                content = self._render_tool_adapter(target, bundle.snapshot.project_name, plan.crate_name)
                atomic_write_text(inst_dir / fname, content)
                written.append(f"agent_instructions/{fname}")

        readme = self._render_readme(bundle, plan, validation, written)
        atomic_write_text(out / "README.md", readme)
        written.append("README.md")
        return written

    def _render_canonical_agents_md(
        self,
        bundle: AnalysisBundle,
        plan: MigrationPlan,
        validation: ValidationResult | None,
    ) -> str:
        snap = bundle.snapshot
        langs = ", ".join(f"{k} ({v})" for k, v in snap.languages.items()) or "unknown"
        val_status = validation.honest_status if validation else "not_run"
        unresolved_open = [u for u in plan.unresolved_items if not u.resolved]

        lines = [
            f"# AGENTS.md — Canonical Rust Migration Instructions for `{snap.project_name}`",
            "",
            "> **Single Source of Truth**: All AI coding agents (GitHub Copilot, Google Antigravity, Claude Code, OpenAI Codex, Cursor, etc.) MUST follow this document when continuing or completing the migration of this project to Rust.",
            "",
            "## 1. Mandatory Migration Rules (Non-Negotiable)",
            "",
            "1. **Read the complete project analysis before changing any source file**: Inspect `analysis/project_overview.md`, `analysis/file_inventory.json`, `analysis/symbol_index.json`, `analysis/dependency_graph.json`, `analysis/function_call_graph.json`, `analysis/module_map.json`, and `analysis/entry_points.json`.",
            "2. **Read the migration manifest**: Always consult `migration/migration_manifest.json`, `migration/file_mapping.json`, `migration/symbol_mapping.json`, and `migration/unresolved_items.json` before editing.",
            "3. **Preserve all original filenames and directory structures**: Never move, split, merge, or rename files/directories unless recorded in `migration/file_mapping.json` with an explicit Rust constraint reason.",
            "4. **Preserve function names and public interfaces**: Keep original function, method, struct, enum, trait, variable, and constant names and public signatures wherever valid in Rust.",
            "5. **Follow the function call graph**: Consult `analysis/function_call_graph.json` to preserve call relationships, parameter semantics, global state access, and execution flow.",
            "6. **Migrate files in dependency order**: Work strictly bottom-up by `tier` and `migration_order` in `migration/migration_manifest.json` (foundational types and utilities first, higher-level callers and entry points last).",
            "7. **Never silently omit functionality**: Never replace missing logic with silent stubs, dummy return values, or undocumented placeholders.",
            "8. **Avoid unnecessary architectural refactoring**: Preserve the original architecture and module boundaries.",
            "9. **Maintain source-to-Rust symbol traceability**: Keep `migration/symbol_mapping.json` accurate for every symbol.",
            "10. **Compile and validate each migration stage**: Run `cargo check`, `cargo test`, and `just-rust-it validate ./rust_project` after completing each module.",
            "11. **Update migration manifests after completing each file**: Update the file's `status` (`pending` -> `generated` -> `partial` -> `validated`) and `checksum_rust` in `migration/migration_manifest.json` and `migration/file_mapping.json`.",
            "12. **Track unresolved issues explicitly**: Any construct that cannot yet be cleanly ported must remain documented in `migration/unresolved_items.json` until resolved.",
            "13. **Avoid changing the original source project**: Treat the original repository (`original_project/project_snapshot.json` -> `source_root`) as strictly read-only.",
            "14. **Never claim successful migration without validation evidence**: Only report success when `cargo check`, `cargo test`, and `validation/migration_coverage.json` confirm zero errors and zero unresolved items.",
            "",
            "## 2. Project Summary",
            "",
            f"- **Original Project**: `{snap.project_name}` (`{snap.source_root}`)",
            f"- **Target Rust Crate**: `{plan.crate_name}` (`rust_project/`)",
            f"- **Languages**: {langs}",
            f"- **Files**: {len(plan.file_mappings)} source/header/test files",
            f"- **Extracted Symbols**: {len(plan.symbol_mappings)}",
            f"- **Circular Dependencies**: {len(bundle.graphs.circular_dependencies)}",
            f"- **Open Unresolved Items**: {len(unresolved_open)}",
            f"- **Latest Validation Status**: `{val_status}`",
            "",
            "## 3. Dependency-Ordered Implementation Schedule",
            "",
            "Complete or verify files in this exact order:",
            "",
            "| Order | Tier | Status | Source Path | Rust Target |",
            "|---:|---:|---|---|---|",
        ]
        for fm in plan.file_mappings:
            lines.append(
                f"| {fm.migration_order} | {fm.tier} | `{fm.status}` | `{fm.source_path}` | `rust_project/{fm.rust_path}` |"
            )

        lines.extend([
            "",
            "## 4. Open Unresolved Items Queue",
            "",
        ])
        if unresolved_open:
            for u in unresolved_open:
                lines.append(
                    f"- **`{u.item_id}`** (`{u.severity}`): `{u.file_path}:{u.line_number}` — {u.reason}. **Strategy**: {u.suggested_strategy}"
                )
        else:
            lines.append("- None currently open.")

        lines.extend([
            "",
            "## 5. Offline Operation & Safety Rules",
            "",
            "- Operate 100% offline: never upload source code or call cloud APIs.",
            "- Do not introduce `unsafe` blocks without an explicit `// SAFETY:` invariant justification.",
            "- Preserve `Result<T, E>` / `Option<T>` error semantics matching the original program's failure behavior.",
            "",
        ])
        return "\n".join(lines)

    def _render_tool_adapter(self, tool: str, project_name: str, crate_name: str) -> str:
        titles = {
            "claude": ("CLAUDE.md", "Claude Code"),
            "gemini": ("GEMINI.md", "Gemini CLI / Gemini Code Assist"),
            "copilot": ("COPILOT_INSTRUCTIONS.md", "GitHub Copilot (copy or symlink to `.github/copilot-instructions.md` if used standalone)"),
            "codex": ("CODEX_INSTRUCTIONS.md", "OpenAI Codex"),
            "antigravity": ("ANTIGRAVITY_INSTRUCTIONS.md", "Google Antigravity"),
            "cursor": ("CURSOR_INSTRUCTIONS.md", "Cursor (copy to `.cursorrules` or `.cursor/rules/` if used standalone)"),
        }
        _, label = titles.get(tool, (tool.upper(), tool))
        return f"""# {label} Instructions — `{project_name}` -> `{crate_name}`

**Canonical Instructions**: Read and follow [`AGENTS.md`](./AGENTS.md) before modifying any file.

This tool-specific adapter intentionally defers all migration rules, dependency order, naming preservation policies, and validation gates to `agent_instructions/AGENTS.md` to avoid conflicting rule copies.

## Quick Execution Checklist

1. Read `../analysis/project_overview.md`, `../analysis/dependency_graph.json`, and `../analysis/function_call_graph.json`.
2. Read `../migration/migration_manifest.json` and `../migration/unresolved_items.json`.
3. Work strictly in dependency `tier` order inside `../rust_project/`.
4. Keep original file paths, module hierarchy, and symbol names intact; update `../migration/symbol_mapping.json` and `../migration/migration_manifest.json` after each file.
5. Run `cargo check` and `cargo test` inside `../rust_project/` (or `just-rust-it validate ../rust_project`) before claiming any file is `validated`.
"""

    def _render_readme(
        self,
        bundle: AnalysisBundle,
        plan: MigrationPlan,
        validation: ValidationResult | None,
        written_files: list[str],
    ) -> str:
        snap = bundle.snapshot
        val_line = (
            f"`{validation.honest_status}` (symbol coverage: {validation.symbol_coverage_pct}%, cargo available: {validation.cargo_available})"
            if validation
            else "`not_run`"
        )
        return f"""# Rust Migration Package: `{snap.project_name}`

Generated offline by `just-rust-it` (Just Rust It).

## Summary

- **Original Source Root**: `{snap.source_root}` (unmodified; snapshot SHA-256 `{snap.snapshot_sha256}`)
- **Rust Crate**: `rust_project/` (`{plan.crate_name}`)
- **Files Planned**: {len(plan.file_mappings)}
- **Symbols Indexed**: {len(plan.symbol_mappings)}
- **Open Unresolved Items**: {sum(1 for u in plan.unresolved_items if not u.resolved)}
- **Validation Status**: {val_line}

## Directory Structure

- `original_project/project_snapshot.json` — Immutable snapshot and checksums of original source files.
- `analysis/` — Whole-program overview, file inventory, symbol index, call graph, dependency graph, module map, entry points, and risk report.
- `migration/` — Migration plan, manifest, file/symbol/dependency mappings, rules, and unresolved items tracker.
- `rust_project/` — Generated Cargo crate preserving original structure and naming.
- `agent_instructions/` — Canonical `AGENTS.md` and AI-tool instruction adapters (`{', '.join(written_files)}`).
- `validation/` — Compilation report, coverage metrics, test mapping, and behavior equivalence report.

## Next Steps

1. Inspect `analysis/project_overview.md` and `migration/migration_plan.md`.
2. Review any items in `migration/unresolved_items.json`.
3. Hand this directory to any compatible AI coding agent starting with `agent_instructions/AGENTS.md`.
4. Validate changes with:
   ```bash
   just-rust-it validate ./rust_project
   ```
"""
