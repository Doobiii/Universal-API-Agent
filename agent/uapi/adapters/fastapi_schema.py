"""FastAPI adapter: Python type annotations / Pydantic models -> JSON Schema 2020-12.

Model components are registered under an internal key ("file::Name") and
referenced with a placeholder ``$ref``; ``finalize`` picks the public component
names (namespacing on collisions) and rewrites every placeholder.
"""

from __future__ import annotations

import ast
import copy

from .fastapi_index import MISSING, Index
from .fastapi_parse import expr as encode_expr

MAX_TYPE_DEPTH = 32
REF_PREFIX = "#/components/schemas/"
_PLACEHOLDER = REF_PREFIX + "\x00"

_SCALARS = {
    "int": {"type": "integer"}, "float": {"type": "number"}, "str": {"type": "string"},
    "bool": {"type": "boolean"}, "bytes": {"type": "string", "format": "binary"},
    "Decimal": {"type": "number"}, "complex": {"type": "string"},
    "datetime": {"type": "string", "format": "date-time"},
    "date": {"type": "string", "format": "date"}, "time": {"type": "string", "format": "time"},
    "timedelta": {"type": "string", "format": "duration"},
    "UUID": {"type": "string", "format": "uuid"}, "UUID1": {"type": "string", "format": "uuid"},
    "UUID3": {"type": "string", "format": "uuid"}, "UUID4": {"type": "string", "format": "uuid"},
    "UUID5": {"type": "string", "format": "uuid"},
    "EmailStr": {"type": "string", "format": "email"}, "NameEmail": {"type": "string", "format": "name-email"},
    "HttpUrl": {"type": "string", "format": "uri"}, "AnyUrl": {"type": "string", "format": "uri"},
    "AnyHttpUrl": {"type": "string", "format": "uri"}, "FileUrl": {"type": "string", "format": "uri"},
    "IPv4Address": {"type": "string", "format": "ipv4"}, "IPv6Address": {"type": "string", "format": "ipv6"},
    "IPvAnyAddress": {"type": "string", "format": "ipvanyaddress"},
    "SecretStr": {"type": "string", "format": "password", "writeOnly": True},
    "SecretBytes": {"type": "string", "format": "password", "writeOnly": True},
    "Path": {"type": "string", "format": "path"}, "FilePath": {"type": "string", "format": "file-path"},
    "DirectoryPath": {"type": "string", "format": "directory-path"},
    "Json": {"type": "string"}, "PositiveInt": {"type": "integer", "exclusiveMinimum": 0},
    "NegativeInt": {"type": "integer", "exclusiveMaximum": 0},
    "NonNegativeInt": {"type": "integer", "minimum": 0}, "PositiveFloat": {"type": "number", "exclusiveMinimum": 0},
    "StrictStr": {"type": "string"}, "StrictInt": {"type": "integer"}, "StrictBool": {"type": "boolean"},
    "StrictFloat": {"type": "number"},
    "UploadFile": {"type": "string", "format": "binary"},
}
_ANY = {"Any", "object", "JsonValue"}
_NONE = {"None", "NoneType"}
_ARRAYS = {"list", "List", "Sequence", "MutableSequence", "Iterable", "Collection", "Iterator", "deque", "Deque"}
_SETS = {"set", "Set", "frozenset", "FrozenSet", "AbstractSet", "MutableSet"}
_DICTS = {"dict", "Dict", "Mapping", "MutableMapping", "DefaultDict", "defaultdict", "OrderedDict"}
_WRAPPERS = {"ClassVar", "Final", "Required", "NotRequired", "ReadOnly"}
_MODEL_BASES = {"BaseModel", "SQLModel", "GenericModel", "RootModel", "BaseSettings"}
_ENUM_BASES = {"Enum", "IntEnum", "StrEnum", "Flag", "IntFlag"}

# Field()/Query()/... keyword -> JSON Schema keyword
_CONSTRAINTS = {
    "ge": "minimum", "le": "maximum", "gt": "exclusiveMinimum", "lt": "exclusiveMaximum",
    "multiple_of": "multipleOf", "pattern": "pattern", "regex": "pattern",
    "description": "description", "title": "title", "examples": "examples", "example": "examples",
    "deprecated": "deprecated",
}


def last(name: str | None) -> str:
    return (name or "").rsplit(".", 1)[-1]


def nullable(schema: dict) -> dict:
    return {"anyOf": [schema, {"type": "null"}]}


