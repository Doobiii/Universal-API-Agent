"""The local registry: `<project>/.universal-api/` (PLAN.md §6).

All writes are atomic (temp file + rename). A lock file stops `uapi sync`
and a running explorer from writing at the same time.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from . import FORMAT_VERSION, PARSER_VERSION

DIR_NAME = ".universal-api"
LOCK_STALE_SECONDS = 600


class LockError(RuntimeError):
    pass


def project_dir(root: Path) -> Path:
    return root / DIR_NAME


def find_root(start: Path) -> Path | None:
    """Walk up from `start` to the nearest directory holding .universal-api/."""
    cur = start.resolve()
    for d in (cur, *cur.parents):
        if (d / DIR_NAME / "config.json").is_file():
            return d
    return None


def write_json(path: Path, data, *, indent: int | None = 2) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=indent, ensure_ascii=False, sort_keys=False)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def empty_registry(name: str) -> dict:
    return {
        "formatVersion": FORMAT_VERSION,
        "parserVersion": PARSER_VERSION,
        "project": {"name": name, "frameworks": []},
        "files": {},
        "imports": [],
        "endpoints": [],
        "components": {"schemas": {}, "securitySchemes": {}},
        "unsupported": [],
        "warnings": [],
        "detectedPort": None,
        "aiCache": {},
        "lastSyncAt": None,
    }


def load_registry(root: Path) -> tuple[dict, list[str]]:
    """Load registry.json. Returns (registry, notes).

    A corrupt file is backed up and replaced by an empty registry; a
    format/parser version mismatch drops the cached facts (full rescan).
    """
    path = project_dir(root) / "registry.json"
    notes: list[str] = []
    if not path.exists():
        return empty_registry(root.name), notes
    try:
        reg = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(reg, dict):
            raise ValueError("not an object")
    except (ValueError, OSError) as e:
        backup = path.with_name(f"registry.corrupt-{int(time.time())}.json")
        try:
            os.replace(path, backup)
        except OSError:
            pass
        notes.append(f"registry.json was unreadable ({e}); backed up to {backup.name}, doing a full rescan")
        return empty_registry(root.name), notes
    if reg.get("formatVersion") != FORMAT_VERSION:
        notes.append("Registry format changed; doing a full rescan")
        fresh = empty_registry(root.name)
        fresh["imports"] = reg.get("imports", []) if isinstance(reg.get("imports"), list) else []
        return fresh, notes
    if reg.get("parserVersion") != PARSER_VERSION:
        notes.append("Parser upgraded; doing a full rescan")
        reg["files"] = {}
        reg["parserVersion"] = PARSER_VERSION
    base = empty_registry(root.name)
    base.update(reg)
    return base, notes


def save_registry(root: Path, reg: dict) -> None:
    # Compact: registry.json is a cache, not meant for review.
    write_json(project_dir(root) / "registry.json", reg, indent=None)


@contextmanager
def lock(root: Path, *, wait_seconds: float = 10.0):
    path = project_dir(root) / "sync.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            break
        except FileExistsError:
            if _stale(path):
                try:
                    os.unlink(path)
                except OSError:
                    pass
                continue
            if time.monotonic() > deadline:
                raise LockError(f"Another uapi process is syncing ({path}). Try again shortly.")
            time.sleep(0.1)
    try:
        yield
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _stale(path: Path) -> bool:
    try:
        age = time.time() - path.stat().st_mtime
        pid = int(path.read_text().strip() or "0")
    except (OSError, ValueError):
        return True
    if age > LOCK_STALE_SECONDS:
        return True
    if pid <= 0:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False
