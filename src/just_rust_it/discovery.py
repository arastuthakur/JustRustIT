"""Phase 1: Whole-project discovery, manifest extraction, and snapshotting."""

from __future__ import annotations

import fnmatch
import logging
import os
import re
import tomllib
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from just_rust_it.adapters.registry import AdapterRegistry
from just_rust_it.config import MigrationConfig
from just_rust_it.io_utils import (
    atomic_write_json,
    compute_sha256_file,
    compute_sha256_text,
    read_text_safe,
)
from just_rust_it.models import (
    ExternalDependency,
    ProjectSnapshot,
    SourceFileRecord,
)

logger = logging.getLogger("just_rust_it")

BUILD_FILENAMES: frozenset[str] = frozenset({
    "Makefile",
    "makefile",
    "GNUmakefile",
    "CMakeLists.txt",
    "meson.build",
    "BUILD",
    "BUILD.bazel",
    "WORKSPACE",
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "requirements.txt",
    "Pipfile",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "settings.gradle",
    "go.mod",
    "go.sum",
    "Cargo.toml",
    "package.json",
    "conanfile.txt",
    "vcpkg.json",
})

CONFIG_EXTENSIONS: frozenset[str] = frozenset({
    ".toml", ".yaml", ".yml", ".json", ".ini", ".cfg", ".conf", ".xml", ".properties", ".env",
})

DOC_EXTENSIONS: frozenset[str] = frozenset({".md", ".rst", ".txt", ".adoc"})

HEADER_EXTENSIONS: frozenset[str] = frozenset({".h", ".hpp", ".hh", ".hxx"})


def _is_binary_bytes(sample: bytes) -> bool:
    return b"\x00" in sample


def _classify_role(rel_path: str, file_path: Path, language: str) -> str:
    name = file_path.name
    lower_rel = rel_path.lower()
    suffix = file_path.suffix.lower()

    if name in BUILD_FILENAMES:
        return "build"
    if "test" in lower_rel.split("/") or name.startswith("test_") or name.endswith("_test" + suffix) or name.endswith("Test" + suffix):
        if language != "unknown":
            return "test"
    if suffix in HEADER_EXTENSIONS:
        return "header"
    if language != "unknown":
        return "source"
    if suffix in CONFIG_EXTENSIONS:
        return "config"
    if suffix in DOC_EXTENSIONS:
        return "doc"
    return "unknown"


def _parse_requirements_txt(path: Path, rel_path: str) -> list[ExternalDependency]:
    deps: list[ExternalDependency] = []
    text, _ = read_text_safe(path)
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        m = re.match(r"^([A-Za-z0-9_.\-]+)(?:\[[^\]]+\])?\s*(.*)$", line)
        if m:
            deps.append(ExternalDependency(
                name=m.group(1),
                ecosystem="python",
                version_spec=m.group(2).strip(),
                source_file=rel_path,
            ))
    return deps


def _parse_pyproject_toml(path: Path, rel_path: str) -> list[ExternalDependency]:
    deps: list[ExternalDependency] = []
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return deps
    project = data.get("project", {})
    for req in project.get("dependencies", []) or []:
        m = re.match(r"^([A-Za-z0-9_.\-]+)(?:\[[^\]]+\])?\s*(.*)$", str(req).strip())
        if m:
            deps.append(ExternalDependency(
                name=m.group(1),
                ecosystem="python",
                version_spec=m.group(2).strip(),
                source_file=rel_path,
            ))
    opt = project.get("optional-dependencies", {}) or {}
    for group, reqs in opt.items():
        for req in reqs or []:
            m = re.match(r"^([A-Za-z0-9_.\-]+)(?:\[[^\]]+\])?\s*(.*)$", str(req).strip())
            if m:
                deps.append(ExternalDependency(
                    name=m.group(1),
                    ecosystem="python",
                    version_spec=m.group(2).strip(),
                    source_file=rel_path,
                    is_dev=(group in ("dev", "test", "tests")),
                ))
    poetry_deps = data.get("tool", {}).get("poetry", {}).get("dependencies", {}) or {}
    for name, spec in poetry_deps.items():
        if name.lower() == "python":
            continue
        deps.append(ExternalDependency(
            name=name,
            ecosystem="python",
            version_spec=str(spec) if not isinstance(spec, dict) else str(spec.get("version", "")),
            source_file=rel_path,
        ))
    return deps


