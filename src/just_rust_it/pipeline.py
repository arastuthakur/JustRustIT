"""End-to-end pipeline orchestrator coordinating Phases 1 through 6."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from just_rust_it.adapters.registry import AdapterRegistry, create_default_registry
from just_rust_it.agent_packager import AgentPackager
from just_rust_it.analyzer import AnalysisBundle, StaticAnalyzer
from just_rust_it.checkpoint import CheckpointState, load_checkpoint, save_checkpoint
from just_rust_it.config import MigrationConfig
from just_rust_it.discovery import ProjectDiscoverer
from just_rust_it.generator import RustGenerator
from just_rust_it.models import ProjectSnapshot, ValidationResult
from just_rust_it.planner import MigrationPlan, MigrationPlanner
from just_rust_it.validator import MigrationValidator

logger = logging.getLogger("just_rust_it")


@dataclass
class PipelineOutputs:
    snapshot: ProjectSnapshot
    analysis: AnalysisBundle
    plan: MigrationPlan | None = None
    validation: ValidationResult | None = None
    agent_files: list[str] | None = None


class MigrationPipeline:
    """Coordinates discovery, static analysis, planning, generation, validation, and handoff."""

    def __init__(self, config: MigrationConfig) -> None:
        self.config = config
        self.registry: AdapterRegistry = create_default_registry(config.plugin_dirs)
        self.checkpoint: CheckpointState = load_checkpoint(config.output_dir)

    def run_analyze(self) -> tuple[ProjectSnapshot, AnalysisBundle]:
        logger.info("Phase 1: Project Discovery on %s", self.config.source_dir)
        discoverer = ProjectDiscoverer(self.config, self.registry)
        snapshot = discoverer.discover()
        self.checkpoint.source_root = str(self.config.source_dir)
        if "discover" not in self.checkpoint.completed_phases:
            self.checkpoint.completed_phases.append("discover")

        logger.info("Phase 2: Static Analysis & Graph Construction")
        analyzer = StaticAnalyzer(self.config, self.registry)
        analysis = analyzer.analyze(snapshot, self.checkpoint)

        for f in snapshot.files:
            self.checkpoint.file_checksums[f.rel_path] = f.sha256
        if "analyze" not in self.checkpoint.completed_phases:
            self.checkpoint.completed_phases.append("analyze")
        save_checkpoint(self.config.output_dir, self.checkpoint)
        return snapshot, analysis

    def run_plan(self) -> tuple[AnalysisBundle, MigrationPlan]:
        _, analysis = self.run_analyze()
        logger.info("Phase 3: Migration Planning")
        planner = MigrationPlanner(self.config, self.registry)
        plan = planner.plan(analysis)
        if "plan" not in self.checkpoint.completed_phases:
            self.checkpoint.completed_phases.append("plan")
        save_checkpoint(self.config.output_dir, self.checkpoint)
        return analysis, plan

    def run_generate(self) -> tuple[AnalysisBundle, MigrationPlan]:
        analysis, plan = self.run_plan()
        logger.info("Phase 4: Rust Code & Crate Generation")
        generator = RustGenerator(self.config, self.registry)
        modules = generator.generate(analysis, plan)
        for m in modules:
            self.checkpoint.generated_files[m.rust_path] = m.source_path
        if "generate" not in self.checkpoint.completed_phases:
            self.checkpoint.completed_phases.append("generate")
        save_checkpoint(self.config.output_dir, self.checkpoint)
        return analysis, plan

    def run_validate(self, target_dir: Path | None = None) -> ValidationResult:
        logger.info("Phase 5: Validation")
        validator = MigrationValidator()
        res = validator.validate(target_dir or self.config.output_dir)
        if "validate" not in self.checkpoint.completed_phases:
            self.checkpoint.completed_phases.append("validate")
        save_checkpoint(self.config.output_dir, self.checkpoint)
        return res

    def run_agent_package(self) -> PipelineOutputs:
        analysis, plan = self.run_plan()
        logger.info("Phase 6: AI Agent Instruction Packaging")
        packager = AgentPackager(self.config)
        agent_files = packager.package(analysis, plan, validation=None)
        if "agent_package" not in self.checkpoint.completed_phases:
            self.checkpoint.completed_phases.append("agent_package")
        save_checkpoint(self.config.output_dir, self.checkpoint)
        return PipelineOutputs(
            snapshot=analysis.snapshot,
            analysis=analysis,
            plan=plan,
            agent_files=agent_files,
        )

    def run_all(self) -> PipelineOutputs:
        analysis, plan = self.run_generate()
        validation: ValidationResult | None = None
        if self.config.validate:
            validation = self.run_validate(self.config.output_dir / "rust_project")
        logger.info("Phase 6: AI Agent Instruction Packaging")
        packager = AgentPackager(self.config)
        agent_files = packager.package(analysis, plan, validation=validation)
        if "agent_package" not in self.checkpoint.completed_phases:
            self.checkpoint.completed_phases.append("agent_package")
        save_checkpoint(self.config.output_dir, self.checkpoint)
        return PipelineOutputs(
            snapshot=analysis.snapshot,
            analysis=analysis,
            plan=plan,
            validation=validation,
            agent_files=agent_files,
        )
