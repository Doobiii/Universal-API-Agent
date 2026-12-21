"""Express adapter, part 1: turn one JS/TS file into JSON-serializable facts.

Nothing here looks at other files. Cross-file questions ("what does this
identifier refer to?") are answered later by ``express_resolve``; this module
only records *references* to them.

Facts shape (all plain JSON)::

    {
      "v": 1,
      "scopes":   {sid: [parent_sid | None, [param names | None]]},   # "m" = module
      "bindings": {sid: {name: ref | None}},       # const/let/var/function/class/import
      "exports":  {name | "default": ref},         # module.exports = x  -> "default"
      "export_all": [specifier, ...],              # export * from '...'
      "handlers": {hid: handler_info},             # every function (hid == its scope id)
      "regs":     [registration, ...],             # x.get(...), x.use(...), source order
      "invokes":  [{"f": ref, "a": [ref], "line", "col"}],   # setup(app)-style calls
      "listens":  [{"target": ref, "port": ref | None, "line"}],
      "unsupported": [{"kind", "file", "line", "detail"}],
      "warnings": ["file:line: message"],
    }

A *ref* is a small dict describing an expression, keyed by "t":
str/num/bool/null/regex (literals), id (identifier + scope "s"), mem (member
"o"."p"), dyn (computed member), tpl (template parts), bin (binary op),
call/new (callee "f", args "a", position "line"/"col"), req (require/import()
of "src"), imp (import binding "src"/"name"), fn (function "h"), obj ("props"),
arr ("items"), ? (unknown, "x" = source snippet).
"""

from __future__ import annotations

import re

import tree_sitter as ts
import tree_sitter_javascript as ts_js
import tree_sitter_typescript as ts_ts

FACTS_VERSION = 1

ROUTE_METHODS = ("get", "post", "put", "patch", "delete", "del", "options", "head", "all")

MAX_WALK_DEPTH = 220       # nested syntax depth we follow (deeper code is skipped)
MAX_EXPR_DEPTH = 12        # nesting depth of a recorded ref
MAX_OBJ_PROPS = 80
MAX_SCHEMA_DEPTH = 8

_WRAPPERS = {"parenthesized_expression", "as_expression", "satisfies_expression",
             "non_null_expression", "type_assertion"}
_FUNCTIONS = {"function_declaration", "generator_function_declaration", "function_expression",
              "function", "generator_function", "arrow_function", "method_definition"}
_CONDITIONALS = {"if_statement", "switch_statement", "ternary_expression"}
_LOOPS = {"for_statement", "for_in_statement", "while_statement", "do_statement"}
_WS_MODULES = {"socket.io": "socket.io server", "ws": "ws WebSocket server",
               "express-ws": "express-ws WebSocket routes", "uWebSockets.js": "uWebSockets server"}
_GQL_MODULES = {"express-graphql", "graphql-http", "graphql-http/lib/use/express", "@apollo/server",
                "@apollo/server/express4", "apollo-server-express", "graphql-yoga"}
_GQL_MIDDLEWARE = re.compile(r"^(graphqlHTTP|expressMiddleware|createHandler|createYoga|graphqlExpress)$")

_LANGS: dict[str, ts.Language] = {}


def _language(rel_path: str) -> ts.Language:
    if rel_path.endswith(".tsx"):
        key = "tsx"
    elif rel_path.endswith((".ts", ".mts", ".cts")):
        key = "ts"
    else:
        key = "js"
    if key not in _LANGS:
        raw = {"tsx": ts_ts.language_tsx, "ts": ts_ts.language_typescript, "js": ts_js.language}[key]()
        _LANGS[key] = ts.Language(raw)
    return _LANGS[key]


def parse_file(rel_path: str, text: str) -> dict:
    tree = ts.Parser(_language(rel_path)).parse(text.encode("utf-8", "replace"))
    return _FileParser(rel_path).run(tree.root_node)


# ---------------------------------------------------------------------------
# Small node helpers
# ---------------------------------------------------------------------------

