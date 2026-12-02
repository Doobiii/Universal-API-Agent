"""FastAPI adapter: module + symbol resolution over cached facts.

Modules are located by file path only (no sys.path, no imports): relative
imports resolve against the importing file's package directory; absolute
imports are tried against every ancestor directory of the importing file, then
the project root and ``src/``.

A symbol is a tuple:
    ("module", file)            a module (file may be a virtual "<dir>/__init__.py")
    ("class", file, name)       class defined in file
    ("func", file, name)        function defined in file
    ("var", file, name)         module-level assignment in file
    ("value", file, expr)       an expression evaluated in file (class attribute default)
    ("ext", "dotted.name")      something from outside the project (fastapi, typing, ...)
"""

from __future__ import annotations

import posixpath
import re

MAX_LOOKUP_DEPTH = 24


class Index:
    def __init__(self, files: dict[str, dict], all_files: set[str]):
        self.facts = files
        self.paths = set(all_files) | set(files)
        self.dirs = {posixpath.dirname(p) for p in self.paths}
        for d in list(self.dirs):
            while d:
                d = posixpath.dirname(d)
                self.dirs.add(d)

    # -- modules -------------------------------------------------------------------

    def file_facts(self, file: str) -> dict:
        return self.facts.get(file) or {}

    def _module_at(self, base_dir: str, module: str | None) -> str | None:
        target = posixpath.join(base_dir, *module.split(".")) if module else base_dir
        if target + ".py" in self.paths:
            return target + ".py"
        init = posixpath.join(target, "__init__.py") if target else "__init__.py"
        if init in self.paths or (target in self.dirs and target):
            return init
        return None

    def resolve_module(self, from_file: str, module: str | None, level: int) -> str | None:
        if level > 0:
            base = posixpath.dirname(from_file)
            for _ in range(level - 1):
                base = posixpath.dirname(base)
            return self._module_at(base, module)
        if not module:
            return None
        for root in self._roots(from_file):
            found = self._module_at(root, module)
            if found:
                return found
        return None

    @staticmethod
    def _roots(from_file: str) -> list[str]:
        roots, d = [], posixpath.dirname(from_file)
        while d:
            roots.append(d)
            d = posixpath.dirname(d)
        roots += ["", "src"]
        return roots

    def submodule(self, module_file: str, name: str) -> str | None:
        if not module_file.endswith("__init__.py"):
            return None
        return self._module_at(posixpath.dirname(module_file), name)

    def module_name(self, file: str) -> str:
        """Dotted module name: app/routers/users.py -> app.routers.users."""
        path = file[:-3] if file.endswith(".py") else file
        if path.endswith("/__init__") or path == "__init__":
            path = posixpath.dirname(path)
        # The module root is the parent of the outermost package (dir with __init__.py).
        root = d = posixpath.dirname(file)
        while d and posixpath.join(d, "__init__.py") in self.paths:
            root = d = posixpath.dirname(d)
        if root and path.startswith(root + "/"):
            path = path[len(root) + 1:]
        return path.replace("/", ".") or "__init__"

    # -- symbols -------------------------------------------------------------------

    def lookup(self, file: str, name: str | None, depth: int = 0):
        if not name or depth > MAX_LOOKUP_DEPTH:
            return None
        first, *rest = name.split(".")
        sym = self.lookup_local(file, first, depth + 1)
        for part in rest:
            if sym is None:
                return None
            sym = self.attr(sym, part, depth + 1)
        return sym

    def lookup_local(self, file: str, name: str, depth: int = 0):
        if depth > MAX_LOOKUP_DEPTH:
            return None
        f = self.file_facts(file)
        if name in f.get("classes", {}):
            return ("class", file, name)
        if name in f.get("functions", {}):
            return ("func", file, name)
        if name in f.get("assigns", {}):
            return ("var", file, name)
        for imp in reversed(f.get("imports", [])):
            sym = self._from_import(file, imp, name, depth)
            if sym is not None:
                return sym
        return None

    def _from_import(self, file: str, imp: dict, name: str, depth: int):
        module, level = imp.get("module"), imp.get("level", 0)
        if imp.get("plain"):
            asname = imp.get("asname")
            if asname == name:
                return self._module_sym(file, module, 0)
            if not asname and module and module.split(".")[0] == name:
                return self._module_sym(file, name, 0)
            return None
        for orig, alias in imp.get("names", []):
            if alias != name or orig == "*":
                continue
            mod_file = self.resolve_module(file, module, level)
            if mod_file is None:
                return ("ext", f"{module}.{orig}") if level == 0 and module else None
            if mod_file == file:
                return None
            sym = self.lookup_local(mod_file, orig, depth + 1)
            if sym is not None:
                return sym
            sub = self.submodule(mod_file, orig)
            return ("module", sub) if sub else None
        # star imports: best effort
        for orig, _ in imp.get("names", []):
            if orig == "*":
                mod_file = self.resolve_module(file, module, level)
                if mod_file and mod_file != file:
                    return self.lookup_local(mod_file, name, depth + 1)
        return None

    def _module_sym(self, file: str, module: str | None, level: int):
        mod_file = self.resolve_module(file, module, level)
        if mod_file:
            return ("module", mod_file)
        return ("ext", module) if module else None

    def attr(self, sym, part: str, depth: int = 0):
        if depth > MAX_LOOKUP_DEPTH or sym is None:
            return None
        kind = sym[0]
        if kind == "module":
            found = self.lookup_local(sym[1], part, depth + 1)
            if found is not None:
                return found
            sub = self.submodule(sym[1], part)
            return ("module", sub) if sub else None
        if kind == "ext":
            return ("ext", f"{sym[1]}.{part}")
        if kind == "class":
            return self._class_attr(sym[1], sym[2], part)
        if kind == "var":
            value = self.file_facts(sym[1])["assigns"][sym[2]]["value"]
            if "n" in value:
                return self.attr(self.lookup(sym[1], value["n"], depth + 1), part, depth + 1)
            if "call" in value:
                cls = self.lookup(sym[1], value["call"], depth + 1)
                if cls and cls[0] == "class":
                    return self._class_attr(cls[1], cls[2], part)
        return None

    def _class_attr(self, file: str, cls_name: str, part: str):
        cls = self.file_facts(file).get("classes", {}).get(cls_name, {})
        if part in cls.get("attrs", {}):
            return ("value", file, cls["attrs"][part])
        for fld in cls.get("fields", []):
            if fld["name"] == part and fld.get("default") is not None:
                return ("value", file, fld["default"])
        for base in cls.get("bases", []):
            b = self.lookup(file, base.get("n")) if base else None
            if b and b[0] == "class" and b != ("class", file, cls_name):
                found = self._class_attr(b[1], b[2], part)
                if found:
                    return found
        return None

    def deref(self, sym, depth: int = 0):
        """Follow `a = b` aliases to the defining symbol."""
        while sym and sym[0] == "var" and depth < MAX_LOOKUP_DEPTH:
            value = self.file_facts(sym[1])["assigns"][sym[2]]["value"]
            if "n" not in value:
                return sym
            nxt = self.lookup(sym[1], value["n"], depth + 1)
            if nxt is None:
                return sym
            sym, depth = nxt, depth + 1
        return sym

    def lookup_expr(self, file: str, e: dict | None):
        if not e or "n" not in e:
            return None
        return self.deref(self.lookup(file, e["n"]))

    def call_class_name(self, file: str, value: dict) -> str | None:
        """For `x = Foo(...)`, the class name Foo resolves to (last segment)."""
        if "call" not in value:
            return None
        sym = self.lookup(file, value["call"])
        if sym and sym[0] == "ext":
            return sym[1].rsplit(".", 1)[-1]
        if sym and sym[0] == "class":
            return sym[2]
        return value["call"].rsplit(".", 1)[-1] if value["call"] else None

    def var_value(self, sym) -> tuple[str, dict] | None:
        """(file, expr) for a var/value symbol."""
        if not sym:
            return None
        if sym[0] == "var":
            return sym[1], self.file_facts(sym[1])["assigns"][sym[2]]["value"]
        if sym[0] == "value":
            return sym[1], sym[2]
        return None

    # -- constant evaluation ----------------------------------------------------------

    def eval_const(self, file: str, e: dict | None, depth: int = 0):
        """Evaluate a literal-ish expression. Returns _MISSING when not static."""
        if e is None or depth > MAX_LOOKUP_DEPTH:
            return MISSING
        if "c" in e:
            return e["c"]
        if "fstr" in e:
            parts = [self.eval_const(file, p, depth + 1) for p in e["fstr"]]
            if any(p is MISSING for p in parts):
                return MISSING
            return "".join(str(p) for p in parts)
        if "op" in e and e["op"] == "Add":
            left, right = self.eval_const(file, e["l"], depth + 1), self.eval_const(file, e["r"], depth + 1)
            if left is MISSING or right is MISSING:
                return MISSING
            try:
                return left + right
            except TypeError:
                return MISSING
        if "list" in e:
            items = [self.eval_const(file, x, depth + 1) for x in e["list"]]
            return MISSING if any(i is MISSING for i in items) else items
        if "dict" in e:
            out = {}
            for k, v in e["dict"]:
                kv, vv = self.eval_const(file, k, depth + 1), self.eval_const(file, v, depth + 1)
                if kv is MISSING or vv is MISSING or not isinstance(kv, (str, int, float, bool)):
                    return MISSING
                out[str(kv)] = vv
            return out
        if "n" in e:
            m = _STATUS_RE.search(e["n"])
            if m and e["n"].split(".")[-1].startswith("HTTP_"):
                return int(m.group(1))
            sym = self.lookup(file, e["n"], depth + 1)
            fv = self.var_value(sym)
            if fv:
                return self.eval_const(fv[0], fv[1], depth + 1)
        return MISSING

    def eval_str(self, file: str, e: dict | None) -> str | None:
        v = self.eval_const(file, e)
        return v if isinstance(v, str) else None


class _Missing:
    def __repr__(self) -> str:
        return "MISSING"


MISSING = _Missing()
_STATUS_RE = re.compile(r"HTTP_(\d{3})")
