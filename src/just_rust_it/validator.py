"""Phase 5: Rust compilation, static structural verification, and coverage validation."""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path
from typing import Any

from just_rust_it.adapters.lexer import tokenize
from just_rust_it.io_utils import atomic_write_json, atomic_write_text, read_json, read_text_safe
from just_rust_it.models import ValidationResult

logger = logging.getLogger("just_rust_it")

_MSVC_ENV_CACHE: dict[str, str] | None = None


def _get_cargo_env() -> dict[str, str]:
    """On Windows, enrich environment with MSVC link.exe / SDK LIB paths if needed."""
    global _MSVC_ENV_CACHE
    if os.name != "nt" or shutil.which("link"):
        return dict(os.environ)
    if _MSVC_ENV_CACHE is not None:
        return dict(_MSVC_ENV_CACHE)

    env = dict(os.environ)
    vcvars_candidates: list[Path] = []

    vswhere = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft Visual Studio" / "Installer" / "vswhere.exe"
    if vswhere.is_file():
        try:
            vs_out = subprocess.run(
                [
                    str(vswhere),
                    "-latest",
                    "-products",
                    "*",
                    "-requires",
                    "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
                    "-property",
                    "installationPath",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            vs_path = vs_out.stdout.strip().splitlines()[0] if vs_out.stdout.strip() else ""
            if vs_path:
                vcvars_candidates.append(Path(vs_path) / "VC" / "Auxiliary" / "Build" / "vcvars64.bat")
        except Exception as exc:
            logger.debug("vswhere query skipped: %s", exc)

    # Direct filesystem scan fallback for VS 2019/2022/18+
    for pf in (
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")),
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")),
    ):
        vs_root = pf / "Microsoft Visual Studio"
        if vs_root.is_dir():
            for match in sorted(vs_root.glob("*/*/VC/Auxiliary/Build/vcvars64.bat"), reverse=True):
                vcvars_candidates.append(match)

    for vcvars in vcvars_candidates:
        if vcvars.is_file():
            try:
                probe = subprocess.run(
                    ["cmd", "/c", f'call "{vcvars}" >nul 2>&1 && set'],
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                if probe.returncode == 0:
                    parsed_env: dict[str, str] = {}
                    for line in probe.stdout.splitlines():
                        if "=" in line:
                            k, v = line.split("=", 1)
                            parsed_env[k] = v
                    if parsed_env.get("LIB") and shutil.which("link", path=parsed_env.get("PATH", "")):
                        _MSVC_ENV_CACHE = parsed_env
                        return dict(parsed_env)
            except Exception:
                pass

    # Pure filesystem fallback for MSVC link.exe and Windows Kits libs
    for pf in (
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")),
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")),
    ):
        vs_root = pf / "Microsoft Visual Studio"
        if not vs_root.is_dir():
            continue
        link_bins = sorted(vs_root.glob("*/*/VC/Tools/MSVC/*/bin/Hostx64/x64/link.exe"), reverse=True)
        msvc_libs = sorted(vs_root.glob("*/*/VC/Tools/MSVC/*/lib/x64"), reverse=True)
        if link_bins and msvc_libs:
            env["PATH"] = f"{link_bins[0].parent};{env.get('PATH', '')}"
            lib_dirs = [str(msvc_libs[0])]
            kits_root = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Windows Kits" / "10" / "Lib"
            if kits_root.is_dir():
                sdk_vers = sorted([p for p in kits_root.iterdir() if p.is_dir()], reverse=True)
                for ver_dir in sdk_vers:
                    ucrt = ver_dir / "ucrt" / "x64"
                    um = ver_dir / "um" / "x64"
                    if ucrt.is_dir() and um.is_dir():
                        lib_dirs.extend([str(ucrt), str(um)])
                        break
            existing_lib = env.get("LIB", "")
            env["LIB"] = ";".join(lib_dirs + ([existing_lib] if existing_lib else []))
            break

    _MSVC_ENV_CACHE = env
    return dict(env)


def find_rust_tool(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for candidate in (
        Path.home() / ".cargo" / "bin" / (f"{name}.exe" if os.name == "nt" else name),
        Path.home() / "scoop" / "shims" / (f"{name}.exe" if os.name == "nt" else name),
    ):
        if candidate.is_file():
            return str(candidate)
    return None


class MigrationValidator:
    """Phase 5: Runs cargo check/test (when installed) plus offline static and coverage checks."""

    def validate(self, target_dir: Path) -> ValidationResult:
        target_dir = target_dir.resolve()
        if (target_dir / "Cargo.toml").exists():
            rust_root = target_dir
            output_root = target_dir.parent
        elif (target_dir / "rust_project" / "Cargo.toml").exists():
            output_root = target_dir
            rust_root = target_dir / "rust_project"
        else:
            raise FileNotFoundError(
                f"Could not locate Cargo.toml in '{target_dir}' or '{target_dir / 'rust_project'}'"
            )

        errors: list[str] = []
        warnings: list[str] = []

        # 1. Static Cargo.toml & Rust syntax/module checks
        cargo_toml_path = rust_root / "Cargo.toml"
        try:
            tomllib.loads(cargo_toml_path.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"Invalid Cargo.toml: {exc}")

        src_root = rust_root / "src"
        if not src_root.is_dir():
            errors.append("Missing src/ directory in rust_project")
        elif not (src_root / "lib.rs").exists() and not (src_root / "main.rs").exists():
            errors.append("Missing src/lib.rs or src/main.rs")

        rs_files = sorted(src_root.rglob("*.rs")) if src_root.is_dir() else []
        rust_symbol_count = 0
        unsafe_without_safety: list[str] = []
        todo_markers_in_code = 0

        for rs_file in rs_files:
            rel_rs = rs_file.relative_to(rust_root).as_posix()
            text, _ = read_text_safe(rs_file)
            # Balance check using our lexer
            toks = tokenize(text)
            balance_err = self._check_delimiters(toks, rel_rs)
            if balance_err:
                errors.append(balance_err)

            # Check `pub mod X;` declarations resolve on disk
            for m in re.finditer(r"^\s*(?:pub\s+)?mod\s+([A-Za-z_][A-Za-z0-9_]*)\s*;", text, re.MULTILINE):
                mod_name = m.group(1)
                parent_dir = rs_file.parent
                if not ((parent_dir / f"{mod_name}.rs").exists() or (parent_dir / mod_name / "mod.rs").exists()):
                    errors.append(f"{rel_rs}: declared `mod {mod_name};` but file does not exist")

            # Count defined Rust symbols
            rust_symbol_count += len(re.findall(
                r"^\s*(?:pub\s+)?(?:async\s+)?(?:fn|struct|enum|trait|const|type)\s+[A-Za-z_][A-Za-z0-9_]*",
                text,
                re.MULTILINE,
            ))

            # Check unsafe blocks have // SAFETY:
            lines = text.splitlines()
            for idx, line in enumerate(lines):
                if re.search(r"\bunsafe\s*\{", line) or re.search(r"\bunsafe\s+fn\b", line):
                    prev_line = lines[idx - 1] if idx > 0 else ""
                    if "SAFETY:" not in line and "SAFETY:" not in prev_line:
                        unsafe_without_safety.append(f"{rel_rs}:{idx + 1}")

            todo_markers_in_code += len(re.findall(r"\btodo!\s*\(", text))

        if unsafe_without_safety:
            warnings.append(
                f"Found unsafe block(s) without '// SAFETY:' justification: {', '.join(unsafe_without_safety)}"
            )

        # 2. Load analysis & migration metadata if present
        symbol_index_path = output_root / "analysis" / "symbol_index.json"
        sym_map_path = output_root / "migration" / "symbol_mapping.json"
        file_map_path = output_root / "migration" / "file_mapping.json"
        unres_path = output_root / "migration" / "unresolved_items.json"
        manifest_path = output_root / "migration" / "migration_manifest.json"
        entry_points_path = output_root / "analysis" / "entry_points.json"

        total_source_symbols = 0
        mapped_symbols = 0
        unresolved_count = 0
        source_test_files: list[str] = []
        file_mappings: list[dict[str, Any]] = []
        symbol_mappings: list[dict[str, Any]] = []
        unresolved_items: list[dict[str, Any]] = []

        if symbol_index_path.exists():
            sym_idx = read_json(symbol_index_path)
            total_source_symbols = int(sym_idx.get("total_symbols", len(sym_idx.get("symbols", []))))
        if sym_map_path.exists():
            symbol_mappings = read_json(sym_map_path)
            mapped_symbols = sum(1 for s in symbol_mappings if s.get("strategy") != "unresolved")
        if file_map_path.exists():
            file_mappings = read_json(file_map_path)
            source_test_files = [
                f["source_path"] for f in file_mappings if "test" in f["source_path"].lower()
            ]
        if unres_path.exists():
            unresolved_items = read_json(unres_path)
            unresolved_count = sum(1 for u in unresolved_items if not u.get("resolved", False))

        # 3. Toolchain execution (cargo check + cargo test)
        cargo_exe = find_rust_tool("cargo")
        rustc_exe = find_rust_tool("rustc")
        rustc_version = "not installed"
        if rustc_exe:
            try:
                rv = subprocess.run([rustc_exe, "--version"], capture_output=True, text=True, timeout=15)
                if rv.returncode == 0:
                    rustc_version = rv.stdout.strip()
            except Exception:
                pass

        cargo_available = cargo_exe is not None
        cargo_check_passed: bool | None = None
        cargo_test_passed: bool | None = None
        cargo_check_output = ""
        cargo_test_output = ""

        if cargo_exe:
            cargo_env = _get_cargo_env()
            try:
                chk = subprocess.run(
                    [cargo_exe, "check", "--offline"],
                    cwd=str(rust_root),
                    env=cargo_env,
                    capture_output=True,
                    text=True,
                    timeout=180,
                )
                cargo_check_output = (chk.stdout + "\n" + chk.stderr).strip()
                cargo_check_passed = (chk.returncode == 0)
                if not cargo_check_passed:
                    errors.append(f"cargo check failed (exit {chk.returncode})")
            except Exception as exc:
                cargo_check_passed = False
                cargo_check_output = str(exc)
                errors.append(f"cargo check error: {exc}")

            if cargo_check_passed:
                try:
                    tst = subprocess.run(
                        [cargo_exe, "test", "--offline"],
                        cwd=str(rust_root),
                        env=cargo_env,
                        capture_output=True,
                        text=True,
                        timeout=180,
                    )
                    cargo_test_output = (tst.stdout + "\n" + tst.stderr).strip()
                    cargo_test_passed = (tst.returncode == 0)
                    if not cargo_test_passed:
                        errors.append(f"cargo test failed (exit {tst.returncode})")
                except Exception as exc:
                    cargo_test_passed = False
                    cargo_test_output = str(exc)
                    errors.append(f"cargo test error: {exc}")
        else:
            warnings.append(
                "Rust toolchain (cargo/rustc) not found in PATH or ~/.cargo/bin; compilation checks skipped."
            )

        static_checks_passed = (len(errors) == 0)

        # Coverage calculations
        if total_source_symbols > 0:
            symbol_coverage_pct = round(100.0 * mapped_symbols / total_source_symbols, 2)
        else:
            symbol_coverage_pct = 100.0 if rust_symbol_count > 0 else 0.0

        total_files = len(file_mappings)
        non_pending_files = sum(1 for f in file_mappings if f.get("status") not in ("pending", "blocked"))
        file_coverage_pct = round((100.0 * non_pending_files / total_files), 2) if total_files else 0.0

        # Honest status determination — NEVER falsely report passed!
        if errors or cargo_check_passed is False or cargo_test_passed is False:
            honest_status = "failed"
        elif not cargo_available:
            honest_status = "not_compiled"
        elif unresolved_count > 0 or todo_markers_in_code > 0 or any(f.get("status") == "partial" for f in file_mappings):
            honest_status = "partial"
        else:
            honest_status = "passed"

        # Update manifest statuses only when cargo actually compiled cleanly
        if manifest_path.exists() and cargo_check_passed and cargo_test_passed:
            manifest = read_json(manifest_path)
            for fm in manifest.get("files", []):
                if fm.get("status") == "generated":
                    fm["status"] = "validated"
            counts: dict[str, int] = {}
            for fm in manifest.get("files", []):
                st = fm.get("status", "pending")
                counts[st] = counts.get(st, 0) + 1
            manifest["summary"].update({
                "generated": counts.get("generated", 0),
                "partial": counts.get("partial", 0),
                "validated": counts.get("validated", 0),
                "blocked": counts.get("blocked", 0),
            })
            atomic_write_json(manifest_path, manifest)
            atomic_write_json(file_map_path, manifest.get("files", []))

        result = ValidationResult(
            honest_status=honest_status,
            cargo_available=cargo_available,
            rustc_version=rustc_version,
            cargo_check_passed=cargo_check_passed,
            cargo_test_passed=cargo_test_passed,
            static_checks_passed=static_checks_passed,
            total_source_symbols=total_source_symbols,
            mapped_symbols=mapped_symbols,
            generated_rust_symbols=rust_symbol_count,
            unresolved_count=unresolved_count,
            symbol_coverage_pct=symbol_coverage_pct,
            file_coverage_pct=file_coverage_pct,
            errors=errors,
            warnings=warnings,
            cargo_check_output=cargo_check_output,
            cargo_test_output=cargo_test_output,
        )

        # Write validation reports
        val_dir = output_root / "validation"
        atomic_write_json(
            val_dir / "migration_coverage.json",
            {
                "honest_status": honest_status,
                "cargo_available": cargo_available,
                "rustc_version": rustc_version,
                "cargo_check_passed": cargo_check_passed,
                "cargo_test_passed": cargo_test_passed,
                "static_checks_passed": static_checks_passed,
                "total_source_symbols": total_source_symbols,
                "mapped_symbols": mapped_symbols,
                "generated_rust_symbols": rust_symbol_count,
                "unresolved_items": unresolved_count,
                "todo_markers_in_rust": todo_markers_in_code,
                "symbol_coverage_pct": symbol_coverage_pct,
                "file_coverage_pct": file_coverage_pct,
                "errors": errors,
                "warnings": warnings,
            },
        )
        atomic_write_json(
            val_dir / "test_mapping.json",
            {
                "source_test_files": source_test_files,
                "rust_test_strategy": "Translate unit/integration tests into #[cfg(test)] modules and tests/ integration suite",
                "cargo_test_executed": cargo_test_passed is not None,
                "cargo_test_passed": cargo_test_passed,
            },
        )
        atomic_write_text(val_dir / "compilation_report.md", self._render_compilation_report(result))
        atomic_write_text(
            val_dir / "behavior_equivalence.md",
            self._render_behavior_equivalence(result, symbol_mappings, unresolved_items, entry_points_path),
        )
        return result

    def _check_delimiters(self, tokens: list[Any], rel_path: str) -> str | None:
        stack: list[tuple[str, int]] = []
        pairs = {"(": ")", "{": "}", "[": "]"}
        closing = {")": "(", "}": "{", "]": "["}
        for tok in tokens:
            if tok.value in pairs:
                stack.append((tok.value, tok.line))
            elif tok.value in closing:
                if not stack or stack[-1][0] != closing[tok.value]:
                    return f"{rel_path}:{tok.line}: unmatched '{tok.value}'"
                stack.pop()
        if stack:
            ch, ln = stack[-1]
            return f"{rel_path}:{ln}: unclosed '{ch}'"
        return None

    def _render_compilation_report(self, r: ValidationResult) -> str:
        lines = [
            "# Rust Compilation & Static Validation Report",
            "",
            f"- **Overall Honest Status**: `{r.honest_status}`",
            f"- **Cargo Available**: `{r.cargo_available}`",
            f"- **Rustc Version**: `{r.rustc_version}`",
            f"- **Static Checks Passed**: `{r.static_checks_passed}`",
            f"- **cargo check**: `{r.cargo_check_passed}`",
            f"- **cargo test**: `{r.cargo_test_passed}`",
            f"- **Symbol Coverage**: {r.mapped_symbols}/{r.total_source_symbols} ({r.symbol_coverage_pct}%)",
            f"- **File Coverage**: {r.file_coverage_pct}%",
            f"- **Unresolved Items**: {r.unresolved_count}",
            "",
        ]
        if r.errors:
            lines.append("## Errors")
            lines.append("")
            for e in r.errors:
                lines.append(f"- {e}")
            lines.append("")
        if r.warnings:
            lines.append("## Warnings")
            lines.append("")
            for w in r.warnings:
                lines.append(f"- {w}")
            lines.append("")
        if r.cargo_check_output:
            lines.extend(["## `cargo check` Output", "", "```text", r.cargo_check_output, "```", ""])
        if r.cargo_test_output:
            lines.extend(["## `cargo test` Output", "", "```text", r.cargo_test_output, "```", ""])
        return "\n".join(lines)

    def _render_behavior_equivalence(
        self,
        r: ValidationResult,
        symbol_mappings: list[dict[str, Any]],
        unresolved_items: list[dict[str, Any]],
        entry_points_path: Path,
    ) -> str:
        renames = [s for s in symbol_mappings if not s.get("preserved_name", True)]
        entry_count = 0
        if entry_points_path.exists():
            entry_count = int(read_json(entry_points_path).get("count", 0))
        lines = [
            "# Behavior Equivalence & Interface Verification",
            "",
            f"- **Validation Verdict**: `{r.honest_status}`",
            f"- **Entry Points Preserved**: {entry_count}",
            f"- **Mapped Symbols**: {r.mapped_symbols}/{r.total_source_symbols}",
            f"- **Adapted/Renamed Symbols (Documented)**: {len(renames)}",
            f"- **Remaining Unresolved Constructs**: {r.unresolved_count}",
            "",
        ]
        if renames:
            lines.append("## Documented Symbol Adaptations")
            lines.append("")
            for s in renames[:50]:
                lines.append(
                    f"- `{s['source_qualified_name']}` -> `{s['rust_qualified_name']}`: {s.get('rename_reason', 'Rust convention')}"
                )
            lines.append("")
        if unresolved_items:
            lines.append("## Unresolved Behavioral Items Requiring Agent Completion")
            lines.append("")
            for u in unresolved_items[:50]:
                if not u.get("resolved", False):
                    lines.append(
                        f"- **[{u['severity'].upper()}]** `{u['file_path']}:{u.get('line_number', 0)}` (`{u['category']}`): {u['reason']} — Strategy: {u['suggested_strategy']}"
                    )
            lines.append("")
        return "\n".join(lines)