def _parse_go_mod(path: Path, rel_path: str) -> list[ExternalDependency]:
    deps: list[ExternalDependency] = []
    text, _ = read_text_safe(path)
    in_require = False
    for line in text.splitlines():
        stripped = line.split("//", 1)[0].strip()
        if not stripped:
            continue
        if stripped.startswith("require ("):
            in_require = True
            continue
        if in_require and stripped == ")":
            in_require = False
            continue
        if stripped.startswith("require "):
            parts = stripped[len("require "):].strip().split()
            if len(parts) >= 2:
                deps.append(ExternalDependency(
                    name=parts[0], ecosystem="go", version_spec=parts[1], source_file=rel_path
                ))
        elif in_require:
            parts = stripped.split()
            if len(parts) >= 2:
                deps.append(ExternalDependency(
                    name=parts[0], ecosystem="go", version_spec=parts[1], source_file=rel_path
                ))
    return deps


def _parse_pom_xml(path: Path, rel_path: str) -> list[ExternalDependency]:
    deps: list[ExternalDependency] = []
    try:
        tree = ET.parse(path)
        root = tree.getroot()
        ns_match = re.match(r"\{([^}]+)\}", root.tag)
        ns = f"{{{ns_match.group(1)}}}" if ns_match else ""
        for dep in root.findall(f".//{ns}dependency"):
            gid = dep.findtext(f"{ns}groupId", default="").strip()
            aid = dep.findtext(f"{ns}artifactId", default="").strip()
            ver = dep.findtext(f"{ns}version", default="").strip()
            scope = dep.findtext(f"{ns}scope", default="").strip()
            if gid or aid:
                deps.append(ExternalDependency(
                    name=f"{gid}:{aid}" if gid else aid,
                    ecosystem="java",
                    version_spec=ver,
                    source_file=rel_path,
                    is_dev=(scope == "test"),
                ))
    except Exception:
        pass
    return deps


def _parse_cmake(path: Path, rel_path: str) -> list[ExternalDependency]:
    deps: list[ExternalDependency] = []
    text, _ = read_text_safe(path)
    for m in re.finditer(r"find_package\s*\(\s*([A-Za-z0-9_.\-]+)", text):
        deps.append(ExternalDependency(
            name=m.group(1),
            ecosystem="cpp",
            source_file=rel_path,
        ))
    for m in re.finditer(r"pkg_check_modules\s*\([^)]*\s+([A-Za-z0-9_.\-]+)", text):
        deps.append(ExternalDependency(
            name=m.group(1),
            ecosystem="c",
            source_file=rel_path,
        ))
    return deps


def _parse_gradle(path: Path, rel_path: str) -> list[ExternalDependency]:
    deps: list[ExternalDependency] = []
    text, _ = read_text_safe(path)
    for m in re.finditer(
        r"(implementation|api|testImplementation|compileOnly|runtimeOnly)\s*\(?\s*['\"]([^'\"]+)['\"]",
        text,
    ):
        scope, coord = m.group(1), m.group(2)
        parts = coord.split(":")
        name = ":".join(parts[:2]) if len(parts) >= 2 else coord
        ver = parts[2] if len(parts) >= 3 else ""
        deps.append(ExternalDependency(
            name=name,
            ecosystem="java",
            version_spec=ver,
            source_file=rel_path,
            is_dev=("test" in scope.lower()),
        ))
    return deps


def _extract_manifest_dependencies(path: Path, rel_path: str) -> list[ExternalDependency]:
    name = path.name
    if name == "requirements.txt":
        return _parse_requirements_txt(path, rel_path)
    if name == "pyproject.toml":
        return _parse_pyproject_toml(path, rel_path)
    if name == "go.mod":
        return _parse_go_mod(path, rel_path)
    if name == "pom.xml":
        return _parse_pom_xml(path, rel_path)
    if name in ("build.gradle", "build.gradle.kts"):
        return _parse_gradle(path, rel_path)
    if name == "CMakeLists.txt":
        return _parse_cmake(path, rel_path)
    return []


