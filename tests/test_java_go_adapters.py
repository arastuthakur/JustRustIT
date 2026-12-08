"""Unit tests for Java and Go language adapters."""

from __future__ import annotations

import unittest

from just_rust_it.adapters.base import ModuleGenerationContext
from just_rust_it.adapters.go_adapter import GoAdapter
from just_rust_it.adapters.java_adapter import JavaAdapter
from just_rust_it.models import SourceFileRecord


class TestJavaGoAdapters(unittest.TestCase):
    def test_java_adapter_class_interface_and_entry(self) -> None:
        java_code = """package com.example.app;
import java.util.List;

public interface Greeter {
    String greet(String name);
}

public class App implements Greeter {
    private String prefix;

    public App(String prefix) {
        this.prefix = prefix;
    }

    public String greet(String name) {
        return prefix + name;
    }

    public static void main(String[] args) {
        App a = new App("Hi ");
        a.greet("Rust");
    }
}
"""
        adapter = JavaAdapter()
        rec = SourceFileRecord(
            rel_path="com/example/app/App.java", abs_path="/tmp/App.java",
            language="java", role="source", size_bytes=len(java_code),
            sha256="c" * 64, line_count=len(java_code.splitlines()),
        )
        parsed = adapter.parse_file(rec, java_code)
        qnames = {s.qualified_name for s in parsed.symbols}
        self.assertIn("com.example.app.Greeter", qnames)
        self.assertIn("com.example.app.App", qnames)
        self.assertIn("com.example.app.App.main", qnames)
        self.assertEqual(len(parsed.entry_points), 1)

        gen = adapter.generate_rust_module(
            parsed, ModuleGenerationContext(rust_path="src/com/example/app/App.rs", module_path="com::example::app::App")
        )
        self.assertIn("pub trait Greeter", gen.rust_code)
        self.assertIn("pub struct App", gen.rust_code)

    def test_go_adapter_structs_error_returns_and_goroutines(self) -> None:
        go_code = """package main

import (
    "fmt"
)

const MaxWorkers = 4

type Worker struct {
    Name string
    ID int
}

func (w *Worker) Run(task string) (int, error) {
    go func() { fmt.Println(task) }()
    return 0, nil
}

func add(a int, b int) int {
    return a + b
}

func main() {
    add(1, 2)
}
"""
        adapter = GoAdapter()
        rec = SourceFileRecord(
            rel_path="main.go", abs_path="/tmp/main.go",
            language="go", role="source", size_bytes=len(go_code),
            sha256="d" * 64, line_count=len(go_code.splitlines()),
        )
        parsed = adapter.parse_file(rec, go_code)
        names = {s.name for s in parsed.symbols}
        self.assertIn("MaxWorkers", names)
        self.assertIn("Worker", names)
        self.assertIn("Run", names)
        self.assertIn("add", names)
        self.assertIn("main", names)
        self.assertEqual(len(parsed.entry_points), 1)

        risks = adapter.assess_migration_risks(parsed)
        self.assertTrue(any(r.category == "go_goroutine" for r in risks))

        gen = adapter.generate_rust_module(
            parsed, ModuleGenerationContext(rust_path="src/main.rs", module_path="main")
        )
        self.assertIn("pub const MaxWorkers: i64 = 4;", gen.rust_code)
        self.assertIn("pub struct Worker", gen.rust_code)
        self.assertIn("Result<i64, String>", gen.rust_code)
        self.assertIn("pub fn Run(", gen.rust_code)
        self.assertIn("fn add(a: i64, b: i64) -> i64", gen.rust_code)


if __name__ == "__main__":
    unittest.main()
