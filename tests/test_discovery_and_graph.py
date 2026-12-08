"""Unit tests for project discovery, manifest parsing, Tarjan SCC, and topological ordering."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from just_rust_it.adapters.registry import create_default_registry
from just_rust_it.config import MigrationConfig
from just_rust_it.discovery import ProjectDiscoverer
from just_rust_it.graph import compute_topological_tiers


class TestDiscoveryAndGraph(unittest.TestCase):
    def test_topological_tiers_and_cycle_detection(self) -> None:
        nodes = ["app.py", "service.py", "utils.py", "cycle_a.py", "cycle_b.py"]
        deps = {
            "utils.py": set(),
            "service.py": {"utils.py"},
            "app.py": {"service.py"},
            "cycle_a.py": {"cycle_b.py", "utils.py"},
            "cycle_b.py": {"cycle_a.py"},
        }
        ordered, tiers, cycles = compute_topological_tiers(nodes, deps)
        self.assertEqual(tiers["utils.py"], 0)
        self.assertEqual(tiers["service.py"], 1)
        self.assertEqual(tiers["app.py"], 2)
        self.assertLess(ordered.index("utils.py"), ordered.index("service.py"))
        self.assertLess(ordered.index("service.py"), ordered.index("app.py"))
        self.assertEqual(cycles, [["cycle_a.py", "cycle_b.py"]])

    def test_discovery_excludes_and_parses_manifests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "proj"
            out = Path(tmp) / "out"
            (src / "pkg").mkdir(parents=True)
            (src / "__pycache__").mkdir()
            (src / "__pycache__" / "junk.pyc").write_bytes(b"\x00\x01")
            (src / "pkg" / "core.py").write_text("def hello() -> int:\n    return 1\n", encoding="utf-8")
            (src / "requirements.txt").write_text("requests>=2.31\npydantic==2.8.0\n", encoding="utf-8")
            (src / "go.mod").write_text("module example.com/app\n\nrequire (\n\tgithub.com/gin-gonic/gin v1.9.1\n)\n", encoding="utf-8")

            cfg = MigrationConfig(source_dir=src, output_dir=out)
            snap = ProjectDiscoverer(cfg, create_default_registry()).discover()
            rel_paths = [f.rel_path for f in snap.files]
            self.assertIn("pkg/core.py", rel_paths)
            self.assertNotIn("__pycache__/junk.pyc", rel_paths)
            dep_names = {d.name for d in snap.external_dependencies}
            self.assertIn("requests", dep_names)
            self.assertIn("pydantic", dep_names)
            self.assertIn("github.com/gin-gonic/gin", dep_names)


if __name__ == "__main__":
    unittest.main()