class SchemaBuilder:
    def __init__(self, index: Index):
        self.ix = index
        self.components: dict[str, dict] = {}       # key -> schema
        self.display: dict[str, tuple[str, str]] = {}  # key -> (file, display name)
        self.warnings: list[str] = []

    def warn(self, msg: str) -> None:
        if msg not in self.warnings:
            self.warnings.append(msg)

    # -- classification ----------------------------------------------------------------

    def class_kind(self, file: str, name: str, depth: int = 0) -> str:
        """"model", "enum" or "class" for a project class."""
        cls = self.ix.file_facts(file).get("classes", {}).get(name)
        if not cls or depth > MAX_TYPE_DEPTH:
            return "class"
        if cls.get("dataclass"):
            return "model"
        for base in cls.get("bases", []):
            base_name = base.get("n") or (base.get("sub") or {}).get("n")
            if not base_name:
                continue
            sym = self.ix.lookup(file, base_name)
            if sym and sym[0] == "class" and sym[1:] != (file, name):
                kind = self.class_kind(sym[1], sym[2], depth + 1)
                if kind != "class":
                    return kind
                continue
            base_last = last(sym[1]) if sym and sym[0] == "ext" else last(base_name)
            if base_last in _MODEL_BASES:
                return "model"
            if base_last in _ENUM_BASES:
                return "enum"
        return "class"

    def resolve_type_name(self, file: str, name: str):
        """(kind, data): ("class", sym) | ("alias", (file, expr)) | ("builtin", lastname) | ("typevar", None)."""
        sym = self.ix.lookup(file, name)
        if sym and sym[0] == "class":
            return "class", sym
        if sym and sym[0] == "var":
            f2, value = self.ix.var_value(sym)
            if "call" in value and last(value["call"]) in ("TypeVar", "ParamSpec", "NewType"):
                if last(value["call"]) == "NewType" and len(value.get("args", [])) > 1:
                    return "alias", (f2, value["args"][1])
                return "typevar", None
            return "alias", (f2, value)
        if sym and sym[0] == "ext":
            return "builtin", last(sym[1])
        return "builtin", last(name)

    def is_scalar(self, file: str, e: dict | None, depth: int = 0) -> bool:
        """FastAPI's field_annotation_is_scalar: not a model, sequence, dict or upload."""
        if e is None or depth > MAX_TYPE_DEPTH:
            return True
        if "c" in e:
            if isinstance(e["c"], str):
                return self.is_scalar(file, _parse_forward(e["c"]), depth + 1)
            return True
        if "op" in e and e["op"] == "BitOr":
            return self.is_scalar(file, e["l"], depth + 1) and self.is_scalar(file, e["r"], depth + 1)
        if "n" in e:
            kind, data = self.resolve_type_name(file, e["n"])
            if kind == "class":
                return self.class_kind(data[1], data[2]) != "model"
            if kind == "alias":
                return self.is_scalar(data[0], data[1], depth + 1)
            return data not in (_ARRAYS | _SETS | _DICTS | {"tuple", "Tuple", "UploadFile"}) if kind == "builtin" else True
        if "sub" in e:
            base = last((e["sub"] or {}).get("n"))
            if base in ("Optional", "Union"):
                return all(self.is_scalar(file, a, depth + 1) for a in e["args"])
            if base == "Annotated":
                return self.is_scalar(file, e["args"][0] if e["args"] else None, depth + 1)
            if base == "Literal":
                return True
            return False
        return True

    def is_upload(self, file: str, e: dict | None, depth: int = 0) -> bool:
        if not e or depth > 8:
            return False
        if "n" in e:
            return last(e["n"]) == "UploadFile"
        if "sub" in e:
            return any(self.is_upload(file, a, depth + 1) for a in e["args"])
        if "op" in e:
            return self.is_upload(file, e["l"], depth + 1) or self.is_upload(file, e["r"], depth + 1)
        return False

    # -- type -> schema ------------------------------------------------------------------

    def type_schema(self, file: str, e: dict | None, env: dict | None = None, depth: int = 0) -> dict:
        if e is None:
            return {}
        if depth > MAX_TYPE_DEPTH:
            self.warn(f"{file}:0: type annotation too deeply nested")
            return {}
        d = depth + 1
        if "c" in e:
            if e["c"] is None:
                return {"type": "null"}
            if isinstance(e["c"], str):
                return self.type_schema(file, _parse_forward(e["c"]), env, d)
            return {}
        if "op" in e and e["op"] == "BitOr":
            return self._union(file, _flatten_or(e), env, d)
        if "n" in e:
            return self._named(file, e["n"], env, d)
        if "sub" in e:
            return self._subscript(file, e, env, d)
        if "call" in e:
            return self._con_call(file, e, env, d)
        if "ellipsis" in e:
            return {}
        self.warn(f"{file}:0: unsupported type annotation {e.get('unk', e)!r}")
        return {}

    def _named(self, file: str, name: str, env: dict | None, depth: int) -> dict:
        if env and name in env:
            return copy.deepcopy(env[name])
        kind, data = self.resolve_type_name(file, name)
        if kind == "class":
            return self.class_ref(data[1], data[2])
        if kind == "alias":
            return self.type_schema(data[0], data[1], env, depth)
        if kind == "typevar":
            return {}
        if data in _SCALARS:
            return dict(_SCALARS[data])
        if data in _NONE:
            return {"type": "null"}
        if data in _ANY:
            return {}
        if data in _ARRAYS or data in ("tuple", "Tuple"):
            return {"type": "array", "items": {}}
        if data in _SETS:
            return {"type": "array", "items": {}, "uniqueItems": True}
        if data in _DICTS:
            return {"type": "object"}
        self.warn(f"{file}:0: unknown type {name!r}; schema left open")
        return {}

    def _subscript(self, file: str, e: dict, env: dict | None, depth: int) -> dict:
        base_e = e.get("sub") or {}
        args = e.get("args") or []
        base_name = base_e.get("n")
        if not base_name:
            return {}
        sym = self.ix.lookup(file, base_name)
        if sym and sym[0] == "class":
            if self.class_kind(sym[1], sym[2]) == "model":
                return self.generic_ref(file, sym[1], sym[2], args, env, depth)
            return self.class_ref(sym[1], sym[2])
        base = last(sym[1]) if sym and sym[0] == "ext" else last(base_name)
        one = (lambda i=0: self.type_schema(file, args[i], env, depth) if len(args) > i else {})
        if base == "Optional":
            return self._union(file, [*args, {"c": None}], env, depth)
        if base == "Union":
            return self._union(file, args, env, depth)
        if base == "Annotated":
            schema = one()
            for meta in args[1:]:
                if meta and last(meta.get("call")) == "Field":
                    schema = apply_constraints(schema, meta.get("kw", {}), self.ix, file)
            return schema
        if base == "Literal":
            return literal_schema(self._literal_values(file, args))
        if base in _WRAPPERS:
            return one()
        if base in _ARRAYS:
            return {"type": "array", "items": one()}
        if base in _SETS:
            return {"type": "array", "items": one(), "uniqueItems": True}
        if base in ("tuple", "Tuple"):
            if len(args) == 2 and args[1] and "ellipsis" in args[1]:
                return {"type": "array", "items": one()}
            items = [self.type_schema(file, a, env, depth) for a in args]
            return {"type": "array", "prefixItems": items, "minItems": len(items), "maxItems": len(items)}
        if base in _DICTS:
            return {"type": "object", "additionalProperties": one(1)}
        if base in ("Type", "type"):
            return {}
        return self._named(file, base_name, env, depth)

    def _literal_values(self, file: str, args: list) -> list:
        values = []
        for a in args:
            v = self.ix.eval_const(file, a)
            if v is MISSING and a and "n" in a:
                v = self.ix.eval_const(file, {"n": a["n"]})
            if v is not MISSING:
                values.append(v)
        return values

    def _union(self, file: str, members: list, env: dict | None, depth: int) -> dict:
        schemas, has_null = [], False
        for m in members:
            s = self.type_schema(file, m, env, depth)
            if s == {"type": "null"}:
                has_null = True
            elif s not in schemas:
                schemas.append(s)
        if has_null:
            schemas.append({"type": "null"})
        if len(schemas) == 1:
            return schemas[0]
        return {"anyOf": schemas} if schemas else {}

    def _con_call(self, file: str, e: dict, env: dict | None, depth: int) -> dict:
        name = last(e.get("call"))
        base = {"conint": {"type": "integer"}, "confloat": {"type": "number"},
                "condecimal": {"type": "number"}, "constr": {"type": "string"},
                "conbytes": {"type": "string", "format": "binary"}}.get(name)
        if base is not None:
            return apply_constraints(dict(base), e.get("kw", {}), self.ix, file)
        if name in ("conlist", "conset") and e.get("args"):
            schema = {"type": "array", "items": self.type_schema(file, e["args"][0], env, depth)}
            if name == "conset":
                schema["uniqueItems"] = True
            return apply_constraints(schema, e.get("kw", {}), self.ix, file)
        self.warn(f"{file}:0: unsupported type expression {e.get('call')}(...)")
        return {}

    # -- components --------------------------------------------------------------------

    def class_ref(self, file: str, name: str) -> dict:
        kind = self.class_kind(file, name)
        if kind == "class":
            self.warn(f"{file}:{self._line(file, name)}: class {name!r} is not a Pydantic model or Enum; schema left open")
            return {}
        key = f"{file}::{name}"
        if key not in self.components:
            self.components[key] = {}
            self.display[key] = (file, name)
            build = self._enum_schema if kind == "enum" else self._model_schema
            self.components[key] = build(file, name, None)
        return {"$ref": _PLACEHOLDER + key}

    def generic_ref(self, file: str, cls_file: str, name: str, args: list, env: dict | None, depth: int) -> dict:
        params = self._type_params(cls_file, name)
        arg_schemas = [self.type_schema(file, a, env, depth) for a in args]
        arg_names = [_type_display(a) for a in args]
        display = f"{name}_{'_'.join(arg_names)}_"
        key = f"{cls_file}::{name}[{','.join(arg_names)}]"
        self.warn(f"{cls_file}:{self._line(cls_file, name)}: generic model {name}[{', '.join(arg_names)}] resolved best effort")
        if key not in self.components:
            self.components[key] = {}
            self.display[key] = (cls_file, display)
            self.components[key] = self._model_schema(cls_file, name, dict(zip(params, arg_schemas)), title=display)
        return {"$ref": _PLACEHOLDER + key}

    def _type_params(self, file: str, name: str) -> list[str]:
        cls = self.ix.file_facts(file).get("classes", {}).get(name, {})
        params = list(cls.get("type_params", []))
        for base in cls.get("bases", []):
            sub = base.get("sub") if base else None
            if sub and last(sub.get("n")) in ("Generic", "BaseModel"):
                params += [a["n"] for a in base.get("args", []) if a and "n" in a]
        return params

    def _line(self, file: str, name: str) -> int:
        return self.ix.file_facts(file).get("classes", {}).get(name, {}).get("line", 0)

    def _enum_schema(self, file: str, name: str, env: dict | None) -> dict:
        cls = self.ix.file_facts(file)["classes"][name]
        values = []
        for attr, value in cls.get("attrs", {}).items():
            if attr.startswith("_"):
                continue
            v = self.ix.eval_const(file, value)
            if v is MISSING:
                v = attr.lower() if value and last(value.get("call")) == "auto" else MISSING
            if v is not MISSING:
                values.append(v)
        schema = literal_schema(values)
        schema["title"] = name
        if cls.get("doc"):
            schema["description"] = cls["doc"]
        return schema

    def model_fields(self, file: str, name: str, env: dict | None, seen: frozenset = frozenset()) -> list[tuple[str, dict]]:
        """[(file, field)] including inherited fields (base first)."""
        key = (file, name)
        if key in seen or len(seen) > MAX_TYPE_DEPTH:
            return []
        cls = self.ix.file_facts(file).get("classes", {}).get(name, {})
        merged: dict[str, tuple[str, dict]] = {}
        for base in cls.get("bases", []):
            base_name = (base or {}).get("n") or ((base or {}).get("sub") or {}).get("n")
            sym = self.ix.lookup(file, base_name) if base_name else None
            if sym and sym[0] == "class":
                for f2, fld in self.model_fields(sym[1], sym[2], env, seen | {key}):
                    merged[fld["name"]] = (f2, fld)
        for fld in cls.get("fields", []):
            merged[fld["name"]] = (file, fld)
        return list(merged.values())

    def _model_schema(self, file: str, name: str, env: dict | None, title: str | None = None) -> dict:
        cls = self.ix.file_facts(file)["classes"][name]
        props, required = {}, []
        for f2, fld in self.model_fields(file, name, env):
            if fld["name"].startswith("_") or fld["name"] == "model_config":
                continue
            ann = fld.get("annotation") or {}
            if last((ann.get("sub") or {}).get("n")) == "ClassVar" or last(ann.get("n")) == "ClassVar":
                continue
            prop_name, schema, is_required = self.field_schema(f2, fld, env)
            props[prop_name] = schema
            if is_required:
                required.append(prop_name)
        schema = {"type": "object", "properties": props, "title": title or name}
        if required:
            schema["required"] = required
        if cls.get("doc"):
            schema["description"] = cls["doc"]
        return schema

    def field_schema(self, file: str, fld: dict, env: dict | None) -> tuple[str, dict, bool]:
        schema = self.type_schema(file, fld.get("annotation"), env)
        default = fld.get("default")
        field_kw: dict = {}
        has_default = default is not None
        if default and last(default.get("call")) == "Field":
            field_kw = default.get("kw", {})
            args = default.get("args", [])
            default = args[0] if args else field_kw.get("default")
            has_default = (default is not None and "ellipsis" not in default) or "default_factory" in field_kw
        ann = fld.get("annotation") or {}
        if last((ann.get("sub") or {}).get("n")) == "Annotated":
            for meta in ann.get("args", [])[1:]:
                if meta and last(meta.get("call")) == "Field":
                    meta_kw = meta.get("kw", {})
                    if "default" in meta_kw or "default_factory" in meta_kw:
                        has_default = True
                        default = meta_kw.get("default", default)
        if default is not None and "ellipsis" in default:
            has_default = False
        schema = apply_constraints(schema, field_kw, self.ix, file)
        if has_default and default is not None:
            value = self.ix.eval_const(file, default)
            if value is not MISSING:
                schema["default"] = value
        alias = self.ix.eval_str(file, field_kw.get("alias"))
        return alias or fld["name"], schema, not has_default

    # -- finalize ------------------------------------------------------------------------

    def finalize(self, *trees) -> dict:
        """Assign public component names and rewrite placeholders in-place."""
        by_name: dict[str, list[str]] = {}
        for key, (_, display) in self.display.items():
            by_name.setdefault(display, []).append(key)
        names: dict[str, str] = {}
        for display, keys in by_name.items():
            if len(keys) == 1:
                names[keys[0]] = display
                continue
            mods = [f"{self.ix.module_name(self.display[k][0])}.{display}" for k in keys]
            self.warn(f"model name {display!r} defined in several modules; namespaced as {', '.join(mods)}")
            names.update(zip(keys, mods))
        out = {names[k]: v for k, v in self.components.items()}
        for tree in (*trees, out):
            _rewrite_refs(tree, names)
        return out


