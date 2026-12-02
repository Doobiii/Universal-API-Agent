"""Incremental sync (FR-7, FR-8, FR-9).

1. Walk the project, hash files (size+mtime short-circuit, then SHA-1).
2. Re-parse only files whose hash changed (facts cached in registry.json).
3. Re-run every adapter's resolver over all cached facts (cheap; needed
   because a change in one file can move endpoints defined in another).
4. Merge with imported specs, diff against the previous endpoints, save.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import PARSER_VERSION
from . import adapters as adapter_registry
from .adapters.base import ResolveContext
from .config import load_config
from .export import to_openapi
from .importer import SpecError, is_url, load_spec, spec_server_url, spec_to_endpoints
from .model import combine, diff_endpoints
from .store import load_registry, lock, project_dir, save_registry, write_json
from .walker import MANIFESTS, looks_minified, sha1_file, walk


@dataclass
class SyncReport:
    files_seen: int = 0
    parsed: int = 0
    reused: int = 0
    removed: int = 0
    endpoints: int = 0
    frameworks: list[str] = field(default_factory=list)
    diff: dict = field(default_factory=lambda: {"added": [], "removed": [], "changed": []})
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    duration_ms: int = 0


def _detect_frameworks(root: Path, files: dict, cfg: dict) -> list[str]:
    chosen = cfg.get("adapters", "auto")
    names = adapter_registry.available()
    if isinstance(chosen, list):
        return [n for n in chosen if n in names]
    found = set()
    for rel, entry in files.items():
        base = rel.rsplit("/", 1)[-1]
        if base not in MANIFESTS:
            continue
        try:
            text = entry.abs.read_text(encoding="utf-8", errors="replace").lower()
        except OSError:
            continue
        if base == "package.json" and '"express"' in text:
            found.add("express")
        if base in ("requirements.txt", "pyproject.toml", "setup.py", "setup.cfg", "Pipfile") and "fastapi" in text:
            found.add("fastapi")
    if not found:
        # No manifest says anything: fall back to the source files themselves.
        for rel, entry in files.items():
            if rel.endswith(".py") and "fastapi" not in found:
                if _file_mentions(entry.abs, ("fastapi",)):
                    found.add("fastapi")
            elif rel.endswith((".js", ".ts", ".mjs", ".cjs")) and "express" not in found:
                if _file_mentions(entry.abs, ("express",)):
                    found.add("express")
            if len(found) == len(names):
                break
    return [n for n in names if n in found]


def _file_mentions(path: Path, words: tuple[str, ...]) -> bool:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return any(w in text for w in words)


def _hash_entry(entry, old: dict | None) -> str:
    if old and old.get("size") == entry.size and old.get("mtime") == entry.mtime_ns and old.get("hash"):
        return old["hash"]
    return sha1_file(entry.abs)


def _refresh_imports(root: Path, cfg: dict, reg: dict, refresh_remote: bool, report: SyncReport) -> None:
    cached = {i["source"]: i for i in reg.get("imports", []) if isinstance(i, dict) and "source" in i}
    out = []
    for imp in cfg.get("imports", []):
        loc = imp.get("location") if isinstance(imp, dict) else imp
        if not loc:
            continue
        prev = cached.get(loc)
        if is_url(loc) and prev and not refresh_remote:
            out.append(prev)
            continue
        try:
            spec = load_spec(loc, root)
        except SpecError as e:
            if prev:
                report.warnings.append(f"{e} (using the copy fetched at {prev.get('fetchedAt')})")
                out.append(prev)
            else:
                report.warnings.append(str(e))
            continue
        digest = hashlib.sha1(json.dumps(spec, sort_keys=True).encode()).hexdigest()
        out.append({"source": loc, "fetchedAt": _now(), "hash": digest, "spec": spec})
    reg["imports"] = out


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sync(root: Path, *, full: bool = False, refresh_remote: bool = False) -> SyncReport:
    t0 = time.perf_counter()
    root = root.resolve()
    cfg = load_config(root)
    report = SyncReport()

    with lock(root):
        reg, notes = load_registry(root)
        report.notes.extend(notes)
        if full:
            reg["files"] = {}
        old_endpoints = reg.get("endpoints", [])
        old_files: dict = reg.get("files", {})

        files = walk(root, cfg.get("exclude"))
        report.files_seen = len(files)
        frameworks = _detect_frameworks(root, files, cfg)
        report.frameworks = frameworks

        adapters = {}
        for name in frameworks:
            try:
                adapters[name] = adapter_registry.load(name)
            except Exception as e:  # noqa: BLE001 - a broken adapter must not stop the sync
                report.warnings.append(f"Adapter {name!r} failed to load: {e}")
        by_suffix = {}
        for a in adapters.values():
            for s in a.extensions:
                by_suffix[s] = a

        new_files: dict[str, dict] = {}
        for rel, entry in files.items():
            suffix = "." + rel.rsplit(".", 1)[-1] if "." in rel.rsplit("/", 1)[-1] else ""
            adapter = by_suffix.get(suffix)
            if adapter is None or rel.endswith(".d.ts"):
                continue
            old = old_files.get(rel)
            try:
                digest = _hash_entry(entry, old)
            except OSError as e:
                report.warnings.append(f"{rel}: unreadable ({e})")
                continue
            if old and old.get("hash") == digest and old.get("adapter") == adapter.name:
                new_files[rel] = {**old, "size": entry.size, "mtime": entry.mtime_ns}
                report.reused += 1
                continue
            record = {"hash": digest, "adapter": adapter.name, "size": entry.size,
                      "mtime": entry.mtime_ns, "facts": None}
            try:
                text = entry.abs.read_text(encoding="utf-8", errors="replace")
            except OSError as e:
                report.warnings.append(f"{rel}: unreadable ({e})")
                continue
            if looks_minified(text) or not adapter.wants(rel, text):
                new_files[rel] = record
                continue
            try:
                facts = adapter.parse_file(rel, text)
                json.dumps(facts)  # must be cacheable
                record["facts"] = facts
                report.parsed += 1
            except Exception as e:  # noqa: BLE001 - NFR-7: one bad file never breaks the scan
                msg = f"{rel}: could not parse ({e.__class__.__name__}: {e})"
                if old and old.get("facts") is not None:
                    msg += "; keeping the previous version"
                    record["facts"] = old["facts"]
                    record["hash"] = None  # force a retry next time
                report.warnings.append(msg)
            new_files[rel] = record
        report.removed = len(set(old_files) - set(new_files))
        reg["files"] = new_files

        # Resolve per adapter.
        ctx = ResolveContext(root=root, all_files=set(files), read_text=_reader(root, files), config=cfg)
        endpoint_lists, components = [], {"schemas": {}, "securitySchemes": {}}
        unsupported, detected_port = [], None
        for name, adapter in adapters.items():
            facts = {rel: rec["facts"] for rel, rec in new_files.items()
                     if rec.get("adapter") == name and rec.get("facts") is not None}
            for rel, f in facts.items():
                for w in (f.get("warnings") or []) if isinstance(f, dict) else []:
                    report.warnings.append(w if w.startswith(rel) else f"{rel}: {w}")
            if not facts:
                continue
            try:
                res = adapter.resolve(facts, ctx)
            except Exception as e:  # noqa: BLE001
                report.warnings.append(f"Adapter {name!r} failed to resolve: {e.__class__.__name__}: {e}")
                continue
            endpoint_lists.append(res.endpoints)
            _merge_components(components, res.components, report.warnings, name)
            report.warnings.extend(res.warnings)
            unsupported.extend(res.unsupported)
            detected_port = detected_port or res.port

        # Imported specs: highest trust, merged first.
        _refresh_imports(root, cfg, reg, refresh_remote, report)
        import_lists = []
        for imp in reg["imports"]:
            try:
                eps, comps, warns = spec_to_endpoints(imp["spec"], imp["source"])
            except Exception as e:  # noqa: BLE001
                report.warnings.append(f"{imp['source']}: could not read spec ({e})")
                continue
            import_lists.append(eps)
            report.warnings.extend(warns)
            _merge_components(components, comps, report.warnings, imp["source"], prefer_new=True)

        endpoints = combine([*import_lists, *endpoint_lists])
        report.diff = diff_endpoints(old_endpoints, endpoints)
        report.endpoints = len(endpoints)

        reg.update({
            "parserVersion": PARSER_VERSION,
            "project": {"name": root.name, "frameworks": frameworks},
            "endpoints": endpoints,
            "components": components,
            "unsupported": unsupported,
            "warnings": report.warnings,
            "detectedPort": detected_port,
            "lastSyncAt": _now(),
        })
        save_registry(root, reg)

        if cfg.get("export", {}).get("openapi", True):
            write_json(project_dir(root) / "openapi.json", build_openapi(root, reg, cfg))

    report.duration_ms = int((time.perf_counter() - t0) * 1000)
    return report


def build_openapi(root: Path, reg: dict, cfg: dict, *, include_unmounted: bool = False) -> dict:
    servers = [t["url"] for t in cfg.get("targets", []) if not t.get("production")]
    for imp in reg.get("imports", []):
        u = spec_server_url(imp.get("spec", {}))
        if u and u not in servers:
            servers.append(u)
    title, version = reg.get("project", {}).get("name") or root.name, "0.0.0"
    for imp in reg.get("imports", []):
        info = imp.get("spec", {}).get("info") or {}
        if info.get("title"):
            title, version = info["title"], str(info.get("version") or version)
            break
    return to_openapi(reg.get("endpoints", []), reg.get("components", {}), title=title, version=version,
                      servers=servers or None, include_unmounted=include_unmounted)


def _merge_components(into: dict, new: dict, warnings: list[str], origin: str, prefer_new: bool = False) -> None:
    for kind in ("schemas", "securitySchemes"):
        for name, value in (new or {}).get(kind, {}).items():
            cur = into[kind].get(name)
            if cur is None or prefer_new:
                into[kind][name] = value
            elif cur != value:
                warnings.append(f"{origin}: component {kind}/{name} differs from another source; keeping the first")


def _reader(root: Path, files: dict):
    def read_text(rel: str) -> str | None:
        p = (root / rel).resolve()
        try:
            p.relative_to(root)
        except ValueError:
            return None
        if p.is_symlink() or not p.is_file() or p.stat().st_size > 1_000_000:
            return None
        try:
            return p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
    return read_text
