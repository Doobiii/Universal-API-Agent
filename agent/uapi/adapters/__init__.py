"""Framework adapters. Each one owns a set of file suffixes (disjoint)."""

from __future__ import annotations

import importlib

from .base import Adapter, ResolveContext, ResolveResult

# name -> (module, class). Imported lazily so one broken adapter never stops the others.
_ADAPTERS = {
    "express": ("uapi.adapters.express", "ExpressAdapter"),
    "fastapi": ("uapi.adapters.fastapi", "FastAPIAdapter"),
}


def available() -> list[str]:
    return list(_ADAPTERS)


def load(name: str) -> Adapter:
    mod, cls = _ADAPTERS[name]
    return getattr(importlib.import_module(mod), cls)()


__all__ = ["Adapter", "ResolveContext", "ResolveResult", "available", "load"]
