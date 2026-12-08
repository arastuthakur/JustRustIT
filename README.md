# Just Rust It (`just-rust-it`)

A fully offline, AI-agent-compatible, whole-program analysis and Rust migration engine.

Developed by **Arastu Thakur**.

## Features

- **100% Offline & Deterministic**: Zero cloud APIs or external uploads; optional local loopback Ollama support.
- **Whole-Project Static Analysis**: Recursive discovery, SHA-256 snapshotting, AST parsing, symbol indexing, file/module/call graph construction, Tarjan SCC cycle detection, and topological bottom-up migration ordering.
- **Identity Preservation**: Preserves original directory hierarchy, file names, type/struct/class names, function/method signatures, constants, and module boundaries, with explicit traceability mappings when Rust conventions require adaptation.
- **Extensible Plugin Architecture**: Built-in adapters for **Python**, **C**, **C++**, **Java**, and **Go**, plus external plugin discovery via `just_rust_it.adapters` entry points or `--plugin-dir`.
- **Honest Validation**: Runs `cargo check` / `cargo test` when Rust is installed, plus offline static Rust verification, symbol coverage, unsafe auditing, and unresolved-construct tracking. Never falsely claims compilation or completion when items remain unresolved.
- **AI Agent Handoff**: Generates canonical `agent_instructions/AGENTS.md` and tool-specific adapters (`CLAUDE.md`, `GEMINI.md`, `COPILOT_INSTRUCTIONS.md`, `CODEX_INSTRUCTIONS.md`, `ANTIGRAVITY_INSTRUCTIONS.md`, optional `CURSOR_INSTRUCTIONS.md`).
- **CLI & Offline Local Web GUI**: Full command-line interface plus `just-rust-it gui` localhost dashboard.

## Installation

### Python (pip)

```bash
pip install just-rust-it
```

### Node.js (npm)

Requires Python 3.11+ available on your machine:

```bash
npm install -g just-rust-it
# or run directly:
npx just-rust-it --help
```

## Usage

```bash
just-rust-it analyze ./my_project
just-rust-it plan ./my_project
just-rust-it generate ./my_project
just-rust-it validate ./migration_output/rust_project
just-rust-it agent-package ./my_project
just-rust-it all ./my_project \
    --output ./migration_output \
    --offline \
    --preserve-names \
    --preserve-structure \
    --generate-agent-instructions \
    --validate
just-rust-it status ./migration_output
just-rust-it gui --output ./migration_output
```

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the complete technical architecture, data models, adapter interface, and pipeline specification.

## License

MIT © [Arastu Thakur](https://github.com/arastuthakur)
