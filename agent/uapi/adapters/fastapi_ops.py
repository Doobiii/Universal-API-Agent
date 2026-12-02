"""FastAPI adapter: one route function (+ its dependencies) -> endpoint fields.

Parameter classification follows FastAPI's own rules (fastapi/dependencies/utils.py):
path name -> path; explicit Query/Header/Cookie/Path/Body/Form/File markers
(as default or inside Annotated); UploadFile -> file; scalar -> query;
anything else (models, lists, dicts) -> JSON body.
"""

from __future__ import annotations

import http
import re
from dataclasses import dataclass, field

from .fastapi_index import MISSING, Index
from .fastapi_schema import SchemaBuilder, apply_constraints, last

MAX_DEP_DEPTH = 6

MARKERS = {"Query": "query", "Path": "path", "Header": "header", "Cookie": "cookie",
           "Body": "body", "Form": "form", "File": "file",
           "Depends": "depends", "Security": "security"}
SKIP_TYPES = {"Request", "Response", "WebSocket", "BackgroundTasks", "HTTPConnection", "SecurityScopes"}
SECURITY_CLASSES = {
    "OAuth2PasswordBearer": "oauth2", "OAuth2AuthorizationCodeBearer": "oauth2", "OAuth2": "oauth2",
    "HTTPBearer": "bearer", "HTTPBasic": "basic", "HTTPDigest": "digest",
    "APIKeyHeader": "apiKey", "APIKeyQuery": "apiKey", "APIKeyCookie": "apiKey",
    "OpenIdConnect": "openIdConnect",
}
AUTH_NAME_RE = re.compile(r"auth|user|token|current|verify|jwt|api_key|login|admin", re.I)
RESPONSE_CLASS_TYPES = {
    "HTMLResponse": "text/html", "PlainTextResponse": "text/plain",
    "JSONResponse": "application/json", "ORJSONResponse": "application/json",
    "UJSONResponse": "application/json", "FileResponse": "application/octet-stream",
    "StreamingResponse": "application/octet-stream",
}

VALIDATION_COMPONENTS = {
    "HTTPValidationError": {
        "properties": {"detail": {"items": {"$ref": "#/components/schemas/ValidationError"},
                                  "type": "array", "title": "Detail"}},
        "type": "object", "title": "HTTPValidationError",
    },
    "ValidationError": {
        "properties": {
            "loc": {"items": {"anyOf": [{"type": "string"}, {"type": "integer"}]}, "type": "array", "title": "Location"},
            "msg": {"type": "string", "title": "Message"},
            "type": {"type": "string", "title": "Error Type"},
            "input": {"title": "Input"},
            "ctx": {"type": "object", "title": "Context"},
        },
        "type": "object", "required": ["loc", "msg", "type"], "title": "ValidationError",
    },
}
_VALIDATION_RESPONSE = {
    "description": "Validation Error", "contentType": "application/json",
    "schema": {"$ref": "#/components/schemas/HTTPValidationError"}, "provenance": "declared",
}


@dataclass
class Acc:
    """Everything one operation collects from its function and dependencies."""
    params: dict = field(default_factory=dict)          # (in, name) -> param
    body: list = field(default_factory=list)            # body field dicts
    schemes: list = field(default_factory=list)         # [(component key, short name, required)]
    inferred_auth: bool = False


