"""Express (JavaScript/TypeScript) static discovery adapter (PLAN.md §7.2).

Parsing is done with tree-sitter and never executes project code.
``express_parse`` produces per-file facts; ``express_resolve`` links them
into endpoints.
"""

from __future__ import annotations

import re

from . import express_parse, express_resolve
from .base import ResolveContext, ResolveResult

_RELEVANT = re.compile(r"\brequire\s*\(|\bimport\b|\bexport\b|\bexports\b|\.(get|post|put|patch|delete|all|use|route|listen)\s*\(")


class ExpressAdapter:
    name = "express"
    extensions = (".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx")

    def wants(self, rel_path: str, text: str) -> bool:
        """Any JS/TS source that could take part in routing (barrels and
        controllers included). Declaration files and vendored/build output are skipped."""
        if not rel_path.endswith(self.extensions):
            return False
        if re.search(r"\.d\.[mc]?ts$", rel_path) or rel_path.endswith((".min.js",)):
            return False
        parts = rel_path.split("/")
        if any(p in ("node_modules", "dist", "build", ".next", "coverage") for p in parts[:-1]):
            return False
        return bool(_RELEVANT.search(text))

    def parse_file(self, rel_path: str, text: str) -> dict:
        return express_parse.parse_file(rel_path, text)

    def resolve(self, files: dict[str, dict], ctx: ResolveContext) -> ResolveResult:
        return express_resolve.resolve(files, ctx)
