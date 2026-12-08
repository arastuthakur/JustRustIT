"""Unit tests for core models, atomic I/O, offline guard, and checkpoints."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from just_rust_it.checkpoint import CheckpointState, load_checkpoint, save_checkpoint
from just_rust_it.io_utils import atomic_write_json, atomic_write_text, compute_sha256_file, read_json
from just_rust_it.models import ParameterSpec, SymbolRecord
from just_rust_it.offline_guard import OfflinePolicyViolation, assert_local_endpoint


class TestModelsAndIO(unittest.TestCase):
    def test_atomic_write_and_deterministic_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "a.json"
            p2 = Path(tmp) / "b.json"
            atomic_write_json(p1, {"z": 1, "a": 2})
            atomic_write_json(p2, {"a": 2, "z": 1})
            self.assertEqual(p1.read_text(encoding="utf-8"), p2.read_text(encoding="utf-8"))
            self.assertEqual(read_json(p1), {"a": 2, "z": 1})

    def test_offline_guard_allows_loopback_and_blocks_remote(self) -> None:
        assert_local_endpoint("http://127.0.0.1:11434", offline=True)
        assert_local_endpoint("http://localhost:11434", offline=True)
        with self.assertRaises(OfflinePolicyViolation):
            assert_local_endpoint("https://api.openai.com/v1", offline=True)
        with self.assertRaises(OfflinePolicyViolation):
            assert_local_endpoint("ftp://127.0.0.1/model", offline=True)

    def test_checkpoint_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            state = CheckpointState(
                source_root="/proj",
                completed_phases=["discover", "analyze"],
                file_checksums={"main.py": "abc123"},
            )
            save_checkpoint(out, state)
            loaded = load_checkpoint(out)
            self.assertEqual(loaded.completed_phases, ["discover", "analyze"])
            self.assertEqual(loaded.file_checksums, {"main.py": "abc123"})

    def test_symbol_record_serialization(self) -> None:
        sym = SymbolRecord(
            symbol_id="a.py::foo#function",
            name="foo",
            qualified_name="foo",
            kind="function",
            language="python",
            file_path="a.py",
            start_line=1,
            end_line=4,
            parameters=[ParameterSpec(name="x", type_annotation="int")],
            return_type="int",
        )
        restored = SymbolRecord.from_dict(sym.to_dict())
        self.assertEqual(restored.symbol_id, sym.symbol_id)
        self.assertEqual(restored.parameters[0].type_annotation, "int")
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "x.txt"
            atomic_write_text(fp, "hello")
            self.assertEqual(len(compute_sha256_file(fp)), 64)


if __name__ == "__main__":
    unittest.main()
