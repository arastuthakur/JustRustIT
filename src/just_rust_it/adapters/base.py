"""Abstract interfaces and shared helpers for language adapters."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, runtime_checkable

from just_rust_it.models import (
    DependencyMapping,
    GeneratedRustModule,
    ImportRecord,
    MappedType,
    ParsedFileAST,
    SourceFileRecord,
    SymbolMapping,
    UnresolvedItem,
)

RUST_KEYWORDS: frozenset[str] = frozenset({
    "as", "async", "await", "break", "const", "continue", "crate", "dyn",
    "else", "enum", "extern", "false", "fn", "for", "if", "impl", "in",
    "let", "loop", "match", "mod", "move", "mut", "pub", "ref", "return",
    "self", "Self", "static", "struct", "super", "trait", "true", "type",
    "unsafe", "use", "where", "while", "abstract", "become", "box", "do",
    "final", "macro", "override", "priv", "try", "typeof", "unsized",
    "virtual", "yield", "gen",
})


def sanitize_rust_ident(name: str, *, preserve: bool = True) -> tuple[str, bool, str]:
    """Return (rust_ident, preserved_exact, reason) keeping original name if valid."""
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", name)
    if not cleaned:
        return ("_unnamed", False, "Original identifier contained no valid characters")
    if cleaned[0].isdigit():
        return (f"_{cleaned}", False, f"Identifier '{name}' starts with a digit")
    if cleaned in RUST_KEYWORDS:
        return (f"r#{cleaned}", False, f"Identifier '{name}' is a Rust reserved keyword")
    if cleaned != name:
        return (cleaned, False, f"Sanitized non-identifier characters from '{name}'")
    if preserve:
        return (cleaned, True, "")
    return (cleaned, True, "")


@dataclass
class TypeMappingContext:
    """Context passed to adapter.map_type for cross-symbol type resolution."""

    known_types: dict[str, str] = field(default_factory=dict)
    is_return_type: bool = False
    is_parameter: bool = False
    is_nullable: bool = False


@dataclass
class ModuleGenerationContext:
    """Context provided when generating a Rust module for a parsed file."""

    rust_path: str
    module_path: str
    preserve_names: bool = True
    preserve_structure: bool = True
    internal_module_map: dict[str, str] = field(default_factory=dict)
    known_symbols: dict[str, SymbolMapping] = field(default_factory=dict)
    crate_name: str = "migrated_project"
    has_main_entry: bool = False


@runtime_checkable
class LanguageAdapter(Protocol):
    """Plugin interface implemented by every source language adapter."""

    language_id: str
    display_name: str
    file_extensions: tuple[str, ...]
    header_extensions: tuple[str, ...]
    config_filenames: tuple[str, ...]

    def detect_confidence(self, file_path: Path, content: str) -> float: ...
    def parse_file(self, file_record: SourceFileRecord, content: str) -> ParsedFileAST: ...
    def resolve_imports(
        self, parsed: ParsedFileAST, all_files: dict[str, SourceFileRecord]
    ) -> list[ImportRecord]: ...
    def map_type(self, source_type: str, context: TypeMappingContext) -> MappedType: ...
    def map_dependency(self, dep_name: str) -> DependencyMapping | None: ...
    def generate_rust_module(
        self, parsed: ParsedFileAST, ctx: ModuleGenerationContext
    ) -> GeneratedRustModule: ...
    def assess_migration_risks(self, parsed: ParsedFileAST) -> list[UnresolvedItem]: ...


class BaseLanguageAdapter:
    """Shared base implementation providing helper utilities for language plugins."""

    language_id: str = "unknown"
    display_name: str = "Unknown"
    file_extensions: tuple[str, ...] = ()
    header_extensions: tuple[str, ...] = ()
    config_filenames: tuple[str, ...] = ()

    def detect_confidence(self, file_path: Path, content: str) -> float:
        suffix = file_path.suffix.lower()
        if suffix in self.file_extensions or suffix in self.header_extensions:
            return 0.9
        if file_path.name in self.config_filenames:
            return 0.8
        return 0.0

    def map_dependency(self, dep_name: str) -> DependencyMapping | None:
        return None

    def assess_migration_risks(self, parsed: ParsedFileAST) -> list[UnresolvedItem]:
        return []