class OpBuilder:
    def __init__(self, index: Index, schemas: SchemaBuilder):
        self.ix = index
        self.sb = schemas
        self.security_schemes: dict[str, dict] = {}

    # -- parameters ------------------------------------------------------------------

    def analyze_function(self, file: str, func: dict, path_names: set[str], acc: Acc,
                         depth: int = 0, seen: frozenset = frozenset()) -> None:
        for p in func.get("params", []):
            self.analyze_param(file, p, path_names, acc, depth, seen)

    def analyze_param(self, file: str, p: dict, path_names: set[str], acc: Acc, depth: int, seen: frozenset) -> None:
        ann, default = p.get("annotation"), p.get("default")
        type_e, marker, in_annotated = ann, None, False
        if ann and last((ann.get("sub") or {}).get("n")) == "Annotated" and ann.get("args"):
            type_e = ann["args"][0]
            for meta in ann["args"][1:]:
                if meta and last(meta.get("call")) in MARKERS:
                    marker, in_annotated = meta, True
        if marker is None and default and last(default.get("call")) in MARKERS:
            marker = default
        kind = MARKERS[last(marker["call"])] if marker else None
        if kind in ("depends", "security"):
            target = (marker.get("args") or [None])[0] or marker.get("kw", {}).get("dependency") or type_e
            self.analyze_dependency(file, target, path_names, acc, depth + 1, seen)
            return
        if type_e and last(type_e.get("n")) in SKIP_TYPES:
            return
        mkw = marker.get("kw", {}) if marker else {}
        if marker and not in_annotated:
            default = (marker.get("args") or [None])[0] or mkw.get("default")
        required = (default is None or "ellipsis" in default) and "default_factory" not in mkw
        loc = self._location(file, p["name"], kind, type_e, path_names)
        schema = apply_constraints(self.sb.type_schema(file, type_e), mkw, self.ix, file)
        if not required and default is not None:
            value = self.ix.eval_const(file, default)
            if value is not MISSING:
                schema["default"] = value
        alias = self.ix.eval_str(file, mkw.get("alias"))
        name = alias or p["name"]
        if loc == "file":
            schema = _octet_stream(schema)
        if loc in ("body", "form", "file"):
            embed = self.ix.eval_const(file, mkw.get("embed")) is True
            acc.body.append({"name": name, "schema": schema, "required": required, "kind": loc, "embed": embed})
            return
        if loc == "header" and not alias and self.ix.eval_const(file, mkw.get("convert_underscores")) is not False:
            name = name.replace("_", "-")
        param = {"name": name, "in": loc, "required": required or loc == "path", "schema": schema,
                 "provenance": "declared"}
        if "description" in schema:
            param["description"] = schema.pop("description")
        acc.params.setdefault((loc, name), param)

    def _location(self, file: str, name: str, kind: str | None, type_e: dict | None, path_names: set[str]) -> str:
        if kind == "path" or (kind is None and name in path_names):
            return "path"
        if kind:
            return kind
        if self.sb.is_upload(file, type_e):
            return "file"
        return "query" if self.sb.is_scalar(file, type_e) else "body"

    # -- dependencies / auth -------------------------------------------------------------

    def analyze_dependency(self, file: str, target: dict | None, path_names: set[str], acc: Acc,
                           depth: int, seen: frozenset) -> None:
        if not target or depth > MAX_DEP_DEPTH:
            return
        name = target.get("n") or target.get("call") or ""
        sym = self.ix.lookup(file, name)
        sym = self.ix.deref(sym)
        key = repr(sym) if sym else f"{file}:{name}"
        if key in seen:
            return
        seen = seen | {key}
        before = len(acc.schemes)
        if "call" in target and sym and sym[0] == "class":
            # Depends(JWTBearer()) - an inline instance of a security class
            self._security_instance(sym[1], target, sym[2], acc)
        elif sym and sym[0] == "var":
            f2, value = self.ix.var_value(sym)
            cls = self.ix.call_class_name(f2, value)
            if cls:
                self._security_instance(f2, value, cls, acc)
        elif sym and sym[0] == "func":
            func = self.ix.file_facts(sym[1])["functions"][sym[2]]
            self.analyze_function(sym[1], func, path_names, acc, depth, seen)
        elif sym and sym[0] == "class" and self.sb.class_kind(sym[1], sym[2]) == "model":
            for f2, fld in self.sb.model_fields(sym[1], sym[2], None):
                param = {"name": fld["name"], "annotation": fld.get("annotation"), "default": fld.get("default")}
                self.analyze_param(f2, param, path_names, acc, depth, seen)
        if len(acc.schemes) == before and AUTH_NAME_RE.search(last(name)):
            acc.inferred_auth = True

    def _security_instance(self, file: str, call: dict, cls_name: str, acc: Acc) -> None:
        base = self._security_base(file, cls_name)
        if base is None:
            return
        kw = call.get("kw", {})
        key = self.ix.eval_str(file, kw.get("scheme_name")) or cls_name
        self.security_schemes.setdefault(key, self._scheme_object(file, call, base))
        required = self.ix.eval_const(file, kw.get("auto_error")) is not False
        acc.schemes.append((key, SECURITY_CLASSES[base], required))

    def _security_base(self, file: str, cls_name: str, depth: int = 0) -> str | None:
        if cls_name in SECURITY_CLASSES:
            return cls_name
        cls = self.ix.file_facts(file).get("classes", {}).get(cls_name)
        if not cls or depth > 8:
            return None
        for b in cls.get("bases", []):
            sym = self.ix.lookup(file, (b or {}).get("n"))
            if sym and sym[0] == "class":
                found = self._security_base(sym[1], sym[2], depth + 1)
            else:
                found = last(sym[1] if sym else (b or {}).get("n"))
                found = found if found in SECURITY_CLASSES else None
            if found:
                return found
        return None

    def _scheme_object(self, file: str, call: dict, base: str) -> dict:
        kw, args = call.get("kw", {}), call.get("args", [])

        def arg(name: str, pos: int):
            e = kw.get(name) or (args[pos] if len(args) > pos else None)
            v = self.ix.eval_const(file, e)
            return None if v is MISSING else v

        scopes = arg("scopes", 99) or {}
        if base == "OAuth2PasswordBearer":
            obj = {"type": "oauth2", "flows": {"password": {"scopes": scopes, "tokenUrl": arg("tokenUrl", 0) or ""}}}
        elif base == "OAuth2AuthorizationCodeBearer":
            flow = {"authorizationUrl": arg("authorizationUrl", 0) or "", "tokenUrl": arg("tokenUrl", 1) or "",
                    "scopes": scopes}
            if arg("refreshUrl", 2):
                flow["refreshUrl"] = arg("refreshUrl", 2)
            obj = {"type": "oauth2", "flows": {"authorizationCode": flow}}
        elif base == "OAuth2":
            obj = {"type": "oauth2", "flows": {}}
        elif base in ("HTTPBearer", "HTTPBasic", "HTTPDigest"):
            obj = {"type": "http", "scheme": {"HTTPBearer": "bearer", "HTTPBasic": "basic", "HTTPDigest": "digest"}[base]}
            if base == "HTTPBearer" and arg("bearerFormat", 99):
                obj["bearerFormat"] = arg("bearerFormat", 99)
        elif base.startswith("APIKey"):
            obj = {"type": "apiKey", "in": base[len("APIKey"):].lower(), "name": arg("name", 0) or ""}
        else:
            obj = {"type": "openIdConnect", "openIdConnectUrl": arg("openIdConnectUrl", 0) or ""}
        if arg("description", 99):
            obj["description"] = arg("description", 99)
        return obj

    def analyze_dependency_list(self, file: str, deps: dict | None, path_names: set[str], acc: Acc) -> None:
        """`dependencies=[Depends(a), Security(b)]` on a route, router, include or app."""
        for item in (deps or {}).get("list", []):
            if item and last(item.get("call")) in ("Depends", "Security"):
                target = (item.get("args") or [None])[0] or item.get("kw", {}).get("dependency")
                self.analyze_dependency(file, target, path_names, acc, 1, frozenset())

    @staticmethod
    def auth_of(acc: Acc) -> dict | None:
        if acc.schemes:
            shorts = list(dict.fromkeys(s[1] for s in acc.schemes))
            return {"required": any(s[2] for s in acc.schemes), "schemes": shorts, "provenance": "declared"}
        if acc.inferred_auth:
            return {"required": True, "schemes": ["bearer"], "provenance": "inferred"}
        return None

    # -- request body --------------------------------------------------------------------

    @staticmethod
    def request_body(acc: Acc) -> dict | None:
        fields = acc.body
        if not fields:
            return None
        kinds = {f["kind"] for f in fields}
        if "file" in kinds:
            content_type = "multipart/form-data"
        elif "form" in kinds:
            content_type = "application/x-www-form-urlencoded"
        else:
            content_type = "application/json"
        required = any(f["required"] for f in fields)
        if content_type == "application/json" and len(fields) == 1 and not fields[0]["embed"]:
            schema = fields[0]["schema"]
        else:
            schema = {"type": "object", "properties": {f["name"]: f["schema"] for f in fields}}
            req = [f["name"] for f in fields if f["required"]]
            if req:
                schema["required"] = req
        return {"contentType": content_type, "required": required, "schema": schema, "provenance": "declared"}

    # -- responses -----------------------------------------------------------------------

    def responses(self, file: str, func: dict | None, kw: dict, extra: list[tuple[str, dict]],
                  has_inputs: bool) -> dict:
        status = self.ix.eval_const(file, kw.get("status_code")) if "status_code" in kw else 200
        if not isinstance(status, int):
            status = 200
        out = {str(status): self._main_response(file, func, kw, status)}
        for f2, responses in [*extra, (file, kw.get("responses"))]:
            for k, v in (responses or {}).get("dict", []):
                self._extra_response(f2, k, v, out)
        if has_inputs and "422" not in out:
            out["422"] = dict(_VALIDATION_RESPONSE)
        return out

    def _main_response(self, file: str, func: dict | None, kw: dict, status: int) -> dict:
        resp = {"description": "Successful Response", "provenance": "declared"}
        if status < 200 or status in (204, 205, 304):
            return resp
        rc = last((kw.get("response_class") or {}).get("n"))
        resp["contentType"] = RESPONSE_CLASS_TYPES.get(rc, "application/json")
        if "response_model" in kw:
            model = kw["response_model"]
            resp["schema"] = {} if model == {"c": None} else self.sb.type_schema(file, model)
        else:
            returns = (func or {}).get("returns")
            if not returns or returns == {"c": None} or last(returns.get("n")).endswith("Response"):
                resp["schema"] = {}
            else:
                resp["schema"] = self.sb.type_schema(file, returns)
        return resp

    def _extra_response(self, file: str, k: dict, v: dict, out: dict) -> None:
        code = self.ix.eval_const(file, k)
        if code is MISSING:
            return
        code = str(code)
        entry = dict(out.get(code) or {"provenance": "declared"})
        items = {self.ix.eval_const(file, ik): iv for ik, iv in (v or {}).get("dict", [])}
        desc = self.ix.eval_str(file, items.get("description"))
        if desc:
            entry["description"] = desc
        elif "description" not in entry:
            entry["description"] = _status_phrase(code)
        if "model" in items:
            entry["contentType"] = entry.get("contentType", "application/json")
            entry["schema"] = self.sb.type_schema(file, items["model"])
        out[code] = entry


def _octet_stream(schema):
    """File fields: FastAPI (OpenAPI 3.1) describes binary as contentMediaType."""
    if isinstance(schema, dict):
        if schema.get("format") == "binary":
            schema = {k: v for k, v in schema.items() if k != "format"}
            schema["contentMediaType"] = "application/octet-stream"
        return {k: _octet_stream(v) for k, v in schema.items()}
    if isinstance(schema, list):
        return [_octet_stream(v) for v in schema]
    return schema


def _status_phrase(code: str) -> str:
    try:
        return http.HTTPStatus(int(code)).phrase
    except ValueError:
        return "Additional Response"
