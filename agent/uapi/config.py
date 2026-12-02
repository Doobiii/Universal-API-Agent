"""`.universal-api/config.json`: targets, excludes, adapters, imports, AI mode.

This file is meant to be committed. It must never hold secrets.
"""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlsplit

from .store import DIR_NAME, project_dir, write_json

CONFIG_VERSION = 1

# Written by `uapi init`. openapi.json is NOT ignored: committing it is the
# default so the contract is shareable through git (PLAN.md §14, decision 5).
GITIGNORE = """\
# uapi local cache and secrets: never commit
registry.json
registry.corrupt-*.json
sync.lock
history.db
secrets*
*.tmp
"""


def default_config() -> dict:
    return {
        "version": CONFIG_VERSION,
        "adapters": "auto",              # "auto" or a list, e.g. ["express"]
        "exclude": [],                   # extra globs, relative to the project root
        "imports": [],                   # [{"location": "openapi.yaml" | "http://..."}]
        "targets": [],                   # [{"name", "url", "production", "insecureTls"}]
        "ai": {"mode": "off"},           # off | local | cloud (P1)
        "export": {"openapi": True},     # write .universal-api/openapi.json on sync
    }


def load_config(root: Path) -> dict:
    path = project_dir(root) / "config.json"
    cfg = default_config()
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as e:
            raise SystemExit(f"{path}: invalid JSON ({e})")
        if isinstance(data, dict):
            cfg.update(data)
    return cfg


def save_config(root: Path, cfg: dict) -> None:
    write_json(project_dir(root) / "config.json", cfg)


def init_project(root: Path) -> tuple[dict, bool]:
    """Create .universal-api/ with config + .gitignore. Returns (config, created)."""
    d = project_dir(root)
    created = not (d / "config.json").exists()
    d.mkdir(parents=True, exist_ok=True)
    gi = d / ".gitignore"
    if not gi.exists():
        gi.write_text(GITIGNORE, encoding="utf-8")
    cfg = load_config(root)
    if created:
        save_config(root, cfg)
    return cfg, created


def normalize_target_url(url: str) -> str:
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"Target must be an http(s) URL, got {url!r}")
    if parts.username or parts.password:
        raise ValueError("Do not put credentials in the target URL; use the explorer's auth panel")
    path = parts.path.rstrip("/")
    return f"{parts.scheme}://{parts.netloc}{path}"


def is_local_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host in ("localhost", "127.0.0.1", "::1", "0.0.0.0") or host.endswith(".localhost")


def add_target(cfg: dict, url: str, name: str | None = None, *, production: bool = False,
               insecure_tls: bool = False) -> dict:
    url = normalize_target_url(url)
    name = name or ("local" if is_local_url(url) else urlsplit(url).hostname)
    targets = [t for t in cfg.get("targets", []) if t.get("name") != name and t.get("url") != url]
    t = {"name": name, "url": url, "production": production, "insecureTls": insecure_tls}
    cfg["targets"] = [*targets, t]
    return t


__all__ = ["DIR_NAME", "load_config", "save_config", "init_project", "add_target",
           "normalize_target_url", "is_local_url", "default_config"]
