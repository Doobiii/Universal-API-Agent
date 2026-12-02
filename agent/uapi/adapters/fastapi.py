"""FastAPI static-discovery adapter (PLAN.md §7.3).

Never imports or runs project code: ``parse_file`` uses ``ast.parse`` only
(see fastapi_parse), ``resolve`` works on the cached facts (fastapi_resolve).
"""

from __future__ import annotations

import re

from .base import ResolveContext, ResolveResult
from .fastapi_parse import parse_source
from .fastapi_resolve import resolve

# Any Python file that imports something, defines a class, or assigns at module
# level may matter for resolution (models, re-exports, settings, dependencies).
_INTERESTING = re.compile(r"^\s*(?:import\s|from\s|class\s|[A-Za-z_]\w*\s*[:=])", re.M)


class FastAPIAdapter:
    name = "fastapi"
    extensions = (".py",)

    def wants(self, rel_path: str, text: str) -> bool:
        if rel_path.endswith("__init__.py"):
            return True
        return bool(_INTERESTING.search(text))

    def parse_file(self, rel_path: str, text: str) -> dict:
        return parse_source(rel_path, text)

    def resolve(self, files: dict[str, dict], ctx: ResolveContext) -> ResolveResult:
        return resolve(files, ctx)