def apply_constraints(schema: dict, kw: dict, ix: Index, file: str) -> dict:
    """Apply Field/Query(...) keyword constraints to a schema (inner branch if nullable)."""
    target = schema
    if "anyOf" in schema:
        non_null = [s for s in schema["anyOf"] if s != {"type": "null"}]
        if len(non_null) == 1:
            target = non_null[0]
    for k, v in kw.items():
        value = ix.eval_const(file, v)
        if value is MISSING:
            continue
        if k in ("min_length", "max_length", "min_items", "max_items"):
            is_array = target.get("type") == "array"
            prefix = "min" if k.startswith("min") else "max"
            target[f"{prefix}{'Items' if is_array or k.endswith('items') else 'Length'}"] = value
        elif k in _CONSTRAINTS:
            json_key = _CONSTRAINTS[k]
            if json_key in ("description", "title", "deprecated"):
                schema[json_key] = value
            elif json_key == "examples":
                target[json_key] = value if isinstance(value, list) else [value]
            else:
                target[json_key] = value
    return schema


def literal_schema(values: list) -> dict:
    schema: dict = {"enum": values}
    types = {type(v) for v in values}
    if types == {str}:
        schema["type"] = "string"
    elif types == {int}:
        schema["type"] = "integer"
    elif types == {bool}:
        schema["type"] = "boolean"
    elif types <= {int, float}:
        schema["type"] = "number"
    return schema


def _flatten_or(e: dict) -> list:
    if e and e.get("op") == "BitOr":
        return [*_flatten_or(e["l"]), *_flatten_or(e["r"])]
    return [e]


def _parse_forward(text: str) -> dict | None:
    try:
        return encode_expr(ast.parse(text.strip(), mode="eval").body)
    except (SyntaxError, ValueError, RecursionError):
        return {"unk": text[:200]}


def _type_display(e: dict | None) -> str:
    if not e:
        return "Any"
    if "n" in e:
        return last(e["n"])
    if "sub" in e:
        return f"{_type_display(e['sub'])}_{'_'.join(_type_display(a) for a in e['args'])}_"
    if "c" in e:
        return str(e["c"])
    return "Any"


def _rewrite_refs(node, names: dict[str, str]) -> None:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith(_PLACEHOLDER):
            node["$ref"] = REF_PREFIX + names.get(ref[len(_PLACEHOLDER):], "Unknown")
        for v in node.values():
            _rewrite_refs(v, names)
    elif isinstance(node, list):
        for v in node:
            _rewrite_refs(v, names)
