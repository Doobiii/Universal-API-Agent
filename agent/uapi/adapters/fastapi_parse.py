"""FastAPI adapter, step 1: one Python file -> JSON-serializable facts.

Only ``ast.parse`` is used; project code is never imported or executed.

Expressions are stored in a small JSON encoding (see ``expr``):

    {"c": value}                          constant (str/int/float/bool/None)
    {"n": "a.b.c"}                        name or attribute chain
    {"call": "a.b", "args": [...], "kw": {name: expr}}
    {"sub": expr, "args": [...]}          subscript, e.g. list[int]
    {"list": [...]}                       list / tuple / set literal
    {"dict": [[k, v], ...]}
    {"op": "Add"|"BitOr"|..., "l": expr, "r": expr}
    {"fstr": [expr, ...]}                 f-string parts
    {"ellipsis": true}
    {"unk": "source text"}                anything else

Facts shape::

    {
      "imports": [{"module": "a.b"|None, "level": int, "names": [[name, asname]],
                   "plain": bool, "line": int}],
      "assigns": {name: {"value": expr, "line": int, "conditional": bool}},
      "classes": {name: {"line", "bases": [expr], "fields": [field], "attrs": {name: expr},
                         "doc", "type_params": [str], "dataclass": bool}},
      "functions": {name: {"line", "params": [param], "returns": expr|None, "doc"}},
      "routes": [{"target": expr, "methods": [str], "path": expr|None, "kw": {..},
                  "func": function|None, "func_ref": expr|None, "line", "conditional",
                  "websocket": bool}],
      "includes": [{"parent": expr, "router": expr, "kw": {..}, "line", "conditional"}],
      "mounts": [{"parent": expr, "path": expr, "app": expr, "line"}],
      "port": int|None,
      "warnings": [str],
    }
"""

from __future__ import annotations

import ast

MAX_EXPR_DEPTH = 40
HTTP_METHODS = ("get", "post", "put", "patch", "delete", "options", "head", "trace")
_CONDITIONAL_NODES = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Match)


def empty_facts() -> dict:
    return {"imports": [], "assigns": {}, "classes": {}, "functions": {}, "routes": [],
            "includes": [], "mounts": [], "port": None, "warnings": []}


def parse_source(rel_path: str, text: str) -> dict:
    facts = empty_facts()
    try:
        tree = ast.parse(text, filename=rel_path)
    except (SyntaxError, ValueError, RecursionError) as e:
        line = getattr(e, "lineno", None) or 0
        facts["warnings"].append(f"{rel_path}:{line}: cannot parse file: {e.__class__.__name__}: {getattr(e, 'msg', e)}")
        return facts
    try:
        _Collector(rel_path, facts).visit_body(tree.body, conditional=False, in_function=False)
    except RecursionError:
        facts["warnings"].append(f"{rel_path}:0: file too deeply nested; facts are partial")
    return facts


# ---------------------------------------------------------------------------
# Expression encoding
# ---------------------------------------------------------------------------

def dotted(node: ast.AST) -> str | None:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def expr(node: ast.AST | None, depth: int = 0) -> dict | None:
    if node is None:
        return None
    if depth > MAX_EXPR_DEPTH:
        return {"unk": "<too deep>"}
    d = depth + 1
    if isinstance(node, ast.Constant):
        if node.value is Ellipsis:
            return {"ellipsis": True}
        if isinstance(node.value, (str, int, float, bool)) or node.value is None:
            return {"c": node.value}
        return {"unk": repr(node.value)[:200]}
    name = dotted(node)
    if name is not None:
        return {"n": name}
    if isinstance(node, ast.Call):
        return {"call": dotted(node.func) or _unparse(node.func),
                "args": [expr(a, d) for a in node.args if not isinstance(a, ast.Starred)],
                "kw": {k.arg: expr(k.value, d) for k in node.keywords if k.arg}}
    if isinstance(node, ast.Subscript):
        sl = node.slice
        items = sl.elts if isinstance(sl, ast.Tuple) else [sl]
        return {"sub": expr(node.value, d), "args": [expr(a, d) for a in items]}
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return {"list": [expr(e, d) for e in node.elts]}
    if isinstance(node, ast.Dict):
        return {"dict": [[expr(k, d), expr(v, d)] for k, v in zip(node.keys, node.values) if k is not None]}
    if isinstance(node, ast.BinOp):
        return {"op": node.op.__class__.__name__, "l": expr(node.left, d), "r": expr(node.right, d)}
    if isinstance(node, ast.JoinedStr):
        parts = []
        for v in node.values:
            parts.append(expr(v.value, d) if isinstance(v, ast.FormattedValue) else expr(v, d))
        return {"fstr": parts}
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub) and isinstance(node.operand, ast.Constant):
        if isinstance(node.operand.value, (int, float)):
            return {"c": -node.operand.value}
    return {"unk": _unparse(node)}


