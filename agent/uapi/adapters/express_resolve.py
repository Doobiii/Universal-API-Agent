"""Express adapter, part 2: combine per-file facts into endpoints.

Steps:
1. Evaluate refs lazily across files (imports, require, exports, constants)
   into a few value kinds (see ``_Resolver.ev``).
2. Attach every registration (`x.get`, `x.use`) to the app/router *instance*
   it targets. Registrations on a function parameter (`module.exports =
   (app) => app.get(...)`) are attached through the calls that pass an
   instance in (`require('./routes')(app)`).
3. Walk the mount tree from each root app, in source order, carrying the
   prefix, auth scopes and the conditional flag; then walk routers nobody
   mounted (``mounted: False``).
"""

from __future__ import annotations

import http
import json
import posixpath
import re

from ..model import ensure_path_params, join_paths, new_endpoint
from .base import ResolveContext, ResolveResult

ADAPTER = "express"
SOURCE_EXTS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
ALL_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")

MAX_EVAL_DEPTH = 40
MAX_MOUNT_DEPTH = 32
MAX_EXPORT_HOPS = 16

AUTH_RE = re.compile(r"auth|jwt|passport|token|verify|protect|login|session|guard|ensure.*(user|logged)", re.I)
NOT_AUTH_RE = re.compile(r"route|router|controller|passport\.(initialize|session)$", re.I)
NOT_AUTH_PKGS = {"express-session", "cookie-session", "cookie-parser", "csurf", "cors", "helmet"}

UNKNOWN = ("?",)

# Value kinds produced by _Resolver.ev:
#   ("str", s) ("num", n) ("bool", b) ("null",) ("regex", src)
#   ("obj", file, props) ("arr", file, items)        props/items are refs in `file`
#   ("fn", file, hid)  ("inst", key)  ("mod", file)  ("ext", package, member)
#   ("param", file, hid, index)  UNKNOWN


def resolve(files: dict[str, dict], ctx: ResolveContext) -> ResolveResult:
    return _Resolver(files, ctx).run()


# ---------------------------------------------------------------------------
# Express path syntax -> OpenAPI
# ---------------------------------------------------------------------------

_PARAM_TOKEN = re.compile(r":([A-Za-z_$][\w$]*)(\((?:\\.|[^)])*\))?(\?)?")


def convert_path(raw: str) -> tuple[str, list[str], bool]:
    """('/users/:id?' ) -> ('/users/{id}', notes, ok). ok=False: kept raw (wildcard/regex)."""
    notes: list[str] = []
    path = raw
    # Express 5 optional groups: /users{/:id}
    if re.search(r"\{[^}]*:[^}]*\}", path):
        for group in re.findall(r"\{([^}]*)\}", path):
            for name in re.findall(r":([A-Za-z_$][\w$]*)", group):
                notes.append(f"path parameter '{name}' is optional in Express")
        path = re.sub(r"\{([^}]*)\}", r"\1", path)

    def repl(m: re.Match) -> str:
        name, regex, optional = m.group(1), m.group(2), m.group(3)
        if regex:
            notes.append(f"path parameter '{name}' is constrained by {regex}")
        if optional:
            notes.append(f"path parameter '{name}' is optional in Express")
        return "{" + name + "}"

    path = _PARAM_TOKEN.sub(repl, path)
    if re.search(r"[*?+()]", path):
        return raw, notes, False
    return path, notes, True


def tags_for(path: str) -> list[str]:
    for seg in path.split("/"):
        if not seg or seg.startswith("{") or seg.lower() in ("api", "rest") or re.fullmatch(r"v\d+(\.\d+)?", seg):
            continue
        return [seg]
    return []


# ---------------------------------------------------------------------------
# tsconfig / module resolution
# ---------------------------------------------------------------------------