class ProjectDiscoverer:
    """Phase 1: Discovers files, languages, build manifests, and creates snapshot."""

    def __init__(self, config: MigrationConfig, registry: AdapterRegistry) -> None:
        self.config = config
        self.registry = registry

    def _should_exclude_dir(self, dir_path: Path, rel_dir: str) -> bool:
        if dir_path.resolve() == self.config.output_dir.resolve():
            return True
        name = dir_path.name
        if name in self.config.exclude_dirs:
            return True
        for pattern in self.config.extra_excludes:
            if fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(rel_dir, pattern):
                return True
        return False

    def _should_exclude_file(self, file_path: Path, rel_path: str) -> bool:
        name = file_path.name
        for pattern in (*self.config.exclude_globs, *self.config.extra_excludes):
            if fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(rel_path, pattern):
                return True
        return False

    def discover(self) -> ProjectSnapshot:
        source_root = self.config.source_dir
        if not source_root.is_dir():
            raise FileNotFoundError(f"Source project directory does not exist: {source_root}")

        discovered_files: list[SourceFileRecord] = []
        build_files: list[str] = []
        config_files: list[str] = []
        external_deps: list[ExternalDependency] = []
        language_counts: dict[str, int] = {}
        total_lines = 0

        for root, dirs, files in os.walk(source_root):
            root_path = Path(root)
            rel_root = root_path.relative_to(source_root).as_posix()
            # Filter dirs in place deterministically
            kept_dirs = []
            for d in sorted(dirs):
                d_path = root_path / d
                rel_d = d if rel_root == "." else f"{rel_root}/{d}"
                if not self._should_exclude_dir(d_path, rel_d):
                    kept_dirs.append(d)
            dirs[:] = kept_dirs

            for fname in sorted(files):
                fpath = root_path / fname
                rel_path = fname if rel_root == "." else f"{rel_root}/{fname}"
                if self._should_exclude_file(fpath, rel_path):
                    continue
                try:
                    with fpath.open("rb") as fh:
                        sample = fh.read(4096)
                    if _is_binary_bytes(sample):
                        logger.debug("Skipping binary file: %s", rel_path)
                        continue
                except OSError as exc:
                    logger.warning("Cannot read %s: %s", rel_path, exc)
                    continue

                text, enc = read_text_safe(fpath)
                sha = compute_sha256_file(fpath)
                lines = len(text.splitlines())
                size = fpath.stat().st_size

                language = self.registry.detect_language(fpath, text[:4096])
                role = _classify_role(rel_path, fpath, language)

                rec = SourceFileRecord(
                    rel_path=rel_path,
                    abs_path=str(fpath),
                    language=language,
                    role=role,
                    size_bytes=size,
                    sha256=sha,
                    line_count=lines,
                    encoding=enc,
                )
                discovered_files.append(rec)
                total_lines += lines
                if language != "unknown":
                    language_counts[language] = language_counts.get(language, 0) + 1
                if role == "build":
                    build_files.append(rel_path)
                    external_deps.extend(_extract_manifest_dependencies(fpath, rel_path))
                elif role == "config":
                    config_files.append(rel_path)

        discovered_files.sort(key=lambda r: r.rel_path)
        digest_input = "\n".join(f"{f.rel_path}:{f.sha256}" for f in discovered_files)
        snapshot_sha = compute_sha256_text(digest_input)

        snapshot = ProjectSnapshot(
            schema_version="1.0",
            source_root=str(source_root),
            project_name=source_root.name,
            created_utc=datetime.now(timezone.utc).isoformat(),
            languages=dict(sorted(language_counts.items())),
            total_files=len(discovered_files),
            total_lines=total_lines,
            files=discovered_files,
            build_files=sorted(build_files),
            config_files=sorted(config_files),
            external_dependencies=external_deps,
            snapshot_sha256=snapshot_sha,
        )

        # Persist Phase 1 outputs atomically
        out = self.config.output_dir
        atomic_write_json(out / "original_project" / "project_snapshot.json", snapshot.to_dict())
        atomic_write_json(
            out / "analysis" / "file_inventory.json",
            {
                "project_name": snapshot.project_name,
                "total_files": snapshot.total_files,
                "total_lines": snapshot.total_lines,
                "languages": snapshot.languages,
                "build_files": snapshot.build_files,
                "config_files": snapshot.config_files,
                "files": [f.to_dict() for f in snapshot.files],
            },
        )
        return snapshot
