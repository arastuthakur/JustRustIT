"""Plugin-based language adapter interfaces and registry."""

from just_rust_it.adapters.base import (
    BaseLanguageAdapter,
    LanguageAdapter,
    ModuleGenerationContext,
    TypeMappingContext,
)
from just_rust_it.adapters.registry import AdapterRegistry, create_default_registry

__all__ = [
    "AdapterRegistry",
    "BaseLanguageAdapter",
    "LanguageAdapter",
    "ModuleGenerationContext",
    "TypeMappingContext",
    "create_default_registry",
]
