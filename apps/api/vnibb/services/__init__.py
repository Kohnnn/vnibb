"""
Services module - Business logic and data orchestration.

Submodule re-exports are resolved on first attribute access so importing one
service module does not initialize the cache, settings or database engine.
"""

from importlib import import_module

__all__ = ["FallbackResolver", "CacheManager", "CacheResult"]

_EXPORTS = {
    "FallbackResolver": ("vnibb.services.fallback_resolver", "FallbackResolver"),
    "CacheManager": ("vnibb.services.cache_manager", "CacheManager"),
    "CacheResult": ("vnibb.services.cache_manager", "CacheResult"),
}


def __getattr__(name: str):
    try:
        module_name, attribute = _EXPORTS[name]
    except KeyError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    value = getattr(import_module(module_name), attribute)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__))
