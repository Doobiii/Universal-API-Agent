"""Import an existing OpenAPI 3.x / Swagger 2.0 spec (FR-1) or fetch one from a
running backend (FR-2), and turn it into normalized endpoints.

Imported facts are the most trusted source (PLAN.md §7.1): every field gets
provenance "declared" and source adapter "openapi".
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx
import yaml

from .model import METHODS, ensure_path_params, new_endpoint

# Well-known spec locations, most common first (FastAPI, springdoc, Swashbuckle, NestJS, misc).
PROBE_PATHS = (
    "/openapi.json",
    "/v3/api-docs",
    "/swagger/v1/swagger.json",
    "/api-json",
    "/docs-json",
    "/swagger.json",
    "/openapi.yaml",
    "/api/openapi.json",
    "/api-docs",
    "/v2/api-docs",
    "/docs/openapi.json",
    "/api/v1/openapi.json",
    "/__mock/spec",  # uapi's own mock server (mock-server/)
)
MAX_SPEC_BYTES = 20_000_000


class SpecError(ValueError):
    pass


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def parse_spec_text(text: str, where: str) -> dict:
    try:
        data = json.loads(text)
    except ValueError:
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as e:
            raise SpecError(f"{where}: not valid JSON or YAML ({e})") from None
    if not isinstance(data, dict):
        raise SpecError(f"{where}: spec must be an object")
    if not (str(data.get("openapi", "")).startswith("3") or str(data.get("swagger", "")) == "2.0"):
        raise SpecError(f"{where}: not an OpenAPI 3.x or Swagger 2.0 document")
    return data


def is_url(location: str) -> bool:
    return urlsplit(location).scheme in ("http", "https")


def fetch_text(url: str, *, timeout: float = 15.0, verify: bool = True) -> str:
    with httpx.Client(timeout=timeout, follow_redirects=True, verify=verify,
                      headers={"accept": "application/json, application/yaml;q=0.9, */*;q=0.5",
                               "user-agent": "uapi"}) as c:
        with c.stream("GET", url) as r:
            if r.status_code != 200:
                raise SpecError(f"{url}: HTTP {r.status_code}")
            chunks, size = [], 0
            for chunk in r.iter_bytes():
                size += len(chunk)
                if size > MAX_SPEC_BYTES:
                    raise SpecError(f"{url}: spec larger than {MAX_SPEC_BYTES // 1_000_000} MB")
                chunks.append(chunk)
            return b"".join(chunks).decode(r.encoding or "utf-8", errors="replace")


def load_spec(location: str, root: Path) -> dict:
    if is_url(location):
        try:
            text = fetch_text(location)
        except httpx.HTTPError as e:
            raise SpecError(f"{location}: {_describe_http_error(e)}") from None
        return parse_spec_text(text, location)
    path = (root / location).resolve() if not Path(location).is_absolute() else Path(location)
    if not path.is_file():
        raise SpecError(f"{location}: file not found")
    if path.stat().st_size > MAX_SPEC_BYTES:
        raise SpecError(f"{location}: file too large")
    return parse_spec_text(path.read_text(encoding="utf-8", errors="replace"), location)


def probe(base_url: str, *, timeout: float = 4.0) -> tuple[str, dict] | None:
    """Find a live spec on a running backend. Returns (url, spec) or None."""
    base = base_url.rstrip("/") + "/"
    parts = urlsplit(base)
    bases = [base]
    if parts.path not in ("", "/"):
        bases.append(f"{parts.scheme}://{parts.netloc}/")  # spec often lives at the server root
    candidates = list(dict.fromkeys(urljoin(b, p.lstrip("/")) for b in bases for p in PROBE_PATHS))
    with httpx.Client(timeout=timeout, follow_redirects=True, headers={"user-agent": "uapi"}) as c:
        for url in candidates:
            try:
                r = c.get(url)
            except httpx.ConnectError as e:
                raise SpecError(f"{base_url}: {_describe_http_error(e)}") from None
            except httpx.HTTPError:
                continue
            if r.status_code != 200 or len(r.content) > MAX_SPEC_BYTES:
                continue
            try:
                return url, parse_spec_text(r.text, url)
            except SpecError:
                continue
    return None


def _describe_http_error(e: Exception) -> str:
    if isinstance(e, httpx.ConnectError):
        return "could not connect (is the server running?)"
    if isinstance(e, httpx.TimeoutException):
        return "timed out"
    return str(e) or e.__class__.__name__


# ---------------------------------------------------------------------------
# Swagger 2.0 → OpenAPI 3
# ---------------------------------------------------------------------------

def _rewrite_refs(node):
    if isinstance(node, dict):
        out = {}
        for k, v in node.items():
            if k == "$ref" and isinstance(v, str):
                v = (v.replace("#/definitions/", "#/components/schemas/")
                      .replace("#/parameters/", "#/components/parameters/")
                      .replace("#/responses/", "#/components/responses/"))
            out[k] = _rewrite_refs(v)
        return out
    if isinstance(node, list):
        return [_rewrite_refs(v) for v in node]
    return node


def swagger2_to_openapi3(sw: dict) -> dict:
    sw = _rewrite_refs(copy.deepcopy(sw))
    host = sw.get("host")
    base = sw.get("basePath", "") or ""
    schemes = sw.get("schemes") or ["https"]
    servers = [{"url": f"{schemes[0]}://{host}{base}"}] if host else ([{"url": base}] if base else [])
    consumes_global = sw.get("consumes") or ["application/json"]
    produces_global = sw.get("produces") or ["application/json"]

    sec_schemes = {}
    for name, s in (sw.get("securityDefinitions") or {}).items():
        t = s.get("type")
        if t == "basic":
            sec_schemes[name] = {"type": "http", "scheme": "basic"}
        elif t == "apiKey":
            sec_schemes[name] = {"type": "apiKey", "name": s.get("name"), "in": s.get("in")}
        elif t == "oauth2":
            flow = {"implicit": "implicit", "password": "password", "application": "clientCredentials",
                    "accessCode": "authorizationCode"}.get(s.get("flow"), "implicit")
            f = {"scopes": s.get("scopes", {})}
            if s.get("authorizationUrl"):
                f["authorizationUrl"] = s["authorizationUrl"]
            if s.get("tokenUrl"):
                f["tokenUrl"] = s["tokenUrl"]
            sec_schemes[name] = {"type": "oauth2", "flows": {flow: f}}

    def conv_param(p: dict) -> dict:
        p = dict(p)
        schema = {k: p.pop(k) for k in list(p) if k in (
            "type", "format", "items", "enum", "default", "minimum", "maximum", "minLength",
            "maxLength", "pattern", "collectionFormat", "exclusiveMinimum", "exclusiveMaximum",
            "minItems", "maxItems", "uniqueItems", "multipleOf")}
        schema.pop("collectionFormat", None)
        if schema:
            p["schema"] = schema
        return p

    def conv_op(op: dict, path_params: list) -> dict:
        op = dict(op)
        consumes = op.pop("consumes", None) or consumes_global
        produces = op.pop("produces", None) or produces_global
        params, body, form = [], None, []
        for p in [*path_params, *(op.get("parameters") or [])]:
            if "$ref" in p:
                params.append(p)
            elif p.get("in") == "body":
                body = {"required": p.get("required", False),
                        "content": {ct: {"schema": p.get("schema", {})} for ct in consumes}}
                if p.get("description"):
                    body["description"] = p["description"]
            elif p.get("in") == "formData":
                form.append(p)
            else:
                params.append(conv_param(p))
        if form:
            ct = "multipart/form-data" if any(p.get("type") == "file" for p in form) or \
                "multipart/form-data" in consumes else "application/x-www-form-urlencoded"
            props, req = {}, []
            for p in form:
                s = conv_param(p).get("schema", {})
                if s.get("type") == "file":
                    s = {"type": "string", "format": "binary"}
                props[p["name"]] = s
                if p.get("required"):
                    req.append(p["name"])
            schema = {"type": "object", "properties": props}
            if req:
                schema["required"] = req
            body = {"content": {ct: {"schema": schema}}}
        op["parameters"] = params
        if body:
            op["requestBody"] = body
        responses = {}
        for code, r in (op.get("responses") or {}).items():
            r = dict(r)
            if "$ref" not in r and "schema" in r:
                schema = r.pop("schema")
                r["content"] = {ct: {"schema": schema} for ct in produces}
            r.setdefault("description", "")
            responses[str(code)] = r
        op["responses"] = responses
        return op

    paths = {}
    for path, item in (sw.get("paths") or {}).items():
        item = dict(item)
        pp = item.pop("parameters", [])
        new_item = {}
        for k, v in item.items():
            if k.upper() in METHODS and isinstance(v, dict):
                new_item[k] = conv_op(v, pp)
            else:
                new_item[k] = v
        paths[path] = new_item

    comp_params = {k: conv_param(v) for k, v in (sw.get("parameters") or {}).items() if v.get("in") not in ("body", "formData")}
    comp_resp = {}
    for k, r in (sw.get("responses") or {}).items():
        r = dict(r)
        if "schema" in r:
            r["content"] = {ct: {"schema": r.pop("schema")} for ct in produces_global}
        comp_resp[k] = r

    return {
        "openapi": "3.0.3",
        "info": sw.get("info", {"title": "API", "version": "0"}),
        "servers": servers,
        "paths": paths,
        "security": sw.get("security", []),
        "tags": sw.get("tags", []),
        "components": {
            "schemas": sw.get("definitions", {}),
            "parameters": comp_params,
            "responses": comp_resp,
            "securitySchemes": sec_schemes,
        },
    }


# ---------------------------------------------------------------------------
# OpenAPI 3.0 schema → 3.1 (JSON Schema 2020-12)
# ---------------------------------------------------------------------------

_SUBSCHEMA = ("items", "additionalProperties", "not", "contains", "propertyNames",
              "unevaluatedProperties", "unevaluatedItems", "if", "then", "else")
_SUBSCHEMA_LIST = ("allOf", "anyOf", "oneOf", "prefixItems")
_SUBSCHEMA_MAP = ("properties", "patternProperties", "dependentSchemas", "$defs", "definitions")


def schema_30_to_31(node):
    """Convert one schema; recurses only into schema positions, so a property
    literally named "nullable" or "example" is left alone."""
    if not isinstance(node, dict):
        return node
    out = dict(node)
    for k in _SUBSCHEMA:
        if isinstance(out.get(k), dict):
            out[k] = schema_30_to_31(out[k])
    for k in _SUBSCHEMA_LIST:
        if isinstance(out.get(k), list):
            out[k] = [schema_30_to_31(v) for v in out[k]]
    for k in _SUBSCHEMA_MAP:
        if isinstance(out.get(k), dict):
            out[k] = {name: schema_30_to_31(v) for name, v in out[k].items()}
    if out.pop("nullable", False) is True:
        t = out.get("type")
        if isinstance(t, str):
            out["type"] = [t, "null"]
        elif isinstance(t, list) and "null" not in t:
            out["type"] = [*t, "null"]
        elif "$ref" in out or "allOf" in out or "oneOf" in out or "anyOf" in out:
            inner = {k: out.pop(k) for k in ("$ref", "allOf", "oneOf", "anyOf") if k in out}
            out["anyOf"] = [inner, {"type": "null"}]
        if "enum" in out and None not in out["enum"]:
            out["enum"] = [*out["enum"], None]
    for k in ("exclusiveMinimum", "exclusiveMaximum"):
        if out.get(k) is True:
            bound = "minimum" if k == "exclusiveMinimum" else "maximum"
            if bound in out:
                out[k] = out.pop(bound)
            else:
                out.pop(k)
        elif out.get(k) is False:
            out.pop(k)
    if "example" in out and "examples" not in out:
        out["examples"] = [out.pop("example")]
    return out


# ---------------------------------------------------------------------------
# OpenAPI → endpoints
# ---------------------------------------------------------------------------

def _resolve_local(spec: dict, node, depth: int = 0):
    """Inline a non-schema $ref (parameters, requestBodies, responses)."""
    while isinstance(node, dict) and "$ref" in node and depth < 20:
        ref = node["$ref"]
        if not ref.startswith("#/"):
            return {}
        cur = spec
        for part in ref[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            if not isinstance(cur, dict) or part not in cur:
                return {}
            cur = cur[part]
        node = cur
        depth += 1
    return node if isinstance(node, dict) else {}


def _pick_content(content: dict | None) -> tuple[str | None, dict | None]:
    if not content:
        return None, None
    for ct in content:
        if ct.split(";")[0].strip() == "application/json":
            return ct, content[ct].get("schema")
    for ct in content:
        if "json" in ct:
            return ct, content[ct].get("schema")
    ct = next(iter(content))
    return ct, (content[ct] or {}).get("schema")


def _scheme_kind(s: dict) -> str:
    t = s.get("type")
    if t == "http":
        return (s.get("scheme") or "bearer").lower()
    return t or "unknown"


def spec_to_endpoints(spec: dict, source: str) -> tuple[list[dict], dict, list[str]]:
    """Return (endpoints, components, warnings) for an OpenAPI 3.x/Swagger 2 doc."""
    warnings: list[str] = []
    if str(spec.get("swagger", "")) == "2.0":
        spec = swagger2_to_openapi3(spec)
    is30 = str(spec.get("openapi", "")).startswith("3.0")
    conv = schema_30_to_31 if is30 else (lambda s: s)

    comps = spec.get("components") or {}
    components = {
        "schemas": {k: conv(v) for k, v in (comps.get("schemas") or {}).items()},
        "securitySchemes": copy.deepcopy(comps.get("securitySchemes") or {}),
    }
    global_sec = spec.get("security")
    src = {"adapter": "openapi", "file": None, "line": None, "location": source}
    endpoints: list[dict] = []

    for raw_path, item in (spec.get("paths") or {}).items():
        item = _resolve_local(spec, item)
        if not isinstance(item, dict):
            continue
        shared_params = item.get("parameters") or []
        for method, op in item.items():
            if method.upper() not in METHODS or not isinstance(op, dict):
                continue
            ep = new_endpoint(method, raw_path, source=dict(src))
            ep["summary"] = op.get("summary") or item.get("summary")
            ep["description"] = op.get("description") or item.get("description")
            ep["tags"] = list(op.get("tags") or [])
            ep["operationId"] = op.get("operationId")
            ep["deprecated"] = bool(op.get("deprecated"))

            params = {}
            for p in [*shared_params, *(op.get("parameters") or [])]:
                p = _resolve_local(spec, p)
                if not p.get("name") or not p.get("in"):
                    continue
                schema = p.get("schema")
                if schema is None and p.get("content"):
                    _, schema = _pick_content(p["content"])
                entry = {"name": p["name"], "in": p["in"],
                         "required": bool(p.get("required") or p["in"] == "path"),
                         "schema": conv(schema or {}), "provenance": "declared"}
                if p.get("description"):
                    entry["description"] = p["description"]
                if p.get("style"):
                    entry["style"] = p["style"]
                if "explode" in p:
                    entry["explode"] = p["explode"]
                params[(p["in"], p["name"])] = entry
            ep["parameters"] = list(params.values())
            ensure_path_params(ep)

            rb = _resolve_local(spec, op.get("requestBody")) if op.get("requestBody") else None
            if rb:
                ct, schema = _pick_content(rb.get("content"))
                ep["requestBody"] = {"contentType": ct or "application/json",
                                     "required": bool(rb.get("required")),
                                     "schema": conv(schema or {}), "provenance": "declared"}
                if rb.get("description"):
                    ep["requestBody"]["description"] = rb["description"]

            for code, r in (op.get("responses") or {}).items():
                r = _resolve_local(spec, r)
                ct, schema = _pick_content(r.get("content"))
                entry = {"description": r.get("description", ""), "provenance": "declared"}
                if ct:
                    entry["contentType"] = ct
                if schema is not None:
                    entry["schema"] = conv(schema)
                if r.get("headers"):
                    entry["headers"] = {k: _resolve_local(spec, v) for k, v in r["headers"].items()}
                ep["responses"][str(code)] = entry

            sec = op.get("security", global_sec)
            if sec is not None:
                names = [n for req in sec for n in req]
                optional = any(not req for req in sec)
                if names:
                    ep["auth"] = {"required": not optional,
                                  "schemes": list(dict.fromkeys(names)),
                                  "provenance": "declared"}
                else:
                    ep["auth"] = {"required": False, "schemes": [], "provenance": "declared"}
            endpoints.append(ep)

    for name, s in components["securitySchemes"].items():
        if not isinstance(s, dict) or "type" not in s:
            warnings.append(f"{source}: security scheme {name!r} has no type")
    return endpoints, components, warnings


def spec_server_url(spec: dict) -> str | None:
    if str(spec.get("swagger", "")) == "2.0":
        host = spec.get("host")
        if host:
            scheme = (spec.get("schemes") or ["http"])[0]
            return f"{scheme}://{host}{spec.get('basePath', '')}"
        return None
    servers = spec.get("servers") or []
    if servers and isinstance(servers[0], dict):
        url = servers[0].get("url", "")
        if is_url(url):
            return url
    return None


__all__ = ["SpecError", "load_spec", "probe", "parse_spec_text", "spec_to_endpoints",
           "swagger2_to_openapi3", "schema_30_to_31", "spec_server_url", "PROBE_PATHS", "is_url"]