def _txt(node: ts.Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node is not None else ""


def _line(node: ts.Node) -> int:
    return node.start_point[0] + 1


def _unwrap(node: ts.Node | None) -> ts.Node | None:
    while node is not None and node.type in _WRAPPERS:
        inner = [c for c in node.named_children if c.type != "comment"]
        if not inner:
            return node
        node = inner[0]
    return node


def _string_value(node: ts.Node | None) -> str | None:
    """Value of a plain string literal (or a template without substitutions)."""
    node = _unwrap(node)
    if node is None:
        return None
    if node.type == "string":
        return _txt(node)[1:-1]
    if node.type == "template_string" and not any(c.type == "template_substitution" for c in node.children):
        return _txt(node)[1:-1]
    return None


# res.type('csv') takes an extension or a full MIME type, like Express.
_MIME_SHORTHANDS = {
    "json": "application/json", "html": "text/html", "htm": "text/html", "text": "text/plain",
    "txt": "text/plain", "csv": "text/csv", "xml": "application/xml", "js": "text/javascript",
    "css": "text/css", "pdf": "application/pdf", "png": "image/png", "jpg": "image/jpeg",
    "jpeg": "image/jpeg", "svg": "image/svg+xml", "yaml": "application/yaml", "yml": "application/yaml",
    "bin": "application/octet-stream",
}


def _mime_type(value: str | None) -> str | None:
    """'csv' / '.csv' / 'text/csv; charset=utf-8' -> 'text/csv'. None if unknown or not a literal."""
    if not value:
        return None
    value = value.split(";")[0].strip().lower()
    if "/" in value:
        return value
    return _MIME_SHORTHANDS.get(value.lstrip("."))


def _args(call: ts.Node) -> list[ts.Node]:
    args = call.child_by_field_name("arguments")
    if args is None:
        return []
    if args.type == "template_string":       # tagged template: f`...`
        return []
    return [c for c in args.named_children if c.type != "comment"]


def _member_parts(node: ts.Node) -> tuple[ts.Node, str] | None:
    """(object, property) for `a.b` and `a['b']`; None otherwise."""
    if node.type == "member_expression":
        prop = node.child_by_field_name("property")
        return node.child_by_field_name("object"), _txt(prop)
    if node.type == "subscript_expression":
        key = _string_value(node.child_by_field_name("index"))
        if key is not None:
            return node.child_by_field_name("object"), key
    return None


def _dotted(node: ts.Node | None, limit: int = 6) -> str | None:
    """`module.exports.x` -> 'module.exports.x'; None if not a plain dotted chain."""
    parts: list[str] = []
    while node is not None and limit > 0:
        node = _unwrap(node)
        if node.type in ("identifier", "this"):
            parts.append(_txt(node))
            return ".".join(reversed(parts))
        mp = _member_parts(node)
        if mp is None:
            return None
        node, prop = mp
        parts.append(prop)
        limit -= 1
    return None


def _param_nodes(fn: ts.Node) -> list[ts.Node]:
    params = fn.child_by_field_name("parameters")
    if params is None:
        single = fn.child_by_field_name("parameter")     # `x => ...`
        return [single] if single is not None else []
    return [c for c in params.named_children if c.type != "comment"]


def _param_pattern(p: ts.Node) -> ts.Node:
    """Strip TS required/optional_parameter and default values down to the pattern."""
    if p.type in ("required_parameter", "optional_parameter"):
        p = p.child_by_field_name("pattern") or p
    if p.type == "assignment_pattern":
        p = p.child_by_field_name("left") or p
    return p


def _leading_comment(stmt: ts.Node) -> str | None:
    prev = stmt.prev_named_sibling
    if prev is None or prev.type != "comment" or prev.end_point[0] != stmt.start_point[0] - 1:
        return None
    raw = _txt(prev)
    if raw.startswith("/*"):
        raw = raw[2:-2] if raw.endswith("*/") else raw[2:]
        lines = [re.sub(r"^\s*\*+", "", ln).strip() for ln in raw.splitlines()]
    else:
        lines = [raw.lstrip("/").strip()]
    for ln in lines:
        if ln and not ln.startswith("@"):
            return ln
    return None


def literal_schema(node: ts.Node | None, locals_: dict | None = None, depth: int = 0) -> dict | None:
    """JSON Schema for a literal expression; None when the shape is unknown."""
    node = _unwrap(node)
    if node is None or depth > MAX_SCHEMA_DEPTH:
        return None
    t = node.type
    if t in ("string", "template_string"):
        return {"type": "string"}
    if t == "number":
        raw = _txt(node).lower()
        is_int = not any(ch in raw for ch in ".e") or raw.startswith("0x")
        return {"type": "integer" if is_int else "number"}
    if t in ("true", "false"):
        return {"type": "boolean"}
    if t == "null":
        return {"type": "null"}
    if t == "identifier" and locals_ and _txt(node) in locals_:
        return literal_schema(locals_[_txt(node)], None, depth + 1)
    if t == "object":
        props: dict = {}
        for c in node.named_children:
            if c.type == "pair":
                key = c.child_by_field_name("key")
                name = _string_value(key) if key is not None and key.type == "string" else _txt(key)
                if key is not None and key.type == "computed_property_name":
                    continue
                props[name] = literal_schema(c.child_by_field_name("value"), locals_, depth + 1) or {}
            elif c.type == "shorthand_property_identifier":
                props[_txt(c)] = (literal_schema(locals_[_txt(c)], None, depth + 1)
                                  if locals_ and _txt(c) in locals_ else None) or {}
        return {"type": "object", "properties": props}
    if t == "array":
        items = [c for c in node.named_children if c.type != "comment"]
        if not items:
            return {"type": "array"}
        return {"type": "array", "items": literal_schema(items[0], locals_, depth + 1) or {}}
    return None


# ---------------------------------------------------------------------------
# The walker
# ---------------------------------------------------------------------------

class _Frame:
    """Request/response usage collected for one function that looks like a handler."""

    __slots__ = ("info", "req", "res", "alias", "locals")

    def __init__(self, info: dict, req: str | None, res: str | None):
        self.info = info
        self.req = req
        self.res = res
        self.alias: dict[str, str] = {}      # local name -> "body"|"query"|"params"|"headers"
        self.locals: dict[str, ts.Node] = {}  # local name -> literal node (for res.json(x))


class _FileParser:
    def __init__(self, rel_path: str):
        self.file = rel_path
        self.scopes: dict[str, list] = {"m": [None, []]}
        self.bindings: dict[str, dict] = {"m": {}}
        self.exports: dict[str, dict] = {}
        self.export_all: list[str] = []
        self.handlers: dict[str, dict] = {}
        self.regs: list[dict] = []
        self.invokes: list[dict] = []
        self.listens: list[dict] = []
        self.unsupported: list[dict] = []
        self.warnings: list[str] = []
        self.scope_stack: list[str] = ["m"]
        self.frames: list[_Frame] = []
        self.fn_ids: dict[tuple[int, int], str] = {}
        self.cond = 0
        self.loop = 0
        self.depth = 0
        self.too_deep_warned = False

    # -- entry -------------------------------------------------------------

    def run(self, root: ts.Node) -> dict:
        if root.has_error:
            err = _first_error(root)
            line = _line(err) if err is not None else 1
            self.warnings.append(f"{self.file}:{line}: syntax error; facts may be partial")
        self.visit(root)
        return {
            "v": FACTS_VERSION,
            "scopes": self.scopes,
            "bindings": self.bindings,
            "exports": self.exports,
            "export_all": self.export_all,
            "handlers": self.handlers,
            "regs": self.regs,
            "invokes": self.invokes,
            "listens": self.listens,
            "unsupported": self.unsupported,
            "warnings": self.warnings,
        }

    @property
    def scope(self) -> str:
        return self.scope_stack[-1]

    # -- generic traversal -------------------------------------------------

    def visit(self, node: ts.Node) -> None:
        if self.depth > MAX_WALK_DEPTH:
            if not self.too_deep_warned:
                self.too_deep_warned = True
                self.warnings.append(f"{self.file}:{_line(node)}: nesting too deep; rest of the block skipped")
            return
        self.depth += 1
        try:
            self._dispatch(node)
        finally:
            self.depth -= 1

    def _children(self, node: ts.Node) -> None:
        for c in node.named_children:
            self.visit(c)

    def _dispatch(self, node: ts.Node) -> None:
        t = node.type
        if t in _FUNCTIONS:
            self.function(node)
        elif t == "call_expression":
            self.call(node)
        elif t in ("member_expression", "subscript_expression"):
            self.member(node)
            self._children(node)
        elif t == "variable_declarator":
            self.declarator(node)
        elif t == "assignment_expression":
            self.assignment(node)
        elif t == "import_statement":
            self.import_stmt(node)
        elif t == "export_statement":
            self.export_stmt(node)
        elif t in ("class_declaration", "class"):
            self.class_decl(node)
        elif t == "return_statement":
            self.return_stmt(node)
        elif t in _CONDITIONALS:
            self._nested(node, cond=1)
        elif t in _LOOPS:
            self._nested(node, cond=1, loop=1)
        elif t == "binary_expression" and _txt(node.child_by_field_name("operator")) in ("&&", "||", "??"):
            self.visit(node.child_by_field_name("left"))
            self._nested(node.child_by_field_name("right"), cond=1, descend_self=True)
        elif t in ("comment", "string", "number", "regex", "template_string") and not node.named_child_count:
            return
        else:
            self._children(node)

    def _nested(self, node: ts.Node | None, cond: int = 0, loop: int = 0, descend_self: bool = False) -> None:
        if node is None:
            return
        self.cond += cond
        self.loop += loop
        try:
            if descend_self:
                self.visit(node)
            else:
                self._children(node)
        finally:
            self.cond -= cond
            self.loop -= loop

    # -- refs --------------------------------------------------------------

    def ref(self, node: ts.Node | None, depth: int = 0, name_hint: str | None = None) -> dict:
        """Describe an expression without evaluating it (see module docstring)."""
        node = _unwrap(node)
        if node is None:
            return {"t": "?", "x": ""}
        if depth > MAX_EXPR_DEPTH:
            return {"t": "?", "x": _txt(node)[:60]}
        t = node.type
        d = depth + 1
        if t in _FUNCTIONS:
            return {"t": "fn", "h": self.function(node, name_hint)}
        if t == "string":
            return {"t": "str", "v": _txt(node)[1:-1]}
        if t == "template_string":
            parts = []
            for c in node.named_children:
                if c.type == "template_substitution":
                    inner = [x for x in c.named_children if x.type != "comment"]
                    parts.append(self.ref(inner[0] if inner else None, d))
                elif c.type in ("string_fragment", "escape_sequence"):
                    parts.append({"t": "str", "v": _txt(c)})
            return {"t": "tpl", "parts": parts}
        if t == "number":
            try:
                raw = _txt(node).replace("_", "")
                return {"t": "num", "v": int(raw, 0) if raw.isdigit() or raw.startswith("0x") else float(raw)}
            except ValueError:
                return {"t": "?", "x": _txt(node)}
        if t in ("true", "false"):
            return {"t": "bool", "v": t == "true"}
        if t in ("null", "undefined"):
            return {"t": "null"}
        if t == "regex":
            return {"t": "regex", "v": _txt(node)}
        if t == "identifier":
            return {"t": "id", "n": _txt(node), "s": self.scope}
        if t in ("member_expression", "subscript_expression"):
            mp = _member_parts(node)
            if mp is not None:
                return {"t": "mem", "o": self.ref(mp[0], d), "p": mp[1]}
            return {"t": "dyn", "o": self.ref(node.child_by_field_name("object"), d)}
        if t == "binary_expression":
            return {"t": "bin", "op": _txt(node.child_by_field_name("operator")),
                    "l": self.ref(node.child_by_field_name("left"), d),
                    "r": self.ref(node.child_by_field_name("right"), d)}
        if t in ("call_expression", "new_expression"):
            return self._call_ref(node, d)
        if t == "object":
            return {"t": "obj", "props": self._object_props(node, d)}
        if t == "array":
            items = [c for c in node.named_children if c.type != "comment"][:MAX_OBJ_PROPS]
            return {"t": "arr", "items": [self.ref(c, d) for c in items]}
        if t == "assignment_expression":       # const app = module.exports = express()
            return self.ref(node.child_by_field_name("right"), d, name_hint)
        if t in ("class", "class_declaration"):
            return {"t": "obj", "props": self._class_methods(node)}
        if t == "await_expression":
            inner = [c for c in node.named_children if c.type != "comment"]
            return self.ref(inner[0] if inner else None, d)
        return {"t": "?", "x": _txt(node)[:60]}

    def _call_ref(self, node: ts.Node, depth: int) -> dict:
        is_new = node.type == "new_expression"
        callee = node.child_by_field_name("constructor" if is_new else "function")
        args = _args(node)
        if not is_new and callee is not None and callee.type in ("import", "identifier") \
                and (callee.type == "import" or _txt(callee) == "require"):
            src = _string_value(args[0]) if args else None
            if src is not None:
                return {"t": "req", "src": src}
        return {"t": "new" if is_new else "call", "f": self.ref(callee, depth),
                "a": [self.ref(a, depth) for a in args[:MAX_OBJ_PROPS]],
                "line": _line(node), "col": node.start_point[1]}

    def _object_props(self, node: ts.Node, depth: int) -> dict:
        props: dict = {}
        for c in node.named_children[: MAX_OBJ_PROPS * 2]:
            if c.type == "pair":
                key = c.child_by_field_name("key")
                if key is None or key.type == "computed_property_name":
                    continue
                name = _string_value(key) if key.type == "string" else _txt(key)
                props[name] = self.ref(c.child_by_field_name("value"), depth, name_hint=name)
            elif c.type == "shorthand_property_identifier":
                props[_txt(c)] = {"t": "id", "n": _txt(c), "s": self.scope}
            elif c.type == "method_definition":
                name = _txt(c.child_by_field_name("name"))
                props[name] = {"t": "fn", "h": self.function(c, name)}
        return props

    def _class_methods(self, node: ts.Node) -> dict:
        body = node.child_by_field_name("body")
        props: dict = {}
        for c in body.named_children if body is not None else []:
            if c.type == "method_definition":
                name = _txt(c.child_by_field_name("name"))
                if name != "constructor":
                    props[name] = {"t": "fn", "h": self.function(c, name)}
            elif c.type in ("public_field_definition", "field_definition"):
                # class C { create = async (req, res) => {...} }
                name_node = c.child_by_field_name("name") or c.child_by_field_name("property")
                value = c.child_by_field_name("value")
                if name_node is not None and value is not None:
                    props[_txt(name_node)] = self.ref(value, 1, _txt(name_node))
        return props

    # -- bindings ----------------------------------------------------------

    def bind(self, name: str, value: dict | None, scope: str | None = None) -> None:
        table = self.bindings.setdefault(scope or self.scope, {})
        if table.get(name) is None:
            table[name] = value

    def bind_pattern(self, pattern: ts.Node, value: dict | None) -> None:
        pattern = _unwrap(pattern)
        if pattern.type == "identifier":
            self.bind(_txt(pattern), value)
        elif pattern.type == "object_pattern":
            for c in pattern.named_children:
                if c.type == "shorthand_property_identifier_pattern":
                    self.bind(_txt(c), {"t": "mem", "o": value, "p": _txt(c)} if value else None)
                elif c.type == "object_assignment_pattern":
                    left = c.child_by_field_name("left")
                    if left is not None:
                        self.bind(_txt(left), {"t": "mem", "o": value, "p": _txt(left)} if value else None)
                elif c.type == "pair_pattern":
                    key, val = c.child_by_field_name("key"), c.child_by_field_name("value")
                    if key is not None and val is not None:
                        k = _string_value(key) if key.type == "string" else _txt(key)
                        self.bind_pattern(val, {"t": "mem", "o": value, "p": k} if value else None)

    def declarator(self, node: ts.Node) -> None:
        name = node.child_by_field_name("name")
        value = node.child_by_field_name("value")
        if name is None:
            return
        hint = _txt(name) if name.type == "identifier" else None
        self.bind_pattern(name, self.ref(value, name_hint=hint) if value is not None else None)
        if value is not None:
            self.frame_declarator(name, value)
            self.visit(value)

    def assignment(self, node: ts.Node) -> None:
        left = node.child_by_field_name("left")
        right = node.child_by_field_name("right")
        dotted = _dotted(left)
        if dotted is not None and right is not None:
            hint = dotted.rsplit(".", 1)[-1]
            if dotted in ("module.exports", "exports"):
                if dotted == "module.exports" or _unwrap(right).type != "identifier":
                    self.exports["default"] = self.ref(right, name_hint=None)
            elif dotted.startswith(("module.exports.", "exports.")) and dotted.count(".") == (
                    2 if dotted.startswith("module.") else 1):
                self.exports[hint] = self.ref(right, name_hint=hint)
            elif "." not in dotted:
                self._assign_identifier(dotted, self.ref(right, name_hint=hint))
        if right is not None:
            self.visit(right)
        if left is not None and left.type not in ("identifier",):
            self.visit(left)

    def _assign_identifier(self, name: str, value: dict) -> None:
        for sid in reversed(self.scope_stack):
            if name in self.bindings.get(sid, {}):
                self.bind(name, value, sid)
                return
        self.bind(name, value, "m")

    # -- modules -----------------------------------------------------------

    def import_stmt(self, node: ts.Node) -> None:
        src_node = node.child_by_field_name("source")
        src = _string_value(src_node)
        for c in node.named_children:
            if c.type == "import_require_clause":       # import x = require('y')
                ident = next((x for x in c.named_children if x.type == "identifier"), None)
                req_src = _string_value(c.child_by_field_name("source"))
                if ident is not None and req_src is not None:
                    self.bind(_txt(ident), {"t": "req", "src": req_src})
                    self.note_module(req_src, node)
        if src is None:
            return
        self.note_module(src, node)
        clause = next((c for c in node.named_children if c.type == "import_clause"), None)
        if clause is None:
            return
        for c in clause.named_children:
            if c.type == "identifier":
                self.bind(_txt(c), {"t": "imp", "src": src, "name": "default"})
            elif c.type == "namespace_import":
                ident = next((x for x in c.named_children if x.type == "identifier"), None)
                if ident is not None:
                    self.bind(_txt(ident), {"t": "imp", "src": src, "name": "*"})
            elif c.type == "named_imports":
                for spec in c.named_children:
                    if spec.type != "import_specifier":
                        continue
                    name = spec.child_by_field_name("name")
                    alias = spec.child_by_field_name("alias") or name
                    imported = _string_value(name) if name.type == "string" else _txt(name)
                    self.bind(_txt(alias), {"t": "imp", "src": src, "name": imported})

    def export_stmt(self, node: ts.Node) -> None:
        src = _string_value(node.child_by_field_name("source"))
        decl = node.child_by_field_name("declaration")
        value = node.child_by_field_name("value")
        is_default = any(c.type == "default" for c in node.children)
        if src is not None:
            self.note_module(src, node)
        clause = next((c for c in node.named_children if c.type == "export_clause"), None)
        ns = next((c for c in node.named_children if c.type == "namespace_export"), None)
        if clause is not None:
            for spec in clause.named_children:
                if spec.type != "export_specifier":
                    continue
                name = spec.child_by_field_name("name")
                alias = spec.child_by_field_name("alias") or name
                local = _txt(name)
                exported = _txt(alias)
                if src is not None:
                    self.exports[exported] = {"t": "imp", "src": src, "name": local}
                else:
                    self.exports[exported] = {"t": "id", "n": local, "s": "m"}
            return
        if ns is not None and src is not None:
            ident = next((x for x in ns.named_children if x.type in ("identifier", "string")), None)
            if ident is not None:
                self.exports[_txt(ident)] = {"t": "imp", "src": src, "name": "*"}
            return
        if src is not None and not is_default:          # export * from './x'
            self.export_all.append(src)
            return
        if decl is not None:
            if is_default:
                name_node = decl.child_by_field_name("name")
                self.exports["default"] = self.ref(decl, name_hint=_txt(name_node) or None)
                if name_node is not None:
                    self.bind(_txt(name_node), self.exports["default"])
                if decl.type not in _FUNCTIONS:
                    self.visit(decl)
                return
            self.visit(decl)
            for name in _declared_names(decl):
                self.exports[name] = {"t": "id", "n": name, "s": "m"}
            return
        if value is not None:
            self.exports["default"] = self.ref(value)
            self.visit(value)
            return
        # TS `export = x`
        rest = [c for c in node.named_children if c.type != "comment"]
        if rest and any(c.type == "=" for c in node.children):
            self.exports["default"] = self.ref(rest[-1])
            self.visit(rest[-1])

    def note_module(self, src: str, node: ts.Node) -> None:
        base = src.split("/")[0] if not src.startswith("@") else "/".join(src.split("/")[:2])
        if src in _WS_MODULES or base in _WS_MODULES:
            self.unsupported.append({"kind": "websocket", "file": self.file, "line": _line(node),
                                     "detail": _WS_MODULES.get(src) or _WS_MODULES[base]})
        elif src in _GQL_MODULES or base in _GQL_MODULES:
            self.unsupported.append({"kind": "graphql", "file": self.file, "line": _line(node),
                                     "detail": f"GraphQL server ({src})"})

    def class_decl(self, node: ts.Node) -> None:
        name = node.child_by_field_name("name")
        methods = self._class_methods(node)
        if name is not None and node.type == "class_declaration":
            self.bind(_txt(name), {"t": "obj", "props": methods})
        for c in node.named_children:
            if c.type == "class_heritage":
                self.visit(c)

    # -- functions ---------------------------------------------------------

    def function(self, node: ts.Node, name_hint: str | None = None) -> str:
        """Record a function once (idempotent) and walk its body in a new scope."""
        key = (node.start_byte, node.end_byte)
        if key in self.fn_ids:
            return self.fn_ids[key]
        hid = f"f{len(self.fn_ids)}"
        self.fn_ids[key] = hid
        name_node = node.child_by_field_name("name")
        name = _txt(name_node) if name_node is not None and node.type != "method_definition" else None
        name = name or name_hint
        if node.type == "method_definition":
            name = name_hint or _txt(name_node)
        if name and node.type in ("function_declaration", "generator_function_declaration"):
            self.bind(name, {"t": "fn", "h": hid})

        params = [_param_pattern(p) for p in _param_nodes(node)]
        param_names = [_txt(p) if p.type == "identifier" else None for p in params]
        info: dict = {"name": name, "line": _line(node), "nparams": len(params), "returns": None}
        self.handlers[hid] = info
        self.scopes[hid] = [self.scope, param_names]

        frame = None
        if 2 <= len(params) <= 4:
            req_i, res_i = (1, 2) if len(params) == 4 else (0, 1)
            frame = _Frame(info, param_names[req_i], param_names[res_i])
            if params[req_i].type == "object_pattern":
                self._alias_from_pattern(frame, params[req_i])

        self.scope_stack.append(hid)
        if frame is not None:
            self.frames.append(frame)
        try:
            body = node.child_by_field_name("body")
            for p in params:                          # default values may contain code
                if p.type != "identifier":
                    self.visit(p)
            if body is not None:
                if body.type != "statement_block" and node.type == "arrow_function":
                    info["returns"] = self.ref(body)
                self.visit(body)
        finally:
            self.scope_stack.pop()
            if frame is not None:
                self.frames.pop()
        return hid

    def return_stmt(self, node: ts.Node) -> None:
        inner = [c for c in node.named_children if c.type != "comment"]
        if inner and self.scope != "m":
            info = self.handlers.get(self.scope)
            if info is not None and info.get("returns") is None:
                info["returns"] = self.ref(inner[0])
        self._children(node)

    # -- request/response analysis -----------------------------------------

    def _frame_for(self, name: str, kind: str) -> _Frame | None:
        for f in reversed(self.frames):
            if (kind == "req" and (f.req == name or name in f.alias)) or (kind == "res" and f.res == name):
                return f
        return None

    def _alias_from_pattern(self, frame: _Frame, pattern: ts.Node) -> None:
        for c in pattern.named_children:
            key = None
            local = None
            if c.type == "shorthand_property_identifier_pattern":
                key = local = _txt(c)
            elif c.type == "pair_pattern":
                key = _txt(c.child_by_field_name("key"))
                val = c.child_by_field_name("value")
                local = _txt(val) if val is not None and val.type == "identifier" else None
            if key in ("body", "query", "params", "headers") and local:
                frame.alias[local] = key

    def _req_source(self, node: ts.Node) -> tuple[_Frame, str] | None:
        """For `req.body` / `body` (alias) / `req.query`: (frame, 'body'|'query'|...)."""
        node = _unwrap(node)
        if node.type == "identifier":
            f = self._frame_for(_txt(node), "req")
            if f is not None and _txt(node) in f.alias:
                return f, f.alias[_txt(node)]
            return None
        mp = _member_parts(node)
        if mp is not None and _unwrap(mp[0]).type == "identifier":
            f = self._frame_for(_txt(_unwrap(mp[0])), "req")
            if f is not None and f.req == _txt(_unwrap(mp[0])) and mp[1] in ("body", "query", "params", "headers"):
                return f, mp[1]
        return None

    def _record(self, frame: _Frame, kind: str, field: str | None, schema: dict | None = None) -> None:
        info = frame.info
        if kind == "body":
            body = info.setdefault("body", {"fields": {}, "whole": False})
            if field is None:
                body["whole"] = True
            elif field not in body["fields"] or schema:
                body["fields"][field] = schema or {}
        elif kind in ("query", "params", "headers") and field:
            bucket = info.setdefault(kind, [])
            if field not in bucket:
                bucket.append(field)

    def frame_declarator(self, name: ts.Node, value: ts.Node) -> None:
        if not self.frames:
            return
        value_u = _unwrap(value)
        if name.type == "identifier" and value_u.type in ("object", "array"):
            self.frames[-1].locals[_txt(name)] = value_u
            return
        if name.type != "object_pattern":
            return
        if value_u.type == "identifier":
            f = self._frame_for(_txt(value_u), "req")
            if f is not None and f.req == _txt(value_u):
                self._alias_from_pattern(f, name)
                return
        src = self._req_source(value_u)
        if src is None:
            return
        frame, kind = src
        for c in name.named_children:
            field, schema = None, None
            if c.type == "shorthand_property_identifier_pattern":
                field = _txt(c)
            elif c.type == "object_assignment_pattern":
                left = c.child_by_field_name("left")
                field = _txt(left)
                schema = literal_schema(c.child_by_field_name("right"))
            elif c.type == "pair_pattern":
                key = c.child_by_field_name("key")
                field = _string_value(key) if key is not None and key.type == "string" else _txt(key)
            if field:
                if kind == "query":
                    schema = None
                self._record(frame, kind, field, schema)

    def member(self, node: ts.Node) -> None:
        if not self.frames:
            return
        mp = _member_parts(node)
        if mp is None:
            return
        obj, prop = mp
        src = self._req_source(obj)
        if src is not None:                       # req.body.x / body.x
            self._record(src[0], src[1], prop)
            return
        src = self._req_source(node)
        if src is not None and src[1] == "body":  # bare req.body
            parent = node.parent
            if parent is None or _member_parts(parent) is None or parent.child_by_field_name("object") != node:
                self._record(src[0], "body", None)

    def call(self, node: ts.Node) -> None:
        callee = _unwrap(node.child_by_field_name("function"))
        args = _args(node)
        if callee is not None and callee.type in ("identifier", "import") and (
                callee.type == "import" or _txt(callee) == "require"):
            src = _string_value(args[0]) if args else None
            if src is not None:
                self.note_module(src, node)
        mp = _member_parts(callee) if callee is not None else None
        if mp is not None:
            obj, prop = mp
            if self.frames and self._analyze_call(node, obj, prop, args):
                pass
            elif self._registration(node, callee, obj, prop, args):
                return
        elif callee is not None and callee.type == "subscript_expression" and len(args) >= 2 and self.loop:
            self.regs.append({"k": "dyn", "target": self.ref(callee.child_by_field_name("object")),
                              "line": _line(node)})
        if not self.frames and args and callee is not None and callee.type in (
                "identifier", "call_expression", "member_expression"):
            if any(_unwrap(a).type == "identifier" for a in args):
                self.invokes.append({"f": self.ref(callee), "a": [self.ref(a) for a in args[:8]],
                                     "line": _line(node), "col": node.start_point[1]})
        self._children(node)

    def _analyze_call(self, node: ts.Node, obj: ts.Node, prop: str, args: list[ts.Node]) -> bool:
        """req.get('X') headers and res.*(...) responses. True if it was one."""
        obj_u = _unwrap(obj)
        if obj_u.type == "identifier" and prop in ("get", "header"):
            f = self._frame_for(_txt(obj_u), "req")
            if f is not None and f.req == _txt(obj_u):
                name = _string_value(args[0]) if args else None
                if name:
                    self._record(f, "headers", name)
                return True
        if prop not in ("json", "send", "sendStatus", "end", "jsonp", "redirect", "render", "sendFile"):
            return False
        status = None
        explicit_type = None  # res.type('csv') / res.set('Content-Type', ...) earlier in the chain
        cur = obj_u
        for _ in range(8):
            if cur.type == "identifier":
                break
            if cur.type != "call_expression":
                return False
            inner = _member_parts(_unwrap(cur.child_by_field_name("function")) or cur)
            if inner is None:
                return False
            a = _args(cur)
            if inner[1] == "status" and status is None:
                if a and _unwrap(a[0]).type == "number":
                    status = _txt(_unwrap(a[0]))
            elif inner[1] in ("type", "contentType") and explicit_type is None and a:
                explicit_type = _mime_type(_string_value(a[0]))
            elif inner[1] in ("set", "header", "setHeader") and explicit_type is None and len(a) >= 2:
                if (_string_value(a[0]) or "").lower() == "content-type":
                    explicit_type = _mime_type(_string_value(a[1]))
            cur = _unwrap(inner[0])
        f = self._frame_for(_txt(cur), "res") if cur.type == "identifier" else None
        if f is None:
            return False
        resp: dict = {}
        if prop == "sendStatus":
            if not args or _unwrap(args[0]).type != "number":
                return True
            status = _txt(_unwrap(args[0]))
        elif prop == "redirect":
            status = status or "302"
        elif prop in ("json", "jsonp"):
            resp["contentType"] = "application/json"
            schema = literal_schema(args[0], f.locals) if args else None
            if schema is not None:
                resp["schema"] = schema
        elif prop == "send" and args:
            schema = literal_schema(args[0], f.locals)
            if schema is not None:
                is_json = schema.get("type") in ("object", "array")
                resp["contentType"] = "application/json" if is_json else "text/html"
                resp["schema"] = schema
        elif prop == "render":
            resp["contentType"] = "text/html"
        if explicit_type and prop not in ("sendStatus", "redirect"):
            resp["contentType"] = explicit_type
            if "schema" in resp and not explicit_type.endswith("json"):
                resp["schema"] = {"type": "string"}
        status = status or "200"
        responses = f.info.setdefault("responses", {})
        prev = responses.get(status)
        if prev is None or ("schema" not in prev and "schema" in resp):
            responses[status] = resp
        return True

    # -- registrations -----------------------------------------------------

    def _registration(self, node: ts.Node, callee: ts.Node, obj: ts.Node, prop: str,
                      args: list[ts.Node]) -> bool:
        """app.get/post/.../use/listen and route() chains. True if recorded."""
        obj_u = _unwrap(obj)
        line = _line(callee.child_by_field_name("property") or node) if callee.type == "member_expression" \
            else _line(node)
        if prop == "listen":
            self.listens.append({"target": self.ref(obj_u), "port": self.ref(args[0]) if args else None,
                                 "line": line})
            return False
        if prop == "use" and args:
            reg = {"k": "use", "target": self.ref(obj_u), "args": [self.ref(a) for a in args],
                   "line": line, "col": node.start_point[1], "cond": self.cond > 0, "scope": self.scope}
            self.regs.append(reg)
            self._graphql_mount(node, args)
            for a in args:
                self.visit(a)
            return True
        if prop not in ROUTE_METHODS:
            return False
        base = _route_base(obj_u)
        if base is not None:                        # x.route('/p').get(h).post(h)
            target, path_node = base
            handlers = args
            if not handlers:
                return False
        else:
            if len(args) < 2 or obj_u.type == "call_expression":
                return False
            target, path_node, handlers = obj_u, args[0], args[1:]
        stmt = _statement_of(node)
        reg = {"k": "route", "m": prop, "target": self.ref(target), "path": self.ref(path_node),
               "args": [self.ref(h) for h in handlers], "line": line, "col": node.start_point[1],
               "cond": self.cond > 0, "loop": self.loop > 0, "scope": self.scope,
               "summary": _leading_comment(stmt) if stmt is not None else None}
        self.regs.append(reg)
        for h in handlers:
            self.visit(h)
        if base is None:
            self.visit(path_node)
        else:
            self.visit(obj_u)                         # inner chain links register themselves
        return True

    def _graphql_mount(self, node: ts.Node, args: list[ts.Node]) -> None:
        path = _string_value(args[0])
        for a in args:
            a = _unwrap(a)
            name = ""
            if a.type in ("call_expression", "new_expression"):
                name = (_dotted(a.child_by_field_name("function")) or "").rsplit(".", 1)[-1]
            if _GQL_MIDDLEWARE.match(name) or (path and "graphql" in path.lower() and a is not _unwrap(args[0])):
                self.unsupported.append({"kind": "graphql", "file": self.file, "line": _line(node),
                                         "detail": f"GraphQL endpoint mounted at {path or '(no path)'}"})
                return


def _route_base(obj: ts.Node) -> tuple[ts.Node, ts.Node] | None:
    """For a chain `x.route(p).get(...)...`, return (x, p)."""
    cur = obj
    for _ in range(12):
        if cur is None or cur.type != "call_expression":
            return None
        callee = _unwrap(cur.child_by_field_name("function"))
        mp = _member_parts(callee) if callee is not None else None
        if mp is None:
            return None
        if mp[1] == "route":
            a = _args(cur)
            return (_unwrap(mp[0]), a[0]) if a else None
        if mp[1] not in ROUTE_METHODS:
            return None
        cur = _unwrap(mp[0])
    return None


def _statement_of(node: ts.Node) -> ts.Node | None:
    cur = node
    for _ in range(30):
        parent = cur.parent
        if parent is None:
            return None
        if parent.type in ("program", "statement_block", "switch_case", "switch_default", "class_body"):
            return cur
        cur = parent
    return None


def _declared_names(decl: ts.Node) -> list[str]:
    if decl.type in ("lexical_declaration", "variable_declaration"):
        out = []
        for d in decl.named_children:
            if d.type == "variable_declarator":
                n = d.child_by_field_name("name")
                if n is not None and n.type == "identifier":
                    out.append(_txt(n))
        return out
    name = decl.child_by_field_name("name")
    return [_txt(name)] if name is not None else []


def _first_error(node: ts.Node) -> ts.Node | None:
    stack = [node]
    while stack:
        n = stack.pop()
        if n.is_error or n.is_missing:
            return n
        stack.extend(reversed([c for c in n.children if c.has_error or c.is_missing]))
    return None