def parse_jsonc(text: str) -> dict:
    """Parse JSON with // and /* */ comments and trailing commas (tsconfig style)."""
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            out.append(text[i:j + 1])
            i = j + 1
        elif text.startswith("//", i):
            while i < n and text[i] != "\n":
                i += 1
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
        else:
            out.append(ch)
            i += 1
    cleaned = re.sub(r",(\s*[}\]])", r"\1", "".join(out))
    try:
        data = json.loads(cleaned)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


class _Modules:
    """Resolves import specifiers to parsed files (relative, index, tsconfig paths)."""

    def __init__(self, files: dict[str, dict], ctx: ResolveContext):
        self.files = files
        self.ctx = ctx
        self.cache: dict[tuple[str, str], str | None] = {}
        self.tsconfigs: dict[str, dict | None] = {}

    def resolve(self, from_file: str, spec: str) -> str | None:
        """Parsed file for `spec`, or None (external package / unknown)."""
        key = (posixpath.dirname(from_file), spec)
        if key not in self.cache:
            self.cache[key] = self._resolve(from_file, spec)
        return self.cache[key]

    def _resolve(self, from_file: str, spec: str) -> str | None:
        if spec.startswith("."):
            return self._probe(posixpath.join(posixpath.dirname(from_file), spec))
        if spec.startswith("/"):
            return None
        cfg = self._tsconfig_for(posixpath.dirname(from_file))
        if not cfg:
            return None
        for pattern, targets in cfg["paths"].items():
            star = pattern.find("*")
            if star < 0:
                matched = spec == pattern
                rest = ""
            else:
                pre, post = pattern[:star], pattern[star + 1:]
                matched = spec.startswith(pre) and spec.endswith(post) and len(spec) >= len(pre) + len(post)
                rest = spec[len(pre):len(spec) - len(post)] if matched else ""
            if not matched:
                continue
            for target in targets if isinstance(targets, list) else []:
                found = self._probe(posixpath.join(cfg["base"], str(target).replace("*", rest)))
                if found:
                    return found
        if cfg["has_base_url"]:
            return self._probe(posixpath.join(cfg["base"], spec))
        return None

    def _probe(self, path: str) -> str | None:
        path = posixpath.normpath(path)
        if path.startswith("..") or path.startswith("/"):
            return None
        path = "" if path == "." else path
        candidates = [path] if path.endswith(SOURCE_EXTS) else []
        stem, ext = posixpath.splitext(path)
        if ext in (".js", ".jsx", ".mjs", ".cjs"):       # TS ESM imports './x.js' for './x.ts'
            candidates += [stem + e for e in (".ts", ".tsx", ".mts", ".cts")]
        candidates += [path + e for e in SOURCE_EXTS]
        candidates += [posixpath.join(path, "index" + e) for e in SOURCE_EXTS]
        for c in candidates:
            if c in self.files:
                return c
        return None

    def _tsconfig_for(self, directory: str) -> dict | None:
        if directory in self.tsconfigs:
            return self.tsconfigs[directory]
        result = None
        for name in ("tsconfig.json", "jsconfig.json"):
            path = posixpath.join(directory, name) if directory else name
            if path in self.ctx.all_files or self.ctx.read_text(path) is not None:
                result = self._load_tsconfig(path, 0)
                break
        if result is None and directory:
            result = self._tsconfig_for(posixpath.dirname(directory))
        self.tsconfigs[directory] = result
        return result

    def _load_tsconfig(self, path: str, depth: int) -> dict | None:
        text = self.ctx.read_text(path)
        if text is None or depth > 5:
            return None
        data = parse_jsonc(text)
        cfg_dir = posixpath.dirname(path)
        base_cfg: dict | None = None
        ext = data.get("extends")
        if isinstance(ext, str) and ext.startswith("."):
            parent = posixpath.normpath(posixpath.join(cfg_dir, ext))
            if not parent.endswith(".json"):
                parent += ".json"
            base_cfg = self._load_tsconfig(parent, depth + 1)
        opts = data.get("compilerOptions") or {}
        base_url = opts.get("baseUrl")
        paths = opts.get("paths")
        out = dict(base_cfg) if base_cfg else {"base": cfg_dir, "paths": {}, "has_base_url": False}
        if isinstance(base_url, str):
            out["base"] = posixpath.normpath(posixpath.join(cfg_dir, base_url))
            out["has_base_url"] = True
        elif isinstance(paths, dict):
            out["base"] = cfg_dir
        if isinstance(paths, dict):
            out["paths"] = paths
        if out["base"] == ".":
            out["base"] = ""
        return out


