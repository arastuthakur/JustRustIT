# Just Rust It (`just-rust-it`): Technical Architecture & Design Specification

## 1. Technical Architecture

`just-rust-it` is a fully offline, deterministic, plugin-extensible whole-program analysis and Rust migration preparation engine. It operates without cloud APIs or external network access, combining language-specific lexing/AST parsing, whole-program symbol resolution, topological dependency ordering, rule-based semantic Rust code generation, optional local-loopback LLM assistance (e.g., Ollama), static/cargo validation, and AI-agent handoff packaging.

### Architectural Principles

1. **Offline-First & Deterministic**: Every phase executes locally with zero external network calls. Given identical inputs and configuration, outputs are deterministic (sorted collections, canonical JSON formatting, reproducible SHA-256 snapshots).
2. **Non-Destructive & Atomic**: The original source directory is strictly read-only. All outputs are written to a separate target directory (`migration_output/`) using atomic temp-file writes and rename semantics where possible.
3. **Identity-Preserving**: Original directory layouts, file stems, module hierarchies, type names, function/method names, variable/constant names, public interfaces, and call structures are preserved wherever valid in Rust. Necessary adaptations (e.g., Rust keywords, `PascalCase` type norms, `snake_case` module file names) are explicitly recorded in `symbol_mapping.json` and `file_mapping.json` with reasons.
4. **Honest & Verifiable**: Unsupported or ambiguous constructs are never silently dropped or mocked. They are emitted as explicit `/* UNRESOLVED: ... */` markers (or `todo!` / compile-guarded stubs only when structurally required, clearly flagged) and cataloged in `unresolved_items.json` with a concrete migration strategy. Validation never reports success if compilation fails, `cargo` is unavailable, or unresolved items remain.
5. **Plugin-Based Language Extensibility**: Language support is isolated behind a strongly typed `LanguageAdapter` interface and discovered via `AdapterRegistry`, enabling new languages without changing the core engine.

---

## 2. Component Diagram

```
+-----------------------------------------------------------------------------------+
|                               User / AI Coding Agent                              |
|        CLI (`just-rust-it <cmd>`)     |     Local Offline Web GUI (`gui`)         |
+---------------------------------------+-------------------------------------------+
                                        |
                                        v
+-----------------------------------------------------------------------------------+
|                           Migration Pipeline Orchestrator                         |
|  - Checkpoint & Incremental State Manager (.just_rust_it_state.json)              |
|  - Strict Offline Guard (blocks non-loopback network endpoints)                   |
|  - Atomic Artifact Writer & Structured Logger                                     |
+--+------------+--------------+--------------+--------------+---------------+------+
   |            |              |              |              |               |
   v            v              v              v              v               v
+--------+ +----------+ +-------------+ +-----------+ +-------------+ +------------+
|Phase 1 | | Phase 2  | |  Phase 3    | |  Phase 4  | |   Phase 5   | |  Phase 6   |
|Project | | Static   | | Migration   | |   Rust    | | Validation  | |   Agent    |
|Discov. | | Analysis | |  Planning   | | Generator | |   Engine    | |  Packager  |
+---+----+ +----+-----+ +------+------+ +-----+-----+ +------+------+ +-----+------+
    |           |              |              |              |              |
    |           v              |              v              |              |
    |   +---------------+      |      +---------------+      |              |
    |   |AdapterRegistry|      |      | Optional Local|      |              |
    |   +-------+-------+      |      | LLM (Loopback |      |              |
    |           |              |      | Ollama only)  |      |              |
    |   +-------+-------------------------+           |      |              |
    |   |  Language Adapters (Plugins)    |           |      |              |
    |   |  - PythonAdapter (stdlib ast)   |           |      |              |
    |   |  - CAdapter (lexer + AST)       |           |      |              |
    |   |  - CppAdapter (lexer + AST)     |           |      |              |
    |   |  - JavaAdapter (lexer + AST)    |           |      |              |
    |   |  - GoAdapter (lexer + AST)      |           |      |              |
    |   +---------------------------------+           |      |              |
    v                                                 v      v              v
+-----------------------------------------------------------------------------------+
|                         Generated Output (`migration_output/`)                    |
|  original_project/ | analysis/ | migration/ | rust_project/ | validation/ |       |
|  agent_instructions/ (AGENTS.md, CLAUDE.md, GEMINI.md, COPILOT_INSTRUCTIONS.md,   |
|                       CODEX_INSTRUCTIONS.md, ANTIGRAVITY_INSTRUCTIONS.md)         |
+-----------------------------------------------------------------------------------+
```

---

## 3. Data Models

