"""Configuration models and defaults for just-rust-it."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


DEFAULT_EXCLUDE_DIRS: tuple[str, ...] = (
    ".git",
    ".hg",
    ".svn",
    ".idea",
    ".vscode",
    ".venv",
    "venv",
    "env",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "node_modules",
    "target",
    "build",
    "dist",
    "out",
    "bin",
    "obj",
    ".gradle",
    ".mvn",
    "vendor",
    "migration_output",
)

DEFAULT_EXCLUDE_GLOBS: tuple[str, ...] = (
    "*.pyc",
    "*.pyo",
    "*.pyd",
    "*.so",
    "*.dll",
    "*.dylib",
    "*.exe",
    "*.o",
    "*.obj",
    "*.a",
    "*.lib",
    "*.class",
    "*.jar",
    "*.war",
    "*.wasm",
    "*.min.js",
    "*.min.css",
    "*.lock",
    "*.png",
    "*.jpg",
    "*.jpeg",
    "*.gif",
    "*.ico",
    "*.pdf",
    "*.zip",
    "*.tar",
    "*.gz",
)

SUPPORTED_AGENT_TARGETS: tuple[str, ...] = (
    "agents",
    "claude",
    "gemini",
    "copilot",
    "codex",
    "antigravity",
    "cursor",
)

AGENT_FILE_MAP: dict[str, str] = {
    "agents": "AGENTS.md",
    "claude": "CLAUDE.md",
    "gemini": "GEMINI.md",
    "copilot": "COPILOT_INSTRUCTIONS.md",
    "codex": "CODEX_INSTRUCTIONS.md",
    "antigravity": "ANTIGRAVITY_INSTRUCTIONS.md",
    "cursor": "CURSOR_INSTRUCTIONS.md",
}

DEFAULT_AGENT_TARGETS: tuple[str, ...] = (
    "agents",
    "claude",
    "gemini",
    "copilot",
    "codex",
    "antigravity",
)


@dataclass
class MigrationConfig:
    """Runtime configuration for all migration pipeline phases."""

    source_dir: Path
    output_dir: Path
    offline: bool = True
    preserve_names: bool = True
    preserve_structure: bool = True
    generate_agent_instructions: bool = True
    target_agents: tuple[str, ...] = DEFAULT_AGENT_TARGETS
    validate: bool = True
    incremental: bool = False
    resume: bool = False
    exclude_dirs: tuple[str, ...] = DEFAULT_EXCLUDE_DIRS
    exclude_globs: tuple[str, ...] = DEFAULT_EXCLUDE_GLOBS
    extra_excludes: tuple[str, ...] = ()
    llm_provider: str = "none"  # "none" | "ollama"
    llm_model: str = ""
    llm_endpoint: str = "http://127.0.0.1:11434"
    plugin_dirs: tuple[Path, ...] = ()
    json_logs: bool = False
    verbose: bool = False
    quiet: bool = False

    def __post_init__(self) -> None:
        self.source_dir = Path(self.source_dir).resolve()
        self.output_dir = Path(self.output_dir).resolve()
        self.plugin_dirs = tuple(Path(p).resolve() for p in self.plugin_dirs)
        normalized_agents: list[str] = ["agents"]
        for agent in self.target_agents:
            key = agent.strip().lower()
            if key == "all":
                for k in DEFAULT_AGENT_TARGETS:
                    if k not in normalized_agents:
                        normalized_agents.append(k)
            elif key in SUPPORTED_AGENT_TARGETS and key not in normalized_agents:
                normalized_agents.append(key)
        self.target_agents = tuple(normalized_agents)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_dir": str(self.source_dir),
            "output_dir": str(self.output_dir),
            "offline": self.offline,
            "preserve_names": self.preserve_names,
            "preserve_structure": self.preserve_structure,
            "generate_agent_instructions": self.generate_agent_instructions,
            "target_agents": list(self.target_agents),
            "validate": self.validate,
            "incremental": self.incremental,
            "resume": self.resume,
            "extra_excludes": list(self.extra_excludes),
            "llm_provider": self.llm_provider,
            "llm_model": self.llm_model,
            "llm_endpoint": self.llm_endpoint,
        }
