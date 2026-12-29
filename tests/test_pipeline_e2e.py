"""End-to-end integration tests for CLI, full pipeline, plugins, determinism, and GUI."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from just_rust_it.cli import main as cli_main
from just_rust_it.gui import render_dashboard_html
from just_rust_it.io_utils import compute_sha256_file, read_json
from just_rust_it.validator import MigrationValidator


class TestPipelineEndToEnd(unittest.TestCase):
    def _create_sample_python_project(self, root: Path) -> dict[str, str]:
        (root / "core").mkdir(parents=True)
        files = {
            "core/__init__.py": 'from .math_ops import add_numbers\n',
            "core/math_ops.py": (
                "SCALE: int = 2\n\n"
                "def add_numbers(a: int, b: int) -> int:\n"
                "    return (a + b) * SCALE\n"
            ),
            "app.py": (
                "from core.math_ops import add_numbers\n\n"
                "def main() -> int:\n"
                "    res: int = add_numbers(3, 4)\n"
                "    return res\n"
            ),
            "requirements.txt": "requests>=2.31.0\n",
        }
        hashes: dict[str, str] = {}
        for rel, content in files.items():
            fp = root / rel
            fp.write_text(content, encoding="utf-8")
            hashes[rel] = compute_sha256_file(fp)
        return hashes

    def test_full_cli_pipeline_outputs_and_immutability(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "sample_proj"
            out1 = Path(tmp) / "out1"
            out2 = Path(tmp) / "out2"
            orig_hashes = self._create_sample_python_project(src)

            rc = cli_main([
                "all", str(src),
                "--output", str(out1),
                "--offline",
                "--preserve-names",
                "--preserve-structure",
                "--generate-agent-instructions",
                "--validate",
                "--quiet",
            ])
            self.assertEqual(rc, 0)

            # Verify original source tree is 100% unmodified
            for rel, expected_sha in orig_hashes.items():
                self.assertEqual(compute_sha256_file(src / rel), expected_sha)

            # Verify every required output file in Section 3 exists
            expected_files = [
                "original_project/project_snapshot.json",
                "analysis/project_overview.md",
                "analysis/file_inventory.json",
                "analysis/symbol_index.json",
                "analysis/function_call_graph.json",
                "analysis/dependency_graph.json",
                "analysis/module_map.json",
                "analysis/entry_points.json",
                "analysis/migration_risks.md",
                "migration/migration_plan.md",
                "migration/migration_manifest.json",
                "migration/symbol_mapping.json",
                "migration/file_mapping.json",
                "migration/dependency_mapping.json",
                "migration/migration_rules.md",
                "migration/unresolved_items.json",
                "rust_project/Cargo.toml",
                "rust_project/src/lib.rs",
                "rust_project/src/main.rs",
                "rust_project/src/core/mod.rs",
                "rust_project/src/core/math_ops.rs",
                "rust_project/src/app.rs",
                "agent_instructions/AGENTS.md",
                "agent_instructions/CLAUDE.md",
                "agent_instructions/GEMINI.md",
                "agent_instructions/COPILOT_INSTRUCTIONS.md",
                "agent_instructions/CODEX_INSTRUCTIONS.md",
                "agent_instructions/ANTIGRAVITY_INSTRUCTIONS.md",
                "validation/behavior_equivalence.md",
                "validation/test_mapping.json",
                "validation/compilation_report.md",
                "validation/migration_coverage.json",
                "README.md",
            ]
            for rel in expected_files:
                self.assertTrue((out1 / rel).exists(), f"Missing output artifact: {rel}")

            # Verify dependency order: core/math_ops.py comes before app.py
            manifest = read_json(out1 / "migration" / "migration_manifest.json")
            order = [f["source_path"] for f in manifest["files"]]
            self.assertLess(order.index("core/math_ops.py"), order.index("app.py"))

            # Verify AGENTS.md contains core rules and references
            agents_txt = (out1 / "agent_instructions" / "AGENTS.md").read_text(encoding="utf-8")
            self.assertIn("Preserve all original filenames and directory structures", agents_txt)
            self.assertIn("Never claim successful migration without validation evidence", agents_txt)

            # Verify tool-specific instruction defers to AGENTS.md
            claude_txt = (out1 / "agent_instructions" / "CLAUDE.md").read_text(encoding="utf-8")
            self.assertIn("AGENTS.md", claude_txt)

            # Verify determinism across identical runs
            rc2 = cli_main(["all", str(src), "--output", str(out2), "--quiet"])
            self.assertEqual(rc2, 0)
            snap1 = read_json(out1 / "original_project" / "project_snapshot.json")
            snap2 = read_json(out2 / "original_project" / "project_snapshot.json")
            self.assertEqual(snap1["snapshot_sha256"], snap2["snapshot_sha256"])

            # Verify status and GUI HTML rendering
            self.assertEqual(cli_main(["status", str(out1)]), 0)
            html_out = render_dashboard_html(out1)
            self.assertIn("Just Rust It", html_out)
            self.assertIn("core/math_ops.py", html_out)

    def test_selective_agents_and_c_header_disambiguation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "c_proj"
            out = Path(tmp) / "out"
            src.mkdir()
            (src / "calc.h").write_text("int add(int a, int b);\n", encoding="utf-8")
            (src / "calc.c").write_text('#include "calc.h"\nint add(int a, int b) { return a + b; }\nint main(void) { return 0; }\n', encoding="utf-8")

            rc = cli_main([
                "all", str(src),
                "--output", str(out),
                "--agents", "claude,copilot",
                "--quiet",
            ])
            self.assertEqual(rc, 0)
            self.assertTrue((out / "agent_instructions" / "AGENTS.md").exists())
            self.assertTrue((out / "agent_instructions" / "CLAUDE.md").exists())
            self.assertTrue((out / "agent_instructions" / "COPILOT_INSTRUCTIONS.md").exists())
            self.assertFalse((out / "agent_instructions" / "GEMINI.md").exists())

            fmap = read_json(out / "migration" / "file_mapping.json")
            rust_paths = [f["rust_path"] for f in fmap]
            # No duplicate Rust output path collision between calc.c and calc.h
            self.assertEqual(len(rust_paths), len(set(rust_paths)))

    def test_external_plugin_dir_loading_and_incremental_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_dir = Path(tmp) / "plugins"
            plugin_dir.mkdir()
            (plugin_dir / "ruby_stub.py").write_text(
                """