All core data structures are strongly typed Python `@dataclass` models with deterministic JSON serialization (`to_dict()` / `from_dict()`):

- **`MigrationConfig`**: Run configuration (`source_dir`, `output_dir`, `offline`, `preserve_names`, `preserve_structure`, `generate_agent_instructions`, `target_agents`, `validate`, `exclude_patterns`, `incremental`, `llm_provider`, `llm_model`, `llm_endpoint`).
- **`SourceFileRecord`**: File path (relative POSIX), absolute path, language, role (`source`, `header`, `config`, `build`, `test`, `doc`), size, SHA-256 checksum, line count, detected encoding.
- **`ProjectSnapshot`**: Timestamp, source root, file list, per-file SHA-256 hashes, detected languages, build/config manifests (`original_project/project_snapshot.json`).
- **`SymbolRecord`**: Unique `symbol_id` (`<rel_path>::<qualified_name>#<kind>`), `name`, `qualified_name`, `kind` (`function`, `method`, `struct`, `class`, `enum`, `interface`, `trait`, `constant`, `global_var`, `macro`, `typedef`, `namespace`, `module`), `language`, `file_path`, `start_line`, `end_line`, `visibility`, `signature`, `parameters` (`list[ParameterSpec]`), `return_type`, `fields` (`list[FieldSpec]`), `bases`, `modifiers`, `annotations`, `docstring`, `body_summary`, `body_source`, `calls` (`list[str]`), `type_refs` (`list[str]`), `global_reads`, `global_writes`, `external_apis`, `is_entry_point`, `is_async`, `is_unsafe_source`, `raw_construct_flags`.
- **`ImportRecord`**: Source file, raw import/include string, resolved local file (if internal), external package name (if external), imported symbols, is_system/is_stdlib flag.
- **`DependencyGraph` / `CallGraph` / `ModuleMap`**:
  - Nodes and directed edges with edge metadata (`import`, `include`, `call`, `type_ref`, `global_access`).
  - Strongly Connected Components (SCCs) for cycle detection and topological strata (`tiers`) for bottom-up migration ordering.
- **`FileMapping`**: `source_path`, `rust_path`, `module_path`, `preserved_name`, `rename_reason`, `status` (`pending`, `generated`, `partial`, `validated`, `blocked`), `migration_order`, `dependencies`.
- **`SymbolMapping`**: `source_symbol_id`, `source_name`, `rust_name`, `rust_qualified_name`, `rust_file`, `rust_kind`, `preserved_name`, `rename_reason`, `strategy` (`direct`, `adapted`, `wrapped`, `unresolved`), `confidence`.
- **`DependencyMapping`**: `source_ecosystem`, `source_package`, `rust_crate`, `version_hint`, `status` (`mapped`, `stdlib_equivalent`, `manual_port_required`), `notes`.
- **`UnresolvedItem`**: `item_id`, `file_path`, `symbol_id`, `category`, `severity` (`high`, `medium`, `low`), `source_construct`, `reason`, `suggested_strategy`, `rust_location`.
- **`MigrationManifest`**: Master state machine tracking project metadata, topological file order, per-file status, symbol counts, unresolved item count, and checkpoints (`migration/migration_manifest.json`).
- **`ValidationReport`**: Toolchain availability (`cargo`, `rustc`), `cargo check` result, `cargo test` result, static Rust syntax/structure checks, symbol/interface coverage metrics, behavior equivalence checks, and overall pass/fail verdict (`honest_status`: `passed`, `partial`, `failed`, `not_compiled`).

---

## 4. Language Adapter Interfaces

Defined in `just_rust_it/adapters/base.py`:

```python
class LanguageAdapter(Protocol):
    language_id: str
    display_name: str
    file_extensions: tuple[str, ...]
    header_extensions: tuple[str, ...]
    config_filenames: tuple[str, ...]

    def detect_confidence(self, file_path: Path, content: str) -> float: ...
    def parse_file(self, file_record: SourceFileRecord, content: str) -> ParsedFileAST: ...
    def resolve_imports(self, parsed: ParsedFileAST, all_files: dict[str, SourceFileRecord]) -> list[ImportRecord]: ...
    def map_type(self, source_type: str, context: TypeMappingContext) -> MappedType: ...
    def map_dependency(self, dep_name: str) -> DependencyMapping | None: ...
    def generate_rust_module(self, parsed: ParsedFileAST, plan_ctx: ModuleGenerationContext) -> GeneratedRustModule: ...
    def assess_migration_risks(self, parsed: ParsedFileAST) -> list[UnresolvedItem]: ...
```

### Priority Language Adapters