def _unparse(node: ast.AST) -> str:
    try:
        return ast.unparse(node)[:200]
    except Exception:  # noqa: BLE001 - odd ASTs must never crash parsing
        return "<?>"


def _docstring(node: ast.AST) -> str | None:
    try:
        doc = ast.get_docstring(node)
    except Exception:  # noqa: BLE001
        return None
    return doc or None


# ---------------------------------------------------------------------------
# Collector
# ---------------------------------------------------------------------------

class _Collector:
    def __init__(self, rel_path: str, facts: dict):
        self.rel = rel_path
        self.f = facts

    def visit_body(self, body: list[ast.stmt], *, conditional: bool, in_function: bool) -> None:
        for stmt in body:
            self.visit_stmt(stmt, conditional=conditional, in_function=in_function)

    def visit_stmt(self, node: ast.stmt, *, conditional: bool, in_function: bool) -> None:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            self._import(node)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self._function(node, conditional=conditional, in_function=in_function)
        elif isinstance(node, ast.ClassDef):
            if not in_function:
                self._class(node)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            self._assign(node, conditional=conditional, in_function=in_function)
            self._scan_calls(node, conditional)
        elif isinstance(node, ast.Expr):
            self._scan_calls(node, conditional)
        elif isinstance(node, _CONDITIONAL_NODES):
            self._scan_calls_shallow(node, conditional)
            for field in ("body", "orelse"):
                self.visit_body(getattr(node, field, []) or [], conditional=True, in_function=in_function)
            for case in getattr(node, "cases", []) or []:
                self.visit_body(case.body, conditional=True, in_function=in_function)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            self.visit_body(node.body, conditional=conditional, in_function=in_function)
        elif isinstance(node, ast.Try) or node.__class__.__name__ == "TryStar":
            self.visit_body(node.body, conditional=conditional, in_function=in_function)
            for h in node.handlers:
                self.visit_body(h.body, conditional=True, in_function=in_function)
            self.visit_body(node.orelse, conditional=conditional, in_function=in_function)
            self.visit_body(node.finalbody, conditional=conditional, in_function=in_function)
        elif isinstance(node, ast.Return) and node.value is not None:
            self._scan_calls(node, conditional)

    # -- imports ---------------------------------------------------------------

    def _import(self, node: ast.Import | ast.ImportFrom) -> None:
        if isinstance(node, ast.Import):
            for a in node.names:
                self.f["imports"].append({"module": a.name, "level": 0, "names": [], "plain": True,
                                          "asname": a.asname, "line": node.lineno})
        else:
            self.f["imports"].append({
                "module": node.module, "level": node.level or 0, "plain": False, "asname": None,
                "names": [[a.name, a.asname or a.name] for a in node.names], "line": node.lineno,
            })

    # -- assignments -------------------------------------------------------------

    def _assign(self, node: ast.Assign | ast.AnnAssign, *, conditional: bool, in_function: bool) -> None:
        if node.value is None:
            return
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        value = expr(node.value)
        for t in targets:
            if not isinstance(t, ast.Name):
                continue
            prev = self.f["assigns"].get(t.id)
            # Inside functions only record new names (app factories); never let a
            # function-local or later non-call assignment hide an instance.
            if prev and (in_function or ("call" in prev["value"] and "call" not in value)):
                continue
            self.f["assigns"][t.id] = {"value": value, "line": node.lineno, "conditional": conditional}

    # -- classes -------------------------------------------------------------------

    def _class(self, node: ast.ClassDef) -> None:
        fields, attrs = [], {}
        for stmt in node.body:
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                fields.append({"name": stmt.target.id, "annotation": expr(stmt.annotation),
                               "default": expr(stmt.value), "line": stmt.lineno})
            elif isinstance(stmt, ast.Assign):
                for t in stmt.targets:
                    if isinstance(t, ast.Name):
                        attrs[t.id] = expr(stmt.value)
        type_params = [tp.name for tp in getattr(node, "type_params", []) or [] if hasattr(tp, "name")]
        self.f["classes"][node.name] = {
            "line": node.lineno,
            "bases": [expr(b) for b in node.bases],
            "fields": fields,
            "attrs": attrs,
            "doc": _docstring(node),
            "type_params": type_params,
            "dataclass": any((dotted(d.func) if isinstance(d, ast.Call) else dotted(d) or "").endswith("dataclass")
                             for d in node.decorator_list),
        }

    # -- functions and route decorators ----------------------------------------------

    def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef, *, conditional: bool, in_function: bool) -> None:
        info = self._function_info(node)
        if not in_function or node.name not in self.f["functions"]:
            self.f["functions"][node.name] = info
        for dec in node.decorator_list:
            route = self._route_from_decorator(dec, conditional)
            if route is not None:
                route["func"] = info
                self.f["routes"].append(route)
        self.visit_body(node.body, conditional=conditional, in_function=True)

    def _function_info(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> dict:
        a = node.args
        params = []
        positional = [*a.posonlyargs, *a.args]
        defaults = [None] * (len(positional) - len(a.defaults)) + list(a.defaults)
        for arg, default in zip(positional, defaults):
            params.append(self._param(arg, default, "pos"))
        for arg, default in zip(a.kwonlyargs, a.kw_defaults):
            params.append(self._param(arg, default, "kwonly"))
        return {"name": node.name, "line": node.lineno, "params": params,
                "returns": expr(node.returns), "doc": _docstring(node)}

    @staticmethod
    def _param(arg: ast.arg, default: ast.AST | None, kind: str) -> dict:
        return {"name": arg.arg, "annotation": expr(arg.annotation), "default": expr(default), "kind": kind}

    def _route_from_decorator(self, dec: ast.AST, conditional: bool) -> dict | None:
        if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)):
            return None
        method = dec.func.attr
        target = expr(dec.func.value)
        kw = {k.arg: expr(k.value) for k in dec.keywords if k.arg}
        path = expr(dec.args[0]) if dec.args else kw.pop("path", None)
        if method in HTTP_METHODS:
            methods = [method.upper()]
        elif method == "api_route":
            methods = _string_list(kw.get("methods")) or ["GET"]
        elif method == "websocket":
            methods = []
        else:
            return None
        return {"target": target, "methods": methods, "path": path, "kw": kw, "func": None,
                "func_ref": None, "line": dec.lineno, "conditional": conditional,
                "websocket": method == "websocket"}

    # -- calls: include_router, add_api_route, mount, uvicorn.run --------------------

    def _scan_calls(self, node: ast.AST, conditional: bool) -> None:
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call):
                self._call(sub, conditional)

    def _scan_calls_shallow(self, node: ast.AST, conditional: bool) -> None:
        test = getattr(node, "test", None) or getattr(node, "iter", None) or getattr(node, "subject", None)
        if test is not None:
            self._scan_calls(test, conditional)

    def _call(self, node: ast.Call, conditional: bool) -> None:
        func = node.func
        name = dotted(func) or ""
        kw = {k.arg: expr(k.value) for k in node.keywords if k.arg}
        if name.endswith("uvicorn.run") or name == "run" and "port" in kw:
            port = _find_int(node, "port")
            if port is not None and self.f["port"] is None:
                self.f["port"] = port
            return
        if not isinstance(func, ast.Attribute):
            return
        parent = expr(func.value)
        args = [expr(a) for a in node.args]
        if func.attr == "include_router" and args:
            self.f["includes"].append({"parent": parent, "router": args[0], "kw": kw,
                                       "line": node.lineno, "conditional": conditional})
        elif func.attr in ("add_api_route", "add_api_websocket_route") and len(args) >= 2:
            path, ref = args[0], args[1]
            methods = _string_list(kw.get("methods")) or ["GET"]
            self.f["routes"].append({"target": parent, "methods": methods, "path": path, "kw": kw,
                                     "func": None, "func_ref": ref, "line": node.lineno,
                                     "conditional": conditional,
                                     "websocket": func.attr == "add_api_websocket_route"})
        elif func.attr in ("mount", "add_route") and len(args) >= 2:
            self.f["mounts"].append({"parent": parent, "path": args[0], "app": args[1], "line": node.lineno})
        elif func.attr == "mount" and args and "app" in kw:
            self.f["mounts"].append({"parent": parent, "path": args[0], "app": kw["app"], "line": node.lineno})


def _string_list(e: dict | None) -> list[str]:
    if not e or "list" not in e:
        return []
    return [str(x["c"]).upper() for x in e["list"] if x and isinstance(x.get("c"), str)]


def _find_int(call: ast.Call, kwarg: str) -> int | None:
    for k in call.keywords:
        if k.arg == kwarg:
            for sub in ast.walk(k.value):
                if isinstance(sub, ast.Constant) and isinstance(sub.value, int) and not isinstance(sub.value, bool):
                    return sub.value
                if isinstance(sub, ast.Constant) and isinstance(sub.value, str) and sub.value.isdigit():
                    return int(sub.value)
    return None
