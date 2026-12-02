"""Normalized endpoint model shared by importers, adapters, exporter and UI.

An endpoint is a plain JSON-serializable dict (it is stored as-is in
registry.json):

    {
      "id": "POST /api/users",              # METHOD + OpenAPI-style path
      "method": "POST",
      "path": "/api/users",
      "summary": str | None,
      "description": str | None,
      "tags": [str],
      "operationId": str | None,
      "deprecated": bool,
      "source": {"adapter": "express"|"fastapi"|"openapi", "file": str|None,
                 "line": int|None, "location": str|None},
      "sources": [source, ...],             # every source merged into this one
      "auth": {"required": bool, "schemes": [str], "provenance": P} | None,
      "parameters": [{"name", "in", "required", "schema", "description"?,
                      "provenance"}],
      "requestBody": {"contentType", "required", "schema", "provenance"} | None,
      "responses": {"201": {"description"?, "contentType"?, "schema"?,
                            "provenance"}},
      "mounted": bool,                      # False = router never mounted
      "conditional": bool,                  # registered inside an if/loop
      "service": str | None,                # monorepo: which app it belongs to
      "warnings": [str],
    }

Provenance P is one of PROVENANCE. Schemas are JSON Schema 2020-12 (OpenAPI
3.1 dialect) and may use {"$ref": "#/components/schemas/Name"}.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from typing import Any, Iterable

METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE")

# Order of trust, highest first (PLAN.md §7.1).
PROVENANCE = ("declared", "inferred", "observed", "ai")
_TRUST = {"spec": 0, "declared": 1, "inferred": 2, "observed": 3, "ai": 4}

_PARAM_RE = re.compile(r"\{[^}/]+\}")


def endpoint_id(method: str, path: str) -> str:
    return f"{method.upper()} {path}"


def new_endpoint(method: str, path: str, *, source: dict | None = None, **fields: Any) -> dict:
    method = method.upper()
    ep = {
        "id": endpoint_id(method, path),
        "method": method,
        "path": path,
        "summary": None,
        "description": None,
        "tags": [],
        "operationId": None,
        "deprecated": False,
        "source": source or {},
        "sources": [source] if source else [],
        "auth": None,
        "parameters": [],
        "requestBody": None,
        "responses": {},
        "mounted": True,
        "conditional": False,
        "service": None,
        "warnings": [],
    }
    ep.update(fields)
    return ep


def join_paths(*parts: str | None) -> str:
    """Join route prefixes: join_paths('/api', '/users/', '/{id}') -> '/api/users/{id}'."""
    segs: list[str] = []
    for p in parts:
        if not p:
            continue
        segs.extend(s for s in p.split("/") if s)
    out = "/" + "/".join(segs)
    # Preserve a meaningful trailing slash on the final part (FastAPI allows it).
    last = next((p for p in reversed(parts) if p), "")
    if last.endswith("/") and out != "/" and len(last) > 1:
        out += "/"
    return out


def path_key(path: str) -> str:
    """Comparison key: param names ignored, trailing slash and case normalized."""
    p = _PARAM_RE.sub("{}", path).rstrip("/") or "/"
    return p.lower()


def match_key(ep: dict) -> str:
    return f"{ep['method']} {path_key(ep['path'])}"


def path_params(path: str) -> list[str]:
    return [m.group(0)[1:-1] for m in _PARAM_RE.finditer(path)]


def ensure_path_params(ep: dict, provenance: str = "declared") -> None:
    """Every {x} in the path must have a path parameter (OpenAPI requirement)."""
    have = {p["name"] for p in ep["parameters"] if p["in"] == "path"}
    for name in path_params(ep["path"]):
        if name not in have:
            ep["parameters"].append(
                {"name": name, "in": "path", "required": True,
                 "schema": {"type": "string"}, "provenance": provenance}
            )


# ---------------------------------------------------------------------------
# Merging endpoints that came from several sources (PLAN.md §7.1)
# ---------------------------------------------------------------------------

def _trust(item: dict | None, default_source_rank: int) -> int:
    if not item:
        return 99
    prov = item.get("provenance")
    if prov in _TRUST:
        return _TRUST[prov]
    return default_source_rank


def _source_rank(ep: dict) -> int:
    return 0 if ep.get("source", {}).get("adapter") == "openapi" else 2


def merge_endpoints(a: dict, b: dict) -> dict:
    """Merge two descriptions of the same endpoint field by field.

    Imported specs outrank static analysis; within static analysis
    `declared` outranks `inferred` outranks `ai`.
    """
    ra, rb = _source_rank(a), _source_rank(b)
    hi, lo = (a, b) if ra <= rb else (b, a)
    out = copy.deepcopy(hi)

    for key in ("summary", "description", "operationId"):
        if not out.get(key) and lo.get(key):
            out[key] = lo[key]
    out["tags"] = list(dict.fromkeys([*hi.get("tags", []), *lo.get("tags", [])]))
    out["deprecated"] = bool(hi.get("deprecated") or lo.get("deprecated"))

    if _trust(lo.get("auth"), _source_rank(lo)) < _trust(hi.get("auth"), _source_rank(hi)):
        out["auth"] = copy.deepcopy(lo["auth"])

    params = {(p["in"], p["name"]): p for p in out["parameters"]}
    for p in lo.get("parameters", []):
        k = (p["in"], p["name"])
        if k not in params or _trust(p, _source_rank(lo)) < _trust(params[k], _source_rank(hi)):
            params[k] = copy.deepcopy(p)
    # Path params are named by the higher-trust path; drop lo's differently-named ones.
    hi_path = set(path_params(out["path"]))
    out["parameters"] = [p for p in params.values() if p["in"] != "path" or p["name"] in hi_path]

    if _trust(lo.get("requestBody"), _source_rank(lo)) < _trust(out.get("requestBody"), _source_rank(hi)):
        out["requestBody"] = copy.deepcopy(lo["requestBody"])

    for code, r in lo.get("responses", {}).items():
        mine = out["responses"].get(code)
        if mine is None or _trust(r, _source_rank(lo)) < _trust(mine, _source_rank(hi)):
            out["responses"][code] = copy.deepcopy(r)
        elif not mine.get("schema") and r.get("schema"):
            out["responses"][code] = {**mine, "schema": copy.deepcopy(r["schema"]),
                                      "provenance": r.get("provenance", mine.get("provenance"))}

    out["sources"] = _dedupe_sources([*hi.get("sources", []), *lo.get("sources", [])])
    out["warnings"] = list(dict.fromkeys([*hi.get("warnings", []), *lo.get("warnings", [])]))
    out["mounted"] = bool(hi.get("mounted", True) or lo.get("mounted", True))
    out["conditional"] = bool(hi.get("conditional") and lo.get("conditional"))
    return out


def _dedupe_sources(sources: Iterable[dict]) -> list[dict]:
    seen, out = set(), []
    for s in sources:
        k = json.dumps(s, sort_keys=True)
        if k not in seen:
            seen.add(k)
            out.append(s)
    return out


def combine(endpoint_lists: Iterable[list[dict]]) -> list[dict]:
    """Combine endpoints from all sources; merge duplicates by method+path key.

    Duplicates from *static* sources (same method+path registered twice in
    code) are kept as one endpoint, flagged as shadowed.
    """
    by_key: dict[str, dict] = {}
    order: list[str] = []
    for lst in endpoint_lists:
        for ep in lst:
            k = match_key(ep)
            if k not in by_key:
                by_key[k] = copy.deepcopy(ep)
                order.append(k)
                continue
            prev = by_key[k]
            both_static = _source_rank(prev) == 2 and _source_rank(ep) == 2
            if both_static and prev.get("mounted") and ep.get("mounted"):
                first = prev.get("source", {})
                where = f"{first.get('file')}:{first.get('line')}"
                second = ep.get("source", {})
                prev.setdefault("warnings", []).append(
                    f"Also registered at {second.get('file')}:{second.get('line')}; "
                    f"shadowed: first registration ({where}) wins"
                )
                prev["sources"] = _dedupe_sources([*prev.get("sources", []), *ep.get("sources", [])])
            else:
                by_key[k] = merge_endpoints(prev, ep)
    return sorted((by_key[k] for k in order), key=lambda e: (e["path"], METHODS.index(e["method"]) if e["method"] in METHODS else 99))


# ---------------------------------------------------------------------------
# Diffing (FR-9)
# ---------------------------------------------------------------------------

_VOLATILE = {"source", "sources", "warnings"}


def fingerprint(ep: dict) -> str:
    stable = {k: v for k, v in ep.items() if k not in _VOLATILE}
    return hashlib.sha1(json.dumps(stable, sort_keys=True, default=str).encode()).hexdigest()


def diff_endpoints(old: list[dict], new: list[dict]) -> dict:
    o = {e["id"]: e for e in old}
    n = {e["id"]: e for e in new}
    added = sorted(k for k in n if k not in o)
    removed = sorted(k for k in o if k not in n)
    changed = sorted(k for k in n if k in o and fingerprint(n[k]) != fingerprint(o[k]))
    return {"added": added, "removed": removed, "changed": changed}