1. **`PythonAdapter`** (`python`): Uses Python stdlib `ast` for exact CST/AST extraction of modules, classes, dataclasses, enums, functions, async defs, type hints, decorators, imports, globals, calls, and exceptions. Translates typed functions, dataclasses/classes, enums, control flow, and `try/except` -> `Result` / `Option`, flagging dynamic reflection (`eval`, `exec`, `getattr`, monkey-patching, untyped metaprogramming) as explicit unresolved items.
2. **`CAdapter`** (`c`): Uses a dedicated C Lexer + Preprocessor/Scope-aware AST Parser (plus optional `tree-sitter-c` when installed) handling `#include`, `#define` constants/macros, `typedef`, `struct`/`union`/`enum`, function prototypes vs definitions, pointers (`T*`, `const T*`), arrays, global state, and C stdlib calls. Translates structs, enums, functions, and safe slices/references (`&[T]`, `&mut [T]`, `Option<&T>`), flagging raw pointer arithmetic, `void*`, unions, varargs, and complex preprocessor macros as explicit unresolved/FFI items without silent unsafe generation.
3. **`CppAdapter`** (`cpp`): Extends the C/C++ parser for namespaces, classes/structs with inheritance and access specifiers, templates, constructors/destructors, RAII, `std::vector`/`std::string`/`std::map`/`std::unique_ptr`/`std::shared_ptr`, virtual methods (-> Rust traits), exceptions (-> `Result`), flagging multiple inheritance, template metaprogramming, and placement new as unresolved items.
4. **`JavaAdapter`** (`java`): Uses a Java Lexer + Scope-aware AST Parser handling `package`, `import`, `class`/`interface`/`enum`/`record`, generics, `extends`/`implements`, fields, constructors, methods, `throws`, `try/catch`, and collections (`List`, `Map`, `Optional`, `CompletableFuture`). Maps classes -> `struct` + `impl`, interfaces -> `trait`, checked/unchecked exceptions -> `Result`, nullable references -> `Option`.
5. **`GoAdapter`** (`go`): Uses a Go Lexer + Scope-aware AST Parser handling `package`, `import`, `struct`, `interface`, `const`/`var`, `func` and receiver methods, multiple `(T, error)` returns (-> `Result<T, E>`), slices/maps, `defer`, `go` goroutines, and `chan` channels.

---

## 5. Migration Pipeline Design

1. **Phase 1 — Project Discovery (`ProjectDiscoverer`)**:
   - Recursively walks `<source_dir>` respecting configurable ignore rules (`.git`, `node_modules`, `target`, `build`, `dist`, `__pycache__`, `.venv`, binaries).
   - Classifies files (`source`, `header`, `config`, `build`, `test`), computes SHA-256 hashes, detects languages, parses build/package manifests (`CMakeLists.txt`, `Makefile`, `pyproject.toml`, `requirements.txt`, `pom.xml`, `build.gradle`, `go.mod`).
   - Emits `original_project/project_snapshot.json` and `analysis/file_inventory.json`.

2. **Phase 2 — Static Analysis (`StaticAnalyzer`)**:
   - Dispatches each source/header/test file to its `LanguageAdapter` (skipping unchanged files if `--incremental` checkpoint is valid).
   - Builds `symbol_index.json`, `dependency_graph.json` (file + module edges), `function_call_graph.json`, `module_map.json`, `entry_points.json`, `migration_risks.md`, and `project_overview.md`.
   - Runs Tarjan's Strongly Connected Components (SCC) algorithm to detect circular dependencies and compute topological strata.

3. **Phase 3 — Migration Planning (`MigrationPlanner`)**:
   - Computes bottom-up topological migration order (`tier 0` foundational types/utilities -> higher-level modules -> entry points).
   - Maps source paths to Rust `src/` module paths while preserving directory structure and file names (sanitizing only Rust-invalid identifiers or collisions, recording exact reason).
   - Maps source symbols to Rust symbols, external dependencies to crates (`dependency_mapping.json`), and pre-populates `unresolved_items.json`, `migration_rules.md`, `migration_plan.md`, and `migration_manifest.json`.

4. **Phase 4 — Rust Generation (`RustGenerator`)**:
   - Generates `rust_project/Cargo.toml` with edition 2021, workspace/crate metadata, mapped dependencies, and binary/library targets matching discovered entry points.
   - Generates `rust_project/src/lib.rs`, `src/main.rs` (when executable entry point exists), `mod.rs` hierarchy preserving directory structure, and per-file `.rs` modules in dependency order.
   - Optionally refines complex bodies via local-loopback LLM (`--llm-provider ollama`) if explicitly configured and `--offline` loopback policy allows; otherwise runs 100% deterministic AST-to-Rust synthesis.
   - Updates `migration_manifest.json` per file with checksums and statuses (`generated`, `partial`).

