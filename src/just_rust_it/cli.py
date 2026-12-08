"""Command-line interface for just-rust-it."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from just_rust_it import __version__
from just_rust_it.config import DEFAULT_AGENT_TARGETS, MigrationConfig
from just_rust_it.gui import serve_gui
from just_rust_it.io_utils import read_json
from just_rust_it.logging_utils import close_logging, configure_logging
from just_rust_it.pipeline import MigrationPipeline
from just_rust_it.validator import MigrationValidator


def _add_common_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("-o", "--output", default="./migration_output", help="Output directory (default: ./migration_output)")
    parser.add_argument("--offline", action=argparse.BooleanOptionalAction, default=True, help="Enforce strict offline operation (default: true)")
    parser.add_argument("--preserve-names", action=argparse.BooleanOptionalAction, default=True, help="Preserve original symbol and file names (default: true)")
    parser.add_argument("--preserve-structure", action=argparse.BooleanOptionalAction, default=True, help="Preserve original directory hierarchy (default: true)")
    parser.add_argument("--generate-agent-instructions", action=argparse.BooleanOptionalAction, default=True, help="Generate AI agent instruction files (default: true)")
    parser.add_argument("--agents", default="all", help="Comma-separated agent targets (agents,claude,gemini,copilot,codex,antigravity,cursor or all)")
    parser.add_argument("--validate", action=argparse.BooleanOptionalAction, default=True, help="Run validation after generation (default: true)")
    parser.add_argument("--incremental", action="store_true", help="Reuse cached ASTs for unchanged files")
    parser.add_argument("--resume", action="store_true", help="Resume using existing checkpoint state")
    parser.add_argument("--exclude", action="append", default=[], help="Additional glob pattern to exclude (repeatable)")
    parser.add_argument("--plugin-dir", action="append", default=[], help="Directory containing external LanguageAdapter plugins")
    parser.add_argument("--llm-provider", choices=("none", "ollama"), default="none", help="Optional local LLM provider (default: none)")
    parser.add_argument("--llm-model", default="", help="Local LLM model name (for ollama)")
    parser.add_argument("--llm-endpoint", default="http://127.0.0.1:11434", help="Local loopback LLM endpoint")
    parser.add_argument("--json-logs", action="store_true", help="Emit structured JSON logs")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    parser.add_argument("-q", "--quiet", action="store_true", help="Only show warnings and errors")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="just-rust-it",
        description="Offline whole-program analysis and Rust migration engine.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    for cmd, desc in (
        ("analyze", "Phase 1-2: Discover project, parse ASTs, and build dependency/call graphs"),
        ("plan", "Phase 1-3: Analyze and produce dependency-ordered migration plan and mappings"),
        ("generate", "Phase 1-4: Plan and generate Cargo.toml + preserved Rust source tree"),
        ("agent-package", "Phase 1-3 + 6: Generate canonical AGENTS.md and tool instruction files"),
        ("all", "Run complete Phases 1-6 migration pipeline"),
    ):
        p = sub.add_parser(cmd, help=desc)
        p.add_argument("project_dir", help="Path to the original source project directory")
        _add_common_flags(p)

    p_val = sub.add_parser("validate", help="Phase 5: Validate generated Rust project and report coverage")
    p_val.add_argument("target_dir", help="Path to migration_output/rust_project or migration_output")
    p_val.add_argument("--json-logs", action="store_true")
    p_val.add_argument("-v", "--verbose", action="store_true")
    p_val.add_argument("-q", "--quiet", action="store_true")

    p_stat = sub.add_parser("status", help="Show checkpoint, file migration statuses, and unresolved summary")
    p_stat.add_argument("output_dir", nargs="?", default="./migration_output", help="Path to migration_output")

    p_gui = sub.add_parser("gui", help="Launch offline localhost dashboard for migration artifacts")
    p_gui.add_argument("--output", "-o", default="./migration_output", help="Path to migration_output")
    p_gui.add_argument("--host", default="127.0.0.1", help="Local bind host (default: 127.0.0.1)")
    p_gui.add_argument("--port", type=int, default=8765, help="Port (default: 8765)")
    p_gui.add_argument("--no-browser", action="store_true", help="Do not automatically open browser")

    return parser


def _config_from_args(args: argparse.Namespace) -> MigrationConfig:
    agents = tuple(a.strip() for a in args.agents.split(",") if a.strip()) or DEFAULT_AGENT_TARGETS
    return MigrationConfig(
        source_dir=Path(args.project_dir),
        output_dir=Path(args.output),
        offline=args.offline,
        preserve_names=args.preserve_names,
        preserve_structure=args.preserve_structure,
        generate_agent_instructions=args.generate_agent_instructions,
        target_agents=agents,
        validate=args.validate,
        incremental=args.incremental,
        resume=args.resume,
        extra_excludes=tuple(args.exclude),
        plugin_dirs=tuple(Path(p) for p in args.plugin_dir),
        llm_provider=args.llm_provider,
        llm_model=args.llm_model,
        llm_endpoint=args.llm_endpoint,
        json_logs=args.json_logs,
        verbose=args.verbose,
        quiet=args.quiet,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "gui":
        serve_gui(
            Path(args.output).resolve(),
            host=args.host,
            port=args.port,
            open_browser=not args.no_browser,
        )
        return 0

    if args.command == "status":
        out = Path(args.output_dir).resolve()
        manifest_path = out / "migration" / "migration_manifest.json"
        if not manifest_path.exists():
            print(f"No migration manifest found at {manifest_path}", file=sys.stderr)
            return 1
        manifest = read_json(manifest_path)
        print(json.dumps(manifest.get("summary", {}), indent=2))
        return 0

    if args.command == "validate":
        configure_logging(verbose=args.verbose, quiet=args.quiet, json_logs=args.json_logs)
        res = MigrationValidator().validate(Path(args.target_dir))
        print(f"Validation status: {res.honest_status}")
        print(f"Cargo available: {res.cargo_available} ({res.rustc_version})")
        print(f"Symbol coverage: {res.mapped_symbols}/{res.total_source_symbols} ({res.symbol_coverage_pct}%)")
        print(f"Unresolved items: {res.unresolved_count}")
        return 0 if res.honest_status in ("passed", "partial", "not_compiled") else 1

    cfg = _config_from_args(args)
    configure_logging(
        verbose=cfg.verbose,
        quiet=cfg.quiet,
        json_logs=cfg.json_logs,
        log_file=cfg.output_dir / "just_rust_it.log.jsonl",
    )
    try:
        pipeline = MigrationPipeline(cfg)

        if args.command == "analyze":
            snap, bundle = pipeline.run_analyze()
            print(f"Analyzed {snap.total_files} files ({len(bundle.parsed_files)} source/header) -> {cfg.output_dir}")
            return 0

        if args.command == "plan":
            bundle, plan = pipeline.run_plan()
            print(f"Planned {len(plan.file_mappings)} files -> {cfg.output_dir / 'migration'}")
            return 0

        if args.command == "generate":
            bundle, plan = pipeline.run_generate()
            print(f"Generated Rust crate `{plan.crate_name}` -> {cfg.output_dir / 'rust_project'}")
            return 0

        if args.command == "agent-package":
            outputs = pipeline.run_agent_package()
            print(f"Generated agent instructions ({len(outputs.agent_files or [])} files) -> {cfg.output_dir}")
            return 0

        if args.command == "all":
            outputs = pipeline.run_all()
            val_stat = outputs.validation.honest_status if outputs.validation else "skipped"
            print(
                f"Migration complete -> {cfg.output_dir} | crate: {outputs.plan.crate_name if outputs.plan else ''} | validation: {val_stat}"
            )
            return 0

        return 1
    finally:
        close_logging()


if __name__ == "__main__":
    raise SystemExit(main())