# ---------------------------------------------------------------------------
# Resolver
# ---------------------------------------------------------------------------

class _Resolver:
    def __init__(self, files: dict[str, dict], ctx: ResolveContext):
        self.files = {f: facts for f, facts in files.items() if isinstance(facts, dict) and "regs" in facts}
        self.ctx = ctx
        self.mods = _Modules(self.files, ctx)
        self.memo: dict[tuple[str, int], tuple] = {}
        self.in_progress: set[tuple[str, int]] = set()
        self.inst_kind: dict[str, str] = {}     # key -> "app" | "router"
        self.inst_file: dict[str, str] = {}
        self.result = ResolveResult()
        self.warned: set[str] = set()

    # -- warnings ----------------------------------------------------------

    def warn(self, file: str, line: int | None, msg: str) -> None:
        w = f"{file}:{line or 1}: {msg}"
        if w not in self.warned:
            self.warned.add(w)
            self.result.warnings.append(w)

    # -- evaluation --------------------------------------------------------

    def ev(self, ref: dict | None, file: str, depth: int = 0) -> tuple:
        if not isinstance(ref, dict) or depth > MAX_EVAL_DEPTH:
            return UNKNOWN
        key = (file, id(ref))
        if key in self.memo:
            return self.memo[key]
        if key in self.in_progress:
            return UNKNOWN
        self.in_progress.add(key)
        try:
            value = self._ev(ref, file, depth + 1)
        finally:
            self.in_progress.discard(key)
        self.memo[key] = value
        return value

    def _ev(self, ref: dict, file: str, depth: int) -> tuple:
        t = ref.get("t")
        if t == "str":
            return ("str", ref["v"])
        if t == "num":
            return ("num", ref["v"])
        if t == "bool":
            return ("bool", ref["v"])
        if t == "null":
            return ("null",)
        if t == "regex":
            return ("regex", ref["v"])
        if t == "fn":
            return ("fn", file, ref["h"])
        if t == "obj":
            return ("obj", file, ref["props"])
        if t == "arr":
            return ("arr", file, ref["items"])
        if t == "id":
            return self._lookup(ref["n"], ref.get("s", "m"), file, depth)
        if t == "req":
            target = self.mods.resolve(file, ref["src"])
            return ("mod", target) if target else ("ext", ref["src"], "*")
        if t == "imp":
            target = self.mods.resolve(file, ref["src"])
            if not target:
                return ("ext", ref["src"], ref["name"])
            if ref["name"] == "*":
                return ("mod", target)
            if ref["name"] == "default":
                v = self.export_value(target, "default", depth)
                return v if v is not UNKNOWN else ("mod", target)
            return self.export_value(target, ref["name"], depth)
        if t == "mem":
            return self.member(self.ev(ref["o"], file, depth), ref["p"], depth)
        if t in ("tpl", "bin"):
            return self._ev_string_op(ref, file, depth)
        if t in ("call", "new"):
            return self._ev_call(ref, file, depth)
        return UNKNOWN

    def _lookup(self, name: str, sid: str | None, file: str, depth: int) -> tuple:
        facts = self.files[file]
        scopes, bindings = facts["scopes"], facts["bindings"]
        hops = 0
        while sid is not None and hops < 200:
            table = bindings.get(sid) or {}
            if name in table:
                return self.ev(table[name], file, depth) if table[name] is not None else UNKNOWN
            scope = scopes.get(sid)
            if scope is None:
                break
            params = scope[1]
            if name in params:
                return ("param", file, sid, params.index(name))
            sid = scope[0]
            hops += 1
        return UNKNOWN

    def export_value(self, file: str, name: str, depth: int, hops: int = 0) -> tuple:
        if hops > MAX_EXPORT_HOPS or file not in self.files:
            return UNKNOWN
        facts = self.files[file]
        exports = facts["exports"]
        if name in exports:
            return self.ev(exports[name], file, depth)
        if name != "default":
            for spec in facts["export_all"]:
                target = self.mods.resolve(file, spec)
                if target:
                    v = self.export_value(target, name, depth, hops + 1)
                    if v is not UNKNOWN:
                        return v
            if "default" in exports:          # module.exports = { a, b }
                return self.member(self.ev(exports["default"], file, depth), name, depth, allow_mod=False)
        return UNKNOWN

    def deref(self, v: tuple, depth: int = 0) -> tuple:
        """A module used as a value means its module.exports / default export."""
        if v[0] == "mod":
            d = self.export_value(v[1], "default", depth)
            return d if d is not UNKNOWN else v
        return v

    def member(self, base: tuple, prop: str, depth: int, allow_mod: bool = True) -> tuple:
        kind = base[0]
        if kind == "mod" and allow_mod:
            return self.export_value(base[1], prop, depth)
        if kind == "obj":
            props = base[2]
            return self.ev(props[prop], base[1], depth) if prop in props else UNKNOWN
        if kind == "ext":
            return ("ext", base[1], prop if base[2] in ("*", "default") else f"{base[2]}.{prop}")
        return UNKNOWN

    def _ev_string_op(self, ref: dict, file: str, depth: int) -> tuple:
        if ref["t"] == "tpl":
            out = []
            for part in ref["parts"]:
                v = self.ev(part, file, depth)
                if v[0] not in ("str", "num"):
                    return UNKNOWN
                out.append(str(v[1]))
            return ("str", "".join(out))
        op = ref["op"]
        left = self.ev(ref["l"], file, depth)
        if op in ("||", "??"):
            return left if left[0] in ("str", "num") else self.ev(ref["r"], file, depth)
        if op == "+":
            right = self.ev(ref["r"], file, depth)
            if left[0] in ("str", "num") and right[0] in ("str", "num"):
                if left[0] == right[0] == "num":
                    return ("num", left[1] + right[1])
                return ("str", f"{left[1]}{right[1]}")
        return UNKNOWN

    def _ev_call(self, ref: dict, file: str, depth: int) -> tuple:
        callee = self.deref(self.ev(ref["f"], file, depth), depth)
        pos_key = f"{file}:{ref.get('line')}:{ref.get('col')}"
        if callee[0] == "ext" and callee[1] == "express":
            if callee[2] in ("*", "default"):
                return self._instance(pos_key, "app", file)
            if callee[2] == "Router":
                return self._instance(pos_key, "router", file)
            return UNKNOWN
        if callee[0] == "ext" and callee[1] == "router" and callee[2] in ("*", "default"):
            return self._instance(pos_key, "router", file)
        if callee[0] == "obj" and ref["t"] == "new":
            return callee
        if callee[0] == "fn":
            info = self.handler(callee)
            if info and info.get("returns") is not None:
                return self.ev(info["returns"], callee[1], depth)
            return UNKNOWN
        if ref["f"].get("t") == "id" and ref["f"]["n"] in ("parseInt", "Number", "String") and ref["a"]:
            v = self.ev(ref["a"][0], file, depth)
            if v[0] == "str" and v[1].strip().isdigit():
                return ("num", int(v[1]))
            return v if v[0] in ("num", "str") else UNKNOWN
        return UNKNOWN

    def _instance(self, key: str, kind: str, file: str) -> tuple:
        self.inst_kind.setdefault(key, kind)
        self.inst_file.setdefault(key, file)
        return ("inst", key)

    def handler(self, v: tuple) -> dict | None:
        if v[0] != "fn" or v[1] not in self.files:
            return None
        return self.files[v[1]]["handlers"].get(v[2])

    def flat_values(self, refs: list, file: str, depth: int = 0) -> list[tuple[tuple, dict]]:
        """Evaluate args, flattening arrays: [(value, ref)]."""
        out: list[tuple[tuple, dict]] = []
        for r in refs:
            v = self.deref(self.ev(r, file))
            if v[0] == "arr" and depth < 4:
                out.extend(self.flat_values(v[2], v[1], depth + 1))
            else:
                out.append((v, r))
        return out

    # -- registration collection ------------------------------------------

    def run(self) -> ResolveResult:
        regs_by_inst: dict[str, list] = {}
        param_regs: dict[tuple[str, str, int], list] = {}
        for file in sorted(self.files):
            for reg in self.files[file]["regs"]:
                target = self.deref(self.ev(reg.get("target"), file))
                if reg["k"] == "dyn":
                    if target[0] in ("inst", "param"):
                        self.warn(file, reg["line"], "dynamic route registration (computed method); "
                                                     "not statically resolvable")
                    continue
                if target[0] == "inst":
                    rank = 0 if self.inst_file.get(target[1]) == file else 1
                    regs_by_inst.setdefault(target[1], []).append(
                        ((rank, file, reg["line"], reg.get("col", 0), 0), file, reg))
                elif target[0] == "param":
                    param_regs.setdefault((target[1], target[2], target[3]), []).append((file, reg))
        if param_regs:
            self._bind_params(param_regs, regs_by_inst)
        for regs in regs_by_inst.values():
            regs.sort(key=lambda x: x[0])
        self.regs_by_inst = regs_by_inst
        self._walk_all()
        self._collect_misc()
        return self.result

    def _bind_params(self, param_regs: dict, regs_by_inst: dict) -> None:
        """setup(app): routes registered on setup's parameter go to app."""
        for file in sorted(self.files):
            for inv in self.files[file]["invokes"]:
                fn = self.deref(self.ev(inv["f"], file))
                if fn[0] != "fn":
                    continue
                for i, arg in enumerate(inv["a"]):
                    regs = param_regs.get((fn[1], fn[2], i))
                    if not regs:
                        continue
                    inst = self.deref(self.ev(arg, file))
                    if inst[0] != "inst":
                        continue
                    rank = 0 if self.inst_file.get(inst[1]) == file else 1
                    for reg_file, reg in regs:
                        sub = reg["line"] * 10000 + reg.get("col", 0)
                        regs_by_inst.setdefault(inst[1], []).append(
                            ((rank, file, inv["line"], inv.get("col", 0), sub), reg_file, reg))

    # -- mount tree ---------------------------------------------------------

    def _children_of(self, key: str) -> list[str]:
        out = []
        for _, file, reg in self.regs_by_inst.get(key, []):
            if reg["k"] == "use":
                out += [v[1] for v, _ in self.flat_values(reg["args"], file) if v[0] == "inst"]
        return out

    def _walk_all(self) -> None:
        mounted_children: set[str] = set()
        for key in list(self.regs_by_inst):
            mounted_children.update(self._children_of(key))
        apps = [k for k, kind in self.inst_kind.items() if kind == "app" and k not in mounted_children]
        apps.sort(key=lambda k: (self.inst_file[k], k))
        services = self._service_names(apps)
        self.visited: set[str] = set()
        for app in apps:
            self._walk_root(app, True, services.get(app))
        # Routers (or sub-apps) nobody mounted.
        leftovers = [k for k in self.inst_kind if k not in self.visited and self.regs_by_inst.get(k)]
        leftovers.sort(key=lambda k: (k in mounted_children, self.inst_file[k], k))
        multi = len(apps) > 1
        for key in leftovers:
            if key not in self.visited:
                svc = self._package_name(self.inst_file[key]) if multi else None
                self._walk_root(key, False, svc)

    def _walk_root(self, key: str, mounted: bool, service: str | None) -> None:
        ctx = {"mounted": mounted, "service": service, "errors": [], "endpoints": []}
        self._walk(key, "", [], False, [key], ctx)
        if ctx["errors"]:
            default = ctx["errors"][0]
            for ep in ctx["endpoints"]:
                ep["responses"].setdefault("default", dict(default))
        self.result.endpoints.extend(ctx["endpoints"])

    def _walk(self, key: str, prefix: str, auth_scopes: list[str], cond: bool,
              stack: list[str], ctx: dict) -> None:
        self.visited.add(key)
        scopes = list(auth_scopes)
        for _, file, reg in self.regs_by_inst.get(key, []):
            if reg["k"] == "route":
                self._emit_route(reg, file, prefix, scopes, cond, ctx)
            elif reg["k"] == "use":
                self._apply_use(reg, file, prefix, scopes, cond, stack, ctx)

    def _apply_use(self, reg: dict, file: str, prefix: str, scopes: list[str], cond: bool,
                   stack: list[str], ctx: dict) -> None:
        values = self.flat_values(reg["args"], file)
        paths: list[str] | None = None
        if values and values[0][0][0] == "str":
            paths = [values[0][0][1]]
            values = values[1:]
        elif reg["args"] and reg["args"][0].get("t") == "arr":
            arr = self.flat_values(reg["args"][0]["items"], file)
            if arr and all(v[0] == "str" for v, _ in arr):
                paths = [v[1] for v, _ in arr]
                values = values[len(arr):]
        mount_paths = [convert_path(p)[0] for p in paths] if paths else [""]
        sub_cond = cond or reg.get("cond", False)
        saw_auth = False
        for value, ref in values:
            if value[0] == "inst":
                child = value[1]
                for mp in mount_paths:
                    abs_prefix = join_paths(prefix, mp)
                    child_scopes = scopes + ([abs_prefix] if saw_auth else [])
                    if child in stack:
                        self.warn(file, reg["line"], "circular router mount ignored")
                        continue
                    if len(stack) >= MAX_MOUNT_DEPTH:
                        self.warn(file, reg["line"], "router nesting too deep; stopped")
                        continue
                    self._walk(child, abs_prefix, child_scopes, sub_cond, stack + [child], ctx)
                continue
            if self.is_auth(value, ref):
                saw_auth = True
                for mp in mount_paths:
                    scopes.append(join_paths(prefix, mp))
                continue
            info = self.handler(value)
            if info and info.get("nparams") == 4:
                err = self._error_response(info)
                if err:
                    ctx["errors"].append(err)

    def _error_response(self, info: dict) -> dict | None:
        responses = info.get("responses") or {}
        if not responses:
            return None
        code = "500" if "500" in responses else sorted(responses)[0]
        r = responses[code]
        out = {"description": "Error (global error handler)"}
        if r.get("contentType"):
            out["contentType"] = r["contentType"]
        if r.get("schema") is not None:
            out["schema"] = r["schema"]
        out["provenance"] = "inferred"
        return out

    # -- auth -----------------------------------------------------------------

    def ref_name(self, ref: dict | None, depth: int = 0) -> str:
        if not isinstance(ref, dict) or depth > 6:
            return ""
        t = ref.get("t")
        if t == "id":
            return ref["n"]
        if t == "mem":
            base = self.ref_name(ref["o"], depth + 1)
            return f"{base}.{ref['p']}" if base else ref["p"]
        if t in ("call", "new"):
            return self.ref_name(ref["f"], depth + 1)
        return ""

    def is_auth(self, value: tuple, ref: dict) -> bool:
        if value[0] == "inst":
            return False
        names = [self.ref_name(ref)]
        info = self.handler(value)
        if info and info.get("name"):
            names.append(info["name"])
        if value[0] == "ext" and value[1] in NOT_AUTH_PKGS:
            return False
        for name in names:
            if name and AUTH_RE.search(name) and not NOT_AUTH_RE.search(name):
                return True
        return False

    @staticmethod
    def in_scope(path: str, scopes: list[str]) -> bool:
        for s in scopes:
            s = s.rstrip("/")
            if not s or path == s or path.startswith(s + "/"):
                return True
        return False

    # -- endpoints --------------------------------------------------------------

    def _route_paths(self, reg: dict, file: str) -> list[tuple[str, list[str], bool]] | None:
        v = self.ev(reg["path"], file)
        raws: list = []
        if v[0] == "str":
            raws = [v[1]]
        elif v[0] == "arr":
            raws = [x for x, _ in self.flat_values(v[2], v[1])]
            if not all(x[0] in ("str", "regex") for x in raws):
                return None
            raws = [x[1] if x[0] == "str" else x for x in raws]
        elif v[0] == "regex":
            raws = [v]
        else:
            return None
        out = []
        for raw in raws:
            if isinstance(raw, tuple):           # regex literal
                out.append((raw[1], [f"regex route path {raw[1]} kept as-is"], False))
            else:
                out.append(convert_path(raw))
        return out

    def _emit_route(self, reg: dict, file: str, prefix: str, scopes: list[str], cond: bool,
                    ctx: dict) -> None:
        paths = self._route_paths(reg, file)
        if paths is None:
            extra = " (registered in a loop)" if reg.get("loop") else ""
            self.warn(file, reg["line"], f"could not resolve route path statically{extra}; route skipped")
            return
        handler_values = self.flat_values(reg["args"], file)
        fns = self._handler_fns(handler_values, file)
        route_auth = any(self.is_auth(v, r) for v, r in handler_values[:-1])
        method = reg["m"].upper()
        methods = list(ALL_METHODS) if method == "ALL" else ["DELETE" if method == "DEL" else method]
        final = self.handler(fns[-1]) if fns and handler_values and handler_values[-1][0] == fns[-1] else None
        if final is None and fns:
            final = self.handler(fns[-1])
        for raw_path, notes, ok in paths:
            full = join_paths(prefix, raw_path) if ok else (prefix.rstrip("/") + "/" + raw_path.lstrip("/")
                                                            if prefix else raw_path)
            warnings = list(notes)
            if not ok:
                warnings.append(f"path '{raw_path}' uses wildcard/regex syntax; kept raw")
                self.warn(file, reg["line"], f"route path '{raw_path}' kept raw (wildcard/regex)")
            for m in methods:
                ep = self._endpoint(m, full, reg, file, fns, final, warnings)
                ep["auth"] = ({"required": True, "schemes": ["bearer"], "provenance": "inferred"}
                              if route_auth or self.in_scope(full, scopes) else None)
                ep["mounted"] = ctx["mounted"]
                ep["conditional"] = bool(cond or reg.get("cond"))
                ep["service"] = ctx["service"]
                ctx["endpoints"].append(ep)

    def _handler_fns(self, handler_values: list, file: str) -> list[tuple]:
        """Function values among route handlers; unwraps asyncHandler(fn)-style wrappers."""
        out = []
        for v, ref in handler_values:
            if self.is_auth(v, ref):
                continue
            if ref.get("t") == "call":
                inner = [x for x, _ in self.flat_values(ref["a"], file) if x[0] == "fn"]
                if inner:
                    out.extend(inner)
                    continue
            if v[0] == "fn":
                out.append(v)
        return out

    def _endpoint(self, method: str, path: str, reg: dict, file: str, fns: list, final: dict | None,
                  warnings: list[str]) -> dict:
        source = {"adapter": ADAPTER, "file": file, "line": reg["line"]}
        ep = new_endpoint(method, path, source=source)
        ep["summary"] = reg.get("summary")
        ep["tags"] = tags_for(path)
        ep["operationId"] = final.get("name") if final else None
        ep["warnings"] = list(warnings)
        body_fields: dict = {}
        body_seen = False
        query: list[str] = []
        headers: list[str] = []
        responses: dict = {}
        for fn in fns:
            info = self.handler(fn) or {}
            body = info.get("body")
            if body:
                body_seen = True
                for k, s in body["fields"].items():
                    if k not in body_fields or s:
                        body_fields[k] = s
            query += [q for q in info.get("query", []) if q not in query]
            headers += [h for h in info.get("headers", []) if h not in headers]
            for code, r in (info.get("responses") or {}).items():
                prev = responses.get(code)
                if prev is None or ("schema" not in prev and "schema" in r):
                    responses[code] = r
        ensure_path_params(ep, "declared")
        for q in query:
            ep["parameters"].append({"name": q, "in": "query", "required": False,
                                     "schema": {"type": "string"}, "provenance": "inferred"})
        for h in headers:
            if h.lower() in ("authorization", "cookie"):
                continue
            ep["parameters"].append({"name": h, "in": "header", "required": False,
                                     "schema": {"type": "string"}, "provenance": "inferred"})
        if body_seen:
            schema: dict = {"type": "object"}
            if body_fields:
                schema["properties"] = body_fields
            ep["requestBody"] = {"contentType": "application/json", "required": True,
                                 "schema": schema, "provenance": "inferred"}
        for code in sorted(responses):
            r = responses[code]
            entry = {"description": _status_text(code)}
            if r.get("contentType"):
                entry["contentType"] = r["contentType"]
            if r.get("schema") is not None:
                entry["schema"] = r["schema"]
            entry["provenance"] = "inferred"
            ep["responses"][code] = entry
        return ep

    # -- port, unsupported, file warnings ------------------------------------

    def _collect_misc(self) -> None:
        seen = set()
        for file in sorted(self.files):
            facts = self.files[file]
            self.result.warnings.extend(w for w in facts.get("warnings", []) if w not in self.warned)
            for u in facts.get("unsupported", []):
                k = (u["kind"], u["file"])
                if k not in seen:
                    seen.add(k)
                    self.result.unsupported.append(dict(u))
        self.result.port = self._port()

    def _port(self) -> int | None:
        fallback = None
        for file in sorted(self.files, key=lambda f: (f.count("/"), f)):
            for ls in self.files[file]["listens"]:
                if ls.get("port") is None:
                    continue
                v = self.ev(ls["port"], file)
                port = None
                if v[0] == "num" and isinstance(v[1], (int, float)) and 0 < v[1] < 65536:
                    port = int(v[1])
                elif v[0] == "str" and v[1].strip().isdigit():
                    port = int(v[1])
                if port is None:
                    continue
                target = self.deref(self.ev(ls["target"], file))
                if target[0] == "inst":
                    return port
                fallback = fallback or port
        return fallback

    # -- services ---------------------------------------------------------------

    def _package_name(self, file: str) -> str:
        d = posixpath.dirname(file)
        while True:
            pkg = posixpath.join(d, "package.json") if d else "package.json"
            if pkg in self.ctx.all_files and d:
                return posixpath.basename(d)
            if not d:
                break
            d = posixpath.dirname(d)
        return posixpath.splitext(posixpath.basename(file))[0]

    def _service_names(self, apps: list[str]) -> dict[str, str]:
        if len(apps) < 2:
            return {}
        names = {a: self._package_name(self.inst_file[a]) for a in apps}
        if len(set(names.values())) < len(names):
            for a in apps:
                stem = posixpath.splitext(posixpath.basename(self.inst_file[a]))[0]
                dup = list(names.values()).count(names[a]) > 1
                if dup:
                    names[a] = f"{names[a]}/{stem}" if names[a] != stem else stem
        return names


def _status_text(code: str) -> str:
    try:
        return http.HTTPStatus(int(code)).phrase
    except ValueError:
        return "Response"
