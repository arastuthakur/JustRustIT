"""Unit tests for PythonAdapter AST parsing, import resolution, and Rust generation."""

from __future__ import annotations

import unittest
from pathlib import Path

from just_rust_it.adapters.base import ModuleGenerationContext, TypeMappingContext
from just_rust_it.adapters.python_adapter import PythonAdapter
from just_rust_it.models import SourceFileRecord


class TestPythonAdapter(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = PythonAdapter()

    def test_parse_and_generate_typed_python_module(self) -> None:
        code = '''"""Math utilities."""
from enum import Enum
from typing import Optional

MAX_LIMIT: int = 100

class Status(Enum):
    OK = 1
    FAIL = 2

class Calculator:
    scale: int

    def __init__(self, scale: int) -> None:
        self.scale = scale

    def add_scaled(self, a: int, b: int) -> int:
        return (a + b) * self.scale

def compute(x: int) -> int:
    if x > 0:
        return x * 2
    return 0
'''
        rec = SourceFileRecord(
            rel_path="core/calc.py", abs_path="/tmp/core/calc.py",
            language="python", role="source", size_bytes=len(code),
            sha256="0" * 64, line_count=len(code.splitlines()),
        )
        parsed = self.adapter.parse_file(rec, code)
        names = {s.name for s in parsed.symbols}
        self.assertIn("MAX_LIMIT", names)
        self.assertIn("Status", names)
        self.assertIn("Calculator", names)
        self.assertIn("add_scaled", names)
        self.assertIn("compute", names)

        ctx = ModuleGenerationContext(rust_path="src/core/calc.rs", module_path="core::calc")
        gen = self.adapter.generate_rust_module(parsed, ctx)
        self.assertIn("pub const MAX_LIMIT: i64 = 100;", gen.rust_code)
        self.assertIn("pub enum Status", gen.rust_code)
        self.assertIn("pub struct Calculator", gen.rust_code)
        self.assertIn("pub fn compute(x: i64) -> i64", gen.rust_code)
        self.assertFalse(gen.is_partial)

    def test_flags_dynamic_eval_as_unresolved(self) -> None:
        code = "def dynamic_run(expr: str) -> int:\n    return eval(expr)\n"
        rec = SourceFileRecord(
            rel_path="dyn.py", abs_path="/tmp/dyn.py",
            language="python", role="source", size_bytes=len(code),
            sha256="1" * 64, line_count=2,
        )
        parsed = self.adapter.parse_file(rec, code)
        risks = self.adapter.assess_migration_risks(parsed)
        self.assertEqual(len(risks), 1)
        self.assertIn("dynamic_python:eval", risks[0].category)

        gen = self.adapter.generate_rust_module(
            parsed, ModuleGenerationContext(rust_path="src/dyn_mod.rs", module_path="dyn_mod")
        )
        self.assertTrue(gen.is_partial)
        self.assertIn("UNRESOLVED", gen.rust_code)
        self.assertEqual(len(gen.unresolved_items), 1)

    def test_type_mapping(self) -> None:
        ctx = TypeMappingContext()
        self.assertEqual(self.adapter.map_type("list[int]", ctx).rust_type, "Vec<i64>")
        self.assertEqual(self.adapter.map_type("dict[str, float]", ctx).rust_type, "std::collections::HashMap<String, f64>")
        self.assertEqual(self.adapter.map_type("Optional[str]", ctx).rust_type, "Option<String>")
        self.assertEqual(self.adapter.map_type("int | None", ctx).rust_type, "Option<i64>")


if __name__ == "__main__":
    unittest.main()
