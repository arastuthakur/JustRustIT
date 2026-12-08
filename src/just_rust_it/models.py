"""Strongly typed core data models for just-rust-it."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class SourceFileRecord:
    """Metadata for a discovered file in the original project."""

    rel_path: str
    abs_path: str
    language: str
    role: str  # source | header | config | build | test | doc | unknown
    size_bytes: int
    sha256: str
    line_count: int
    encoding: str = "utf-8"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SourceFileRecord:
        return cls(**data)


@dataclass
class ExternalDependency:
    """An external dependency discovered via manifests or imports."""

    name: str
    ecosystem: str
    version_spec: str = ""
    source_file: str = ""
    is_dev: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ExternalDependency:
        return cls(**data)


@dataclass
class ProjectSnapshot:
    """Immutable snapshot of the source project prior to migration."""

    schema_version: str
    source_root: str
    project_name: str
    created_utc: str
    languages: dict[str, int]
    total_files: int
    total_lines: int
    files: list[SourceFileRecord]
    build_files: list[str]
    config_files: list[str]
    external_dependencies: list[ExternalDependency]
    snapshot_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "source_root": self.source_root,
            "project_name": self.project_name,
            "created_utc": self.created_utc,
            "languages": self.languages,
            "total_files": self.total_files,
            "total_lines": self.total_lines,
            "files": [f.to_dict() for f in self.files],
            "build_files": self.build_files,
            "config_files": self.config_files,
            "external_dependencies": [d.to_dict() for d in self.external_dependencies],
            "snapshot_sha256": self.snapshot_sha256,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProjectSnapshot:
        return cls(
            schema_version=data["schema_version"],
            source_root=data["source_root"],
            project_name=data["project_name"],
            created_utc=data["created_utc"],
            languages=data["languages"],
            total_files=data["total_files"],
            total_lines=data["total_lines"],
            files=[SourceFileRecord.from_dict(f) for f in data.get("files", [])],
            build_files=data.get("build_files", []),
            config_files=data.get("config_files", []),
            external_dependencies=[
                ExternalDependency.from_dict(d)
                for d in data.get("external_dependencies", [])
            ],
            snapshot_sha256=data["snapshot_sha256"],
        )


@dataclass
class ParameterSpec:
    """Parameter metadata for a function or method."""

    name: str
    type_annotation: str = ""
    default_value: str = ""
    is_mutable: bool = False
    is_pointer: bool = False
    is_reference: bool = False
    is_variadic: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ParameterSpec:
        return cls(**data)


@dataclass
class FieldSpec:
    """Field or member attribute of a struct, class, union, or enum variant."""

    name: str
    type_annotation: str = ""
    visibility: str = "public"
    default_value: str = ""
    is_static: bool = False
    is_const: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FieldSpec:
        return cls(**data)


@dataclass
class SymbolRecord:
    """Whole-program symbol declaration record."""

    symbol_id: str
    name: str
    qualified_name: str
    kind: str  # function | method | struct | class | enum | interface | trait | constant | global_var | macro | typedef | union | namespace
    language: str
    file_path: str
    start_line: int
    end_line: int
    visibility: str = "public"
    signature: str = ""
    parameters: list[ParameterSpec] = field(default_factory=list)
    return_type: str = ""
    fields: list[FieldSpec] = field(default_factory=list)
    bases: list[str] = field(default_factory=list)
    modifiers: list[str] = field(default_factory=list)
    annotations: list[str] = field(default_factory=list)
    docstring: str = ""
    body_source: str = ""
    calls: list[str] = field(default_factory=list)
    type_refs: list[str] = field(default_factory=list)
    global_reads: list[str] = field(default_factory=list)
    global_writes: list[str] = field(default_factory=list)
    external_apis: list[str] = field(default_factory=list)
    is_entry_point: bool = False
    is_async: bool = False
    parent_symbol: str = ""
    raw_construct_flags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SymbolRecord:
        d = dict(data)
        d["parameters"] = [ParameterSpec.from_dict(p) for p in d.get("parameters", [])]
        d["fields"] = [FieldSpec.from_dict(f) for f in d.get("fields", [])]
        return cls(**d)


@dataclass
class ImportRecord:
    """Resolved or external import/include relationship."""

    source_file: str
    raw_import: str
    target_file: str = ""  # empty if external or unresolved
    external_package: str = ""
    imported_symbols: list[str] = field(default_factory=list)
    is_stdlib: bool = False
    is_relative: bool = False
    line_number: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ImportRecord:
        return cls(**data)


@dataclass
class ParsedFileAST:
    """Normalized AST summary produced by a LanguageAdapter."""

    file_record: SourceFileRecord
    module_name: str
    package_name: str = ""
    imports: list[ImportRecord] = field(default_factory=list)
    symbols: list[SymbolRecord] = field(default_factory=list)
    entry_points: list[str] = field(default_factory=list)
    parse_warnings: list[str] = field(default_factory=list)
    parser_backend: str = "native"
    raw_metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "file_record": self.file_record.to_dict(),
            "module_name": self.module_name,
            "package_name": self.package_name,
            "imports": [i.to_dict() for i in self.imports],
            "symbols": [s.to_dict() for s in self.symbols],
            "entry_points": self.entry_points,
            "parse_warnings": self.parse_warnings,
            "parser_backend": self.parser_backend,
            "raw_metadata": self.raw_metadata,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ParsedFileAST:
        return cls(
            file_record=SourceFileRecord.from_dict(data["file_record"]),
            module_name=data["module_name"],
            package_name=data.get("package_name", ""),
            imports=[ImportRecord.from_dict(i) for i in data.get("imports", [])],
            symbols=[SymbolRecord.from_dict(s) for s in data.get("symbols", [])],
            entry_points=data.get("entry_points", []),
            parse_warnings=data.get("parse_warnings", []),
            parser_backend=data.get("parser_backend", "native"),
            raw_metadata=data.get("raw_metadata", {}),
        )


@dataclass
class FileMapping:
    """Maps a source file to its preserved Rust module path and status."""

    source_path: str
    rust_path: str
    module_path: str
    language: str
    preserved_name: bool
    rename_reason: str = ""
    migration_order: int = 0
    tier: int = 0
    dependencies: list[str] = field(default_factory=list)
    status: str = "pending"  # pending | generated | partial | validated | blocked
    checksum_source: str = ""
    checksum_rust: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FileMapping:
        return cls(**data)


@dataclass
class SymbolMapping:
    """Explicit traceability mapping between original symbol and Rust symbol."""

    source_symbol_id: str
    source_name: str
    source_qualified_name: str
    source_file: str
    source_kind: str
    rust_name: str
    rust_qualified_name: str
    rust_file: str
    rust_kind: str
    preserved_name: bool
    rename_reason: str = ""
    strategy: str = "direct"  # direct | adapted | wrapped | unresolved
    confidence: str = "high"  # high | medium | low

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SymbolMapping:
        return cls(**data)


@dataclass
class DependencyMapping:
    """Maps an external source dependency to a Rust crate or stdlib equivalent."""

    source_ecosystem: str
    source_package: str
    rust_crate: str
    version_hint: str = ""
    status: str = "mapped"  # mapped | stdlib_equivalent | manual_port_required
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DependencyMapping:
        return cls(**data)


@dataclass
class UnresolvedItem:
    """Explicit record of a construct that could not be safely auto-translated."""

    item_id: str
    file_path: str
    symbol_id: str
    category: str
    severity: str  # high | medium | low
    source_construct: str
    reason: str
    suggested_strategy: str
    rust_location: str = ""
    line_number: int = 0
    resolved: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> UnresolvedItem:
        return cls(**data)


@dataclass
class MappedType:
    """Result of translating a source type annotation to Rust."""

    rust_type: str
    needs_import: list[str] = field(default_factory=list)
    is_exact: bool = True
    notes: str = ""


@dataclass
class GeneratedRustModule:
    """Generated Rust source code and metadata for one source file."""

    source_path: str
    rust_path: str
    module_path: str
    rust_code: str
    symbol_mappings: list[SymbolMapping] = field(default_factory=list)
    unresolved_items: list[UnresolvedItem] = field(default_factory=list)
    required_crates: list[DependencyMapping] = field(default_factory=list)
    has_unsafe: bool = False
    unsafe_justifications: list[str] = field(default_factory=list)
    is_partial: bool = False


@dataclass
class ValidationResult:
    """Outcome of Phase 5 validation."""

    honest_status: str  # passed | partial | failed | not_compiled
    cargo_available: bool
    rustc_version: str
    cargo_check_passed: bool | None
    cargo_test_passed: bool | None
    static_checks_passed: bool
    total_source_symbols: int
    mapped_symbols: int
    generated_rust_symbols: int
    unresolved_count: int
    symbol_coverage_pct: float
    file_coverage_pct: float
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    cargo_check_output: str = ""
    cargo_test_output: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
