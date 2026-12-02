"""Find candidate source files and hash them.

Rules (PLAN.md §4, §8, §9.3):
* skip dependency, VCS, virtualenv and build directories early;
* honour .gitignore files (common subset: globs, dir/ patterns, anchored
  /patterns, ** and ! negation) plus config `exclude` globs;
* never follow symlinks (loops, escaping the root);
* skip big, generated and minified files.
"""

from __future__ import annotations

import fnmatch
import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path

SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "bower_components", ".venv", "venv", "env",
    ".env", "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", ".nox",
    "site-packages", "dist", "build", "out", ".next", ".nuxt", ".svelte-kit", ".turbo",
    "coverage", ".nyc_output", ".cache", ".parcel-cache", ".universal-api", "target",
    "vendor", ".idea", ".vscode", ".gradle", ".terraform", ".serverless", ".eggs",
}
# Files we may want even though they are not source (project manifests).
MANIFESTS = {
    "package.json", "tsconfig.json", "jsconfig.json", "requirements.txt", "pyproject.toml",
    "setup.py", "setup.cfg", "Pipfile",
}
SOURCE_SUFFIXES = {".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx", ".py"}
GENERATED_RE = re.compile(r"(\.min\.(js|mjs|cjs)$|\.bundle\.js$|\.d\.ts$|-lock\.json$|\.map$|_pb2\.py$)")
MAX_FILE_BYTES = 1_000_000


@dataclass
class FileEntry:
    rel: str          # POSIX path relative to root
    abs: Path
    size: int
    mtime_ns: int


class _Ignore:
    """A small .gitignore matcher. Patterns are evaluated last-match-wins."""

    def __init__(self) -> None:
        self.rules: list[tuple[str, re.Pattern, bool, bool]] = []  # (base, regex, negate, dir_only)

    def add_file(self, base: str, text: str) -> None:
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            negate = line.startswith("!")
            if negate:
                line = line[1:]
            dir_only = line.endswith("/")
            line = line.strip("/") if dir_only else line
            anchored = "/" in line.lstrip("/") or line.startswith("/")
            line = line.lstrip("/")
            if not line:
                continue
            rx = _glob_to_regex(line, anchored)
            self.rules.append((base, rx, negate, dir_only))

    def ignored(self, rel: str, is_dir: bool) -> bool:
        result = False
        for base, rx, negate, dir_only in self.rules:
            if dir_only and not is_dir:
                continue
            if base:
                if not rel.startswith(base + "/"):
                    continue
                sub = rel[len(base) + 1:]
            else:
                sub = rel
            if rx.match(sub):
                result = not negate
        return result


def _glob_to_regex(pat: str, anchored: bool) -> re.Pattern:
    out, i = [], 0
    while i < len(pat):
        c = pat[i]
        if pat.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
            continue
        if pat.startswith("/**", i) and i + 3 == len(pat):
            out.append("/.*")
            i += 3
            continue
        if pat.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        if c == "*":
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "[":
            j = pat.find("]", i)
            if j == -1:
                out.append(re.escape(c))
            else:
                out.append(pat[i:j + 1])
                i = j
        else:
            out.append(re.escape(c))
        i += 1
    body = "".join(out)
    prefix = "" if anchored else "(?:.*/)?"
    return re.compile(f"^{prefix}{body}(?:/.*)?$")


def walk(root: Path, exclude: list[str] | None = None) -> dict[str, FileEntry]:
    """Return {rel_path: FileEntry} for source files and manifests under root."""
    root = root.resolve()
    ignore = _Ignore()
    exclude = exclude or []
    found: dict[str, FileEntry] = {}

    def excluded(rel: str) -> bool:
        return any(fnmatch.fnmatch(rel, g) or fnmatch.fnmatch(rel + "/", g) for g in exclude)

    stack = [("", root)]
    while stack:
        base_rel, d = stack.pop()
        gi = d / ".gitignore"
        try:
            if gi.is_file() and not gi.is_symlink():
                ignore.add_file(base_rel, gi.read_text(errors="replace"))
        except OSError:
            pass
        try:
            entries = list(os.scandir(d))
        except OSError:
            continue
        for e in entries:
            rel = f"{base_rel}/{e.name}" if base_rel else e.name
            try:
                if e.is_symlink():
                    continue
                if e.is_dir(follow_symlinks=False):
                    if e.name in SKIP_DIRS or e.name.endswith(".egg-info"):
                        continue
                    if ignore.ignored(rel, True) or excluded(rel):
                        continue
                    stack.append((rel, Path(e.path)))
                    continue
                if not e.is_file(follow_symlinks=False):
                    continue
            except OSError:
                continue
            suffix = os.path.splitext(e.name)[1]
            if suffix not in SOURCE_SUFFIXES and e.name not in MANIFESTS:
                continue
            if GENERATED_RE.search(e.name):
                continue
            if ignore.ignored(rel, False) or excluded(rel):
                continue
            st = e.stat(follow_symlinks=False)
            if st.st_size > MAX_FILE_BYTES:
                continue
            found[rel] = FileEntry(rel, Path(e.path), st.st_size, st.st_mtime_ns)
    return dict(sorted(found.items()))


def sha1_file(path: Path) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def looks_minified(text: str) -> bool:
    """Heuristic for bundled/minified sources that slipped past the name filter."""
    if len(text) < 5000:
        return False
    lines = text.count("\n") + 1
    return len(text) / lines > 500
