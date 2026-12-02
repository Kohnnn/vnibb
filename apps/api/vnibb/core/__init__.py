"""
Core module - Application infrastructure and configuration.

Submodule re-exports are resolved on first attribute access so importing only
an exception (or another lightweight submodule) does not initialize settings,
the database engine or the cache client.
"""

from importlib import import_module

__all__ = [
    "settings",
    "get_db",
    "engine",
    "Base",
    "redis_client",
    "VniBBException",
    "ProviderError",
    "DataNotFoundError",
]

_EXPORTS = {
    "settings": ("vnibb.core.config", "settings"),
    "get_db": ("vnibb.core.database", "get_db"),
    "engine": ("vnibb.core.database", "engine"),
    "Base": ("vnibb.core.database", "Base"),
    "redis_client": ("vnibb.core.cache", "redis_client"),
    "VniBBException": ("vnibb.core.exceptions", "VniBBException"),
    "ProviderError": ("vnibb.core.exceptions", "ProviderError"),
    "DataNotFoundError": ("vnibb.core.exceptions", "DataNotFoundError"),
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