from just_rust_it.adapters.base import BaseLanguageAdapter, ModuleGenerationContext, TypeMappingContext
from just_rust_it.models import GeneratedRustModule, ImportRecord, MappedType, ParsedFileAST, SourceFileRecord

class RubyAdapter(BaseLanguageAdapter):
    language_id = "ruby"
    display_name = "Ruby"
    file_extensions = (".rb",)
    def parse_file(self, file_record: SourceFileRecord, content: str) -> ParsedFileAST:
        return ParsedFileAST(file_record=file_record, module_name="ruby_mod")
    def resolve_imports(self, parsed: ParsedFileAST, all_files: dict[str, SourceFileRecord]) -> list[ImportRecord]:
        return []
    def map_type(self, source_type: str, context: TypeMappingContext) -> MappedType:
        return MappedType(rust_type="String")
    def generate_rust_module(self, parsed: ParsedFileAST, ctx: ModuleGenerationContext) -> GeneratedRustModule:
        return GeneratedRustModule(source_path=parsed.file_record.rel_path, rust_path=ctx.rust_path, module_path=ctx.module_path, rust_code="// ruby\\n")

def register_adapter():
    return RubyAdapter()
""",
                encoding="utf-8",
            )
            src = Path(tmp) / "rb_proj"
            out = Path(tmp) / "out"
            src.mkdir()
            (src / "hello.rb").write_text("puts 'hi'\n", encoding="utf-8")

            rc1 = cli_main(["all", str(src), "--output", str(out), "--plugin-dir", str(plugin_dir), "--quiet"])
            self.assertEqual(rc1, 0)
            snap = read_json(out / "original_project" / "project_snapshot.json")
            self.assertIn("ruby", snap["languages"])

            # Run again with --incremental
            rc2 = cli_main(["analyze", str(src), "--output", str(out), "--plugin-dir", str(plugin_dir), "--incremental", "--quiet"])
            self.assertEqual(rc2, 0)

    def test_validator_detects_missing_mod_unbalanced_braces_and_unsafe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rust_proj = Path(tmp) / "rust_project"
            (rust_proj / "src").mkdir(parents=True)
            (rust_proj / "Cargo.toml").write_text('[package]\nname = "broken"\nversion = "0.1.0"\nedition = "2021"\n', encoding="utf-8")
            (rust_proj / "src" / "lib.rs").write_text("pub mod missing_mod;\npub fn bad() { unsafe { let x = 1; }\n", encoding="utf-8")

            res = MigrationValidator().validate(rust_proj)
            self.assertEqual(res.honest_status, "failed")
            self.assertFalse(res.static_checks_passed)
            self.assertTrue(any("missing_mod" in e for e in res.errors))
            self.assertTrue(any("unclosed" in e for e in res.errors))
            self.assertTrue(any("SAFETY:" in w for w in res.warnings))

    def test_five_language_cargo_check_and_test_compilation(self) -> None:
        from just_rust_it.config import MigrationConfig
        from just_rust_it.pipeline import MigrationPipeline
        from just_rust_it.validator import find_rust_tool

        if find_rust_tool("cargo") is None:
            self.skipTest("cargo not installed")

        fixtures = {
            "py_proj": {
                "core/math_ops.py": "SCALE: int = 2\n\ndef add_scaled(a: int, b: int) -> int:\n    return (a + b) * SCALE\n",
                "app.py": "from core.math_ops import add_scaled\n\ndef main() -> None:\n    res: int = add_scaled(3, 4)\n    print(res)\n",
            },
            "c_proj": {
                "include/vec2.h": "#ifndef VEC2_H\n#define VEC2_H\ntypedef struct Vec2 { double x; double y; } Vec2;\ndouble vec2_dot(Vec2 a, Vec2 b);\n#endif\n",
                "src/vec2.c": '#include "vec2.h"\ndouble vec2_dot(Vec2 a, Vec2 b) { return a.x * b.x + a.y * b.y; }\n',
                "src/main.c": '#include "vec2.h"\nint main(void) { return 0; }\n',
            },
            "cpp_proj": {
                "engine/particle.hpp": "#pragma once\n#include <string>\nnamespace engine {\nclass Particle {\npublic:\n    std::string label;\n    double mass;\n    Particle(std::string l, double m) { label = l; }\n};\n}\n",
                "main.cpp": '#include "engine/particle.hpp"\nint main() { return 0; }\n',
            },
            "java_proj": {
                "com/example/Greeter.java": "package com.example;\npublic interface Greeter { String greet(String name); }\n",
                "com/example/App.java": "package com.example;\npublic class App implements Greeter {\n    private String prefix;\n    public App(String prefix) { this.prefix = prefix; }\n    public String greet(String name) { return prefix + name; }\n    public static void main(String[] args) {}\n}\n",
            },
            "go_proj": {
                "pkg/calc.go": "package pkg\nconst Factor = 3\ntype Pair struct { A int; B int }\nfunc Add(a int, b int) int { return a + b }\n",
                "main.go": "package main\nfunc main() {}\n",
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for name, files in fixtures.items():
                src = base / name
                out = base / f"{name}_out"
                for rel, body in files.items():
                    fp = src / rel
                    fp.parent.mkdir(parents=True, exist_ok=True)
                    fp.write_text(body, encoding="utf-8")
                res = MigrationPipeline(MigrationConfig(source_dir=src, output_dir=out, quiet=True)).run_all()
                self.assertIsNotNone(res.validation)
                self.assertTrue(res.validation.cargo_check_passed, f"{name} cargo check failed: {res.validation.cargo_check_output}")
                self.assertTrue(res.validation.cargo_test_passed, f"{name} cargo test failed: {res.validation.cargo_test_output}")
                self.assertTrue(res.validation.static_checks_passed, f"{name} static checks failed: {res.validation.errors}")

    def test_v110_deeper_body_translation_zero_todos_and_cargo_pass(self) -> None:
        from just_rust_it.config import MigrationConfig
        from just_rust_it.pipeline import MigrationPipeline
        from just_rust_it.validator import find_rust_tool

        if find_rust_tool("cargo") is None:
            self.skipTest("cargo not installed")

        fixtures = {
            "py_deep": {
                "counter.py": (
                    "class Counter:\n"
                    "    value: int\n"
                    "    def __init__(self, start: int) -> None:\n"
                    "        self.value = start\n"
                    "    def bump(self, step: int) -> int:\n"
                    "        self.value += step\n"
                    "        return self.value\n\n"
                    "def classify(n: int) -> str:\n"
                    "    if n < 0:\n"
                    "        return \"neg\"\n"
                    "    elif n == 0:\n"
                    "        return \"zero\"\n"
                    "    else:\n"
                    "        return f\"pos:{n}\"\n\n"
                    "def squares(limit: int) -> list[int]:\n"
                    "    return [i * i for i in range(limit) if i % 2 == 0]\n"
                ),
            },
            "c_deep": {
                "math_loop.c": (
                    "int sum_to(int n) {\n"
                    "    int total = 0;\n"
                    "    for (int i = 0; i < n; i++) {\n"
                    "        total += i;\n"
                    "    }\n"
                    "    return total;\n"
                    "}\n"
                    "int classify(int x) {\n"
                    "    switch (x) {\n"
                    "        case 0: return 10;\n"
                    "        default: return 20;\n"
                    "    }\n"
                    "}\n"
                ),
            },
            "cpp_deep": {
                "particle.hpp": (
                    "class Particle {\n"
                    "public:\n"
                    "    double mass;\n"
                    "    Particle(double m) { this->mass = m; }\n"
                    "    void add_mass(double dm) { this->mass += dm; }\n"
                    "    double get_mass() { return this->mass; }\n"
                    "};\n"
                ),
            },
            "java_deep": {
                "Greeter.java": (
                    "public class Greeter {\n"
                    "    private String prefix;\n"
                    "    public Greeter(String prefix) { this.prefix = prefix; }\n"
                    "    public String greet(String name) { return prefix + name; }\n"
                    "    public static void main(String[] args) {\n"
                    "        System.out.println(\"hello\");\n"
                    "    }\n"
                    "}\n"
                ),
            },
            "go_deep": {
                "worker.go": (
                    "package main\n"
                    "type Acc struct { Total int }\n"
                    "func (a *Acc) Add(v int) int {\n"
                    "    a.Total += v\n"
                    "    return a.Total\n"
                    "}\n"
                    "func SafeDiv(a int, b int) (int, error) {\n"
                    "    if b == 0 {\n"
                    "        return 0, \"divide by zero\"\n"
                    "    }\n"
                    "    return a / b, nil\n"
                    "}\n"
                    "func main() {}\n"
                ),
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for name, files in fixtures.items():
                src = base / name
                out = base / f"{name}_out"
                for rel, body in files.items():
                    fp = src / rel
                    fp.parent.mkdir(parents=True, exist_ok=True)
                    fp.write_text(body, encoding="utf-8")
                res = MigrationPipeline(MigrationConfig(source_dir=src, output_dir=out, quiet=True)).run_all()
                v = res.validation
                self.assertIsNotNone(v)
                self.assertEqual(v.unresolved_count, 0, f"{name} still had unresolved items")
                self.assertEqual(v.honest_status, "passed", f"{name} status={v.honest_status}, err={v.cargo_check_output}")
                self.assertTrue(v.cargo_check_passed, f"{name} cargo check failed: {v.cargo_check_output}")
                self.assertTrue(v.cargo_test_passed, f"{name} cargo test failed: {v.cargo_test_output}")


if __name__ == "__main__":
    unittest.main()