5. **Phase 5 — Validation (`MigrationValidator`)**:
   - Checks local Rust toolchain availability (`cargo`, `rustc`).
   - Runs `cargo check` and `cargo test` when `cargo` is installed; records full stdout/stderr and exit codes.
   - Runs offline static Rust structural validation (balanced braces/delimiters, module `mod` declaration reachability, `Cargo.toml` target consistency, symbol coverage comparison between `symbol_index.json` and generated `.rs` items, forbidden silent-placeholder audit).
   - Generates `validation/compilation_report.md`, `validation/migration_coverage.json`, `validation/test_mapping.json`, and `validation/behavior_equivalence.md`.

6. **Phase 6 — Agent Handoff (`AgentPackager`)**:
   - Generates canonical `agent_instructions/AGENTS.md` embedding all 14 mandatory agent rules, project architecture summary, dependency order, manifest update protocol, and unresolved-item resolution workflow.
   - Generates tool-specific instruction files (`CLAUDE.md`, `GEMINI.md`, `COPILOT_INSTRUCTIONS.md`, `CODEX_INSTRUCTIONS.md`, `ANTIGRAVITY_INSTRUCTIONS.md`) filtered by `--agents` that delegate cleanly to `AGENTS.md` without duplicating conflicting rules.
   - Generates top-level `README.md` summarizing the migration output and next steps.

---

## 6. CLI & GUI Design

### CLI Commands

```text
just-rust-it analyze <project_dir> [options]
just-rust-it plan <project_dir> [options]
just-rust-it generate <project_dir> [options]
just-rust-it validate <target_dir> [options]
just-rust-it agent-package <project_dir> [options]
just-rust-it all <project_dir> [options]
just-rust-it status <output_dir>
just-rust-it gui [--output <output_dir>] [--port <port>] [--host 127.0.0.1]
```

### Key Flags

- `--output <dir>` (default: `./migration_output`)
- `--offline` (default: `true`; enforces zero external network calls)
- `--preserve-names` / `--no-preserve-names` (default: `true`)
- `--preserve-structure` / `--no-preserve-structure` (default: `true`)
- `--generate-agent-instructions` / `--no-generate-agent-instructions` (default: `true`)
- `--agents <list>` (e.g. `all` or `agents,claude,gemini,copilot,codex,antigravity`)
- `--validate` / `--no-validate`
- `--incremental` / `--resume`
- `--exclude <pattern>` (repeatable)
- `--llm-provider <none|ollama>` `--llm-model <name>` `--llm-endpoint <url>`
- `--verbose` / `--quiet` / `--json-logs`

### Local Offline GUI

`just-rust-it gui` starts a localhost-only (`127.0.0.1`) HTTP server with an embedded HTML/CSS/JS single-page dashboard (zero external fonts, CDNs, or scripts) displaying:
- Project overview & language breakdown
- Interactive dependency & call graph explorer
- File-by-file migration progress & status table
- Symbol mapping & unresolved items inspector
- Validation & compilation report viewer

---

## 7. Implementation Roadmap

1. **Milestone 1 — Project Scaffold & Core Models**: Package layout (`pyproject.toml`, `src/just_rust_it/`), strongly typed dataclasses, atomic file writer, structured logger, strict offline guard, checkpoint manager.
2. **Milestone 2 — Discovery & Graph Engine**: File walker, SHA-256 snapshotting, build manifest parsers, Tarjan SCC cycle detection, topological tiering, call/dependency/module graph builders.
3. **Milestone 3 — Language Adapter Framework & Parsers**: `LanguageAdapter` protocol + `AdapterRegistry`; full implementations of `PythonAdapter` (stdlib `ast`), `CAdapter`, `CppAdapter`, `JavaAdapter`, `GoAdapter` (lexer + scope-aware AST parsers + optional `tree-sitter` hooks).
4. **Milestone 4 — Planner & Rust Generator**: File/symbol/dependency mapping, `Cargo.toml` & `src/` hierarchy generation, deterministic AST-to-Rust body/type/signature synthesis, optional loopback Ollama integration, unresolved-item tracking.
5. **Milestone 5 — Validation & Agent Packager**: `cargo check` / `cargo test` runner, offline Rust structural/coverage auditor, `AGENTS.md` + tool-specific adapters, `README.md`.
6. **Milestone 6 — CLI, Local Web GUI & End-to-End Test Suite**: Full CLI entrypoint, localhost GUI, comprehensive unit tests and multi-language integration tests (C, C++, Python, Java, Go fixtures).
