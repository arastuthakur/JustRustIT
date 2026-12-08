"""Unit tests for C and C++ token-stream AST adapters."""

from __future__ import annotations

import unittest

from just_rust_it.adapters.base import ModuleGenerationContext
from just_rust_it.adapters.c_adapter import CAdapter
from just_rust_it.adapters.cpp_adapter import CppAdapter
from just_rust_it.models import SourceFileRecord


class TestCCppAdapters(unittest.TestCase):
    def test_c_adapter_structs_enums_functions_and_unions(self) -> None:
        c_code = """#include <stdio.h>
#include "math_ops.h"
#define VERSION 42

typedef struct Point {
    double x;
    double y;
} Point;

enum Color {
    RED = 1,
    GREEN = 2
};

union Payload {
    int i;
    float f;
};

int add_ints(int a, int b) {
    return a + b;
}

int main(void) {
    return 0;
}
"""
        adapter = CAdapter()
        rec = SourceFileRecord(
            rel_path="src/math_ops.c", abs_path="/tmp/src/math_ops.c",
            language="c", role="source", size_bytes=len(c_code),
            sha256="a" * 64, line_count=len(c_code.splitlines()),
        )
        parsed = adapter.parse_file(rec, c_code)
        by_name = {s.name: s for s in parsed.symbols}
        self.assertIn("VERSION", by_name)
        self.assertIn("Point", by_name)
        self.assertIn("Color", by_name)
        self.assertIn("Payload", by_name)
        self.assertIn("add_ints", by_name)
        self.assertTrue(by_name["main"].is_entry_point)

        gen = adapter.generate_rust_module(
            parsed, ModuleGenerationContext(rust_path="src/math_ops.rs", module_path="math_ops")
        )
        self.assertIn("pub struct Point", gen.rust_code)
        self.assertIn("pub enum Color", gen.rust_code)
        self.assertIn("pub fn add_ints(a: i32, b: i32) -> i32", gen.rust_code)
        self.assertIn("return a + b;", gen.rust_code)
        # Union must be explicitly flagged as unresolved
        self.assertTrue(gen.is_partial)
        self.assertTrue(any(u.category == "c_union" for u in gen.unresolved_items))

    def test_cpp_adapter_namespace_class_and_types(self) -> None:
        cpp_code = """#include <vector>
#include <string>

namespace engine {
class Particle {
public:
    std::string label;
    double mass;
    Particle(std::string l, double m) {
        label = l;
    }
    double get_mass() {
        return mass;
    }
};
}
"""
        adapter = CppAdapter()
        rec = SourceFileRecord(
            rel_path="engine/particle.cpp", abs_path="/tmp/engine/particle.cpp",
            language="cpp", role="source", size_bytes=len(cpp_code),
            sha256="b" * 64, line_count=len(cpp_code.splitlines()),
        )
        parsed = adapter.parse_file(rec, cpp_code)
        qnames = {s.qualified_name for s in parsed.symbols}
        self.assertIn("engine::Particle", qnames)
        self.assertIn("engine::Particle::get_mass", qnames)

        gen = adapter.generate_rust_module(
            parsed, ModuleGenerationContext(rust_path="src/engine/particle.rs", module_path="engine::particle")
        )
        self.assertIn("pub struct Particle", gen.rust_code)
        self.assertIn("pub label: String", gen.rust_code)
        self.assertIn("impl Particle", gen.rust_code)


if __name__ == "__main__":
    unittest.main()
