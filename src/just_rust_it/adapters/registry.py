"""Plugin registry with automatic built-in and external directory plugin loading."""

from __future__ import annotations

import importlib.metadata
import importlib.util
import logging
from pathlib import Path

from just_rust_it.adapters.base import LanguageAdapter
from just_rust_it.models import SourceFileRecord

logger = logging.getLogger("just_rust_it")


class AdapterRegistry:
    """Registry managing built-in and third-party LanguageAdapter plugins."""

    def __init__(self) -> None:
        self._adapters: dict[str, LanguageAdapter] = {}

    def register(self, adapter: LanguageAdapter) -> None:
        self._adapters[adapter.language_id] = adapter

    def get(self, language_id: str) -> LanguageAdapter | None:
        return self._adapters.get(language_id)

    def all_adapters(self) -> list[LanguageAdapter]:
        return [self._adapters[k] for k in sorted(self._adapters.keys())]

    def supported_languages(self) -> list[str]:
        return sorted(self._adapters.keys())

    def detect_language(self, file_path: Path, content: str = "") -> str:
        best_lang = "unknown"
        best_score = 0.0
        for adapter in self.all_adapters():
            score = adapter.detect_confidence(file_path, content)
            if score > best_score:
                best_score = score
                best_lang = adapter.language_id
        return best_lang if best_score > 0.0 else "unknown"

    def adapter_for_file(self, file_record: SourceFileRecord) -> LanguageAdapter | None:
        return self._adapters.get(file_record.language)

    def load_entry_point_plugins(self) -> None:
        """Discover plugins registered under `just_rust_it.adapters` entry points."""
        try:
            eps = importlib.metadata.entry_points(group="just_rust_it.adapters")
        except Exception:
            return
        for ep in eps:
            try:
                factory = ep.load()
                adapter = factory() if callable(factory) else factory
                if isinstance(adapter, LanguageAdapter):
                    self.register(adapter)
                    logger.debug("Loaded entry-point adapter: %s", adapter.language_id)
            except Exception as exc:
                logger.warning("Failed to load adapter plugin %s: %s", ep.name, exc)

    def load_directory_plugins(self, plugin_dirs: tuple[Path, ...]) -> None:
        """Load Python adapter modules from user-provided plugin directories."""
        for pdir in plugin_dirs:
            if not pdir.is_dir():
                continue
            for py_file in sorted(pdir.glob("*.py")):
                if py_file.name.startswith("_"):
                    continue
                try:
                    spec = importlib.util.spec_from_file_location(
                        f"just_rust_it_ext_{py_file.stem}", py_file
                    )
                    if spec and spec.loader:
                        module = importlib.util.module_from_spec(spec)
                        spec.loader.exec_module(module)
                        register_fn = getattr(module, "register_adapter", None)
                        if callable(register_fn):
                            adapter = register_fn()
                            if isinstance(adapter, LanguageAdapter):
                                self.register(adapter)
                                logger.debug(
                                    "Loaded directory plugin adapter: %s from %s",
                                    adapter.language_id,
                                    py_file,
                                )
                except Exception as exc:
                    logger.warning("Failed loading plugin %s: %s", py_file, exc)


def create_default_registry(plugin_dirs: tuple[Path, ...] = ()) -> AdapterRegistry:
    """Build registry pre-populated with C, C++, Python, Java, Go and plugins."""
    from just_rust_it.adapters.c_adapter import CAdapter
    from just_rust_it.adapters.cpp_adapter import CppAdapter
    from just_rust_it.adapters.go_adapter import GoAdapter
    from just_rust_it.adapters.java_adapter import JavaAdapter
    from just_rust_it.adapters.python_adapter import PythonAdapter

    registry = AdapterRegistry()
    registry.register(PythonAdapter())
    registry.register(CAdapter())
    registry.register(CppAdapter())
    registry.register(JavaAdapter())
    registry.register(GoAdapter())
    registry.load_entry_point_plugins()
    if plugin_dirs:
        registry.load_directory_plugins(plugin_dirs)
    return registry
