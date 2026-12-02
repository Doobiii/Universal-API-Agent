"""Adapter interface.

Discovery is split in two so incremental sync stays correct (PLAN.md §4):

* ``parse_file`` turns ONE file into **facts**. It must be a pure function of
  (rel_path, text): no other file reads, no imports of project code, no
  network. Its result is cached in registry.json keyed by the file's SHA-1,
  so it must be JSON-serializable (dicts, lists, str, int, float, bool, None).
  On a syntax problem it should still return what it can and put messages in
  ``facts["warnings"]``; raising is allowed and becomes a warning for the file
  (the previous facts for that file are kept).

* ``resolve`` combines the cached facts of ALL files owned by the adapter into
  endpoints. It re-runs on every sync (cheap, it works on facts only). It may
  read small project config files (tsconfig.json, package.json,
  pyproject.toml) via ``ctx.read_text`` but never source files directly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Protocol


@dataclass
class ResolveContext:
    root: Path
    # Every file path (POSIX, relative to root) the walker saw, including files
    # this adapter did not parse. Useful for module resolution.
    all_files: set[str]
    # Reads a project file (relative path) as text; returns None if missing,
    # too big, or outside the root.
    read_text: Callable[[str], str | None]
    config: dict = field(default_factory=dict)


@dataclass
class ResolveResult:
    endpoints: list[dict] = field(default_factory=list)       # see uapi.model
    components: dict = field(default_factory=dict)            # {"schemas": {...}, "securitySchemes": {...}}
    warnings: list[str] = field(default_factory=list)         # project-level warnings, "file:line: message"
    unsupported: list[dict] = field(default_factory=list)     # [{"kind": "graphql"|"websocket"|..., "file", "line", "detail"}]
    port: int | None = None                                   # detected listen port, if any


class Adapter(Protocol):
    name: str                      # "express" | "fastapi"
    extensions: tuple[str, ...]    # file suffixes this adapter owns, e.g. (".py",)

    def wants(self, rel_path: str, text: str) -> bool:
        """Cheap pre-filter: should this file be parsed at all?"""

    def parse_file(self, rel_path: str, text: str) -> dict:
        """Facts for one file (JSON-serializable)."""

    def resolve(self, files: dict[str, dict], ctx: ResolveContext) -> ResolveResult:
        """files: {rel_path: facts} for every file this adapter parsed."""
