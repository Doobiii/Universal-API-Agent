"""Framework-independent request handling. The FastAPI app is a thin adapter around
MockEngine.handle(); node/src/engine.js is the mirror of this file."""

import json
import re
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, unquote

from .generate import OMIT, Context, generate
from .prng import Rng, fnv1a, random_seed
from .schema import clone, deref, is_json_media_type, schema_type
from .spec import CompiledSpec
from .validate import coerce, validate_value

DEFAULT_OPTIONS = {
    "seed": "mock",
    "dynamic": False,
    "validate": True,
    "auth": True,
    "cors_origin": "*",
}

SKIPPED_HEADER_PARAMS = {"accept", "content-type", "authorization"}
ECHO_METHODS = {"POST", "PUT", "PATCH"}
PARAM_ID = re.compile(r"(Id|_id)$")
_MISSING = object()


@dataclass
class MockRequest:
    method: str
    path: str
    query: list = field(default_factory=list)  # [(key, value), ...] in order
    headers: dict = field(default_factory=dict)  # lower-case names
    body: bytes | None = None


@dataclass
class MockResponse:
    status: int
    headers: dict
    body: str | None


def to_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def mock_error(status, message, details=None, **extra) -> MockResponse:
    payload = {"error": message, "details": details or [], **extra}
    return MockResponse(
        status=status,
        headers={"content-type": "application/json", "x-mock-error": "true", "x-mock-response": "mock-error"},
        body=to_json(payload),
    )


def _json_response(status, value, source) -> MockResponse:
    return MockResponse(status=status, headers={"content-type": "application/json", "x-mock-response": source}, body=to_json(value))


class MockEngine:
    def __init__(self, compiled: CompiledSpec, **options):
        unknown = set(options) - set(DEFAULT_OPTIONS)
        if unknown:
            raise TypeError(f"Unknown options: {', '.join(sorted(unknown))}")
        self.compiled = compiled
        self.root = compiled.document
        self.routes = compiled.routes
        self.base_path = compiled.base_path
        self.options = {**DEFAULT_OPTIONS, **options}

    def handle(self, req: MockRequest) -> MockResponse:
        method = req.method.upper()
        cors = self._cors_headers()
        if method == "OPTIONS" and req.headers.get("access-control-request-method"):
            return MockResponse(
                status=204,
                headers={
                    **cors,
                    "access-control-allow-methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS, HEAD",
                    "access-control-allow-headers": req.headers.get("access-control-request-headers") or "*",
                    "access-control-max-age": "600",
                    "x-mock-response": "preflight",
                },
                body=None,
            )
        result = self._dispatch(method, req)
        result.headers = {**cors, **result.headers}
        return result

    def _cors_headers(self):
        origin = self.options["cors_origin"]
        if not origin:
            return {}
        return {"access-control-allow-origin": origin, "access-control-expose-headers": "*"}

    def _dispatch(self, method, req):
        if req.path == "/__mock" or req.path.startswith("/__mock/"):
            return self._admin(req.path)

        found = self.match(method, req.path)
        if found["status"] == 404:
            return mock_error(404, f"No route matches {method} {req.path}", hint="GET /__mock/routes lists every mocked route")
        if found["status"] == 405:
            response = mock_error(405, f"{method} is not allowed on {found['template']}", allowed=found["allow"])
            response.headers["allow"] = ", ".join(found["allow"])
            return response

        route, raw_params = found["route"], found["raw_params"]
        prefs = parse_prefer(req.headers.get("prefer"), req.query)
        query = [(k, v) for k, v in req.query if not k.startswith("__")]

        if self.options["auth"]:
            denied = self._check_auth(route, req.headers, query)
            if denied:
                return denied

        data = self._read_request(route, raw_params, query, req)
        if self.options["validate"]:
            if data["fatal"]:
                return mock_error(data["fatal"]["status"], data["fatal"]["message"])
            if data["errors"]:
                status = 422 if (route.operation.get("responses") or {}).get("422") else 400
                return mock_error(status, "Request validation failed", data["errors"])
        return self._respond(method, route, req, prefs, data)

    # -------------------------------------------------------------- routing

    def match(self, method, raw_path):
        candidates = [raw_path]
        if self.base_path and (raw_path == self.base_path or raw_path.startswith(self.base_path + "/")):
            candidates.append(raw_path[len(self.base_path):] or "/")
        for candidate in candidates:
            hits = [r for r in self.routes if r.regex.fullmatch(candidate)]
            if not hits:
                continue
            route = next((r for r in hits if r.method == method), None)
            if route is None and method == "HEAD":
                route = next((r for r in hits if r.method == "GET"), None)
            if route is not None:
                groups = route.regex.fullmatch(candidate).groups()
                raw_params = {name: _safe_decode(groups[i]) for i, name in enumerate(route.names)}
                return {"status": 200, "route": route, "raw_params": raw_params}
            template = hits[0].template
            return {"status": 405, "template": template, "allow": [r.method for r in hits if r.template == template]}
        return {"status": 404}

    # -------------------------------------------------------------- auth

    def _check_auth(self, route, headers, query):
        if not route.security:
            return None
        schemes = (self.root.get("components") or {}).get("securitySchemes") or {}
        satisfied = any(
            all(_has_credential(deref(self.root, schemes.get(name)), headers, query) for name in (requirement or {}))
            for requirement in route.security
        )
        if satisfied:
            return None
        details = [
            _describe_scheme(name, deref(self.root, schemes.get(name)))
            for requirement in route.security
            for name in (requirement or {})
        ]
        return mock_error(401, "Missing or malformed credentials", details)

    # -------------------------------------------------------------- request parsing + validation

    def _read_request(self, route, raw_params, query, req):
        errors = []
        path_values = {}

        def add(location, found):
            for error in found:
                errors.append({"location": location, "path": error["path"], "message": error["message"]})

        for param in route.params:
            schema = param.get("schema") or {}
            where = param.get("in")
            name = param["name"]
            if where == "path":
                if name not in raw_params:
                    continue
                value = coerce(raw_params[name], schema, self.root)
                path_values[name] = value
                add("path", validate_value(value, schema, self.root, name, [], "request"))
            elif where == "query":
                values = [v for k, v in query if k == name]
                if not values:
                    if param.get("required"):
                        errors.append({"location": "query", "path": name, "message": "is required"})
                    continue
                value = coerce(values, schema, self.root, param.get("explode") is not False)
                add("query", validate_value(value, schema, self.root, name, [], "request"))
            elif where == "header":
                key = name.lower()
                if key in SKIPPED_HEADER_PARAMS:
                    continue
                if key not in req.headers:
                    if param.get("required"):
                        errors.append({"location": "header", "path": name, "message": "is required"})
                    continue
                value = coerce(req.headers[key], schema, self.root)
                add("header", validate_value(value, schema, self.root, name, [], "request"))
            elif where == "cookie":
                cookies = _parse_cookies(req.headers.get("cookie"))
                if name not in cookies:
                    if param.get("required"):
                        errors.append({"location": "cookie", "path": name, "message": "is required"})
                    continue
                value = coerce(cookies[name], schema, self.root)
                add("cookie", validate_value(value, schema, self.root, name, [], "request"))

        body = _MISSING
        fatal = None
        spec = route.request_body
        raw = req.body if req.body else None
        if spec:
            content = spec.get("content") or {}
            types = list(content.keys())
            if raw is None:
                if spec.get("required"):
                    errors.append({"location": "body", "path": "$", "message": "request body is required"})
            elif types:
                content_type = (req.headers.get("content-type") or "").split(";")[0].strip().lower()
                media_type = _match_content_type(content_type, types) if content_type else types[0]
                if media_type is None:
                    fatal = {"status": 415, "message": f'Unsupported Content-Type "{content_type}". Expected one of: {", ".join(types)}'}
                else:
                    schema = (content.get(media_type) or {}).get("schema")
                    text = raw.decode("utf-8", errors="replace")
                    if is_json_media_type(media_type):
                        try:
                            body = json.loads(text)
                        except ValueError:
                            fatal = {"status": 400, "message": "Request body is not valid JSON"}
                    elif media_type == "application/x-www-form-urlencoded":
                        body = _parse_form(text, schema, self.root)
                    if body is not _MISSING and schema and not fatal:
                        add("body", validate_value(body, schema, self.root, "$", [], "request"))
        return {"errors": errors[:20], "path_values": path_values, "body": body, "fatal": fatal}

    # -------------------------------------------------------------- response

    def _respond(self, method, route, req, prefs, data):
        responses = route.operation.get("responses") or {}
        if prefs["code"]:
            code = prefs["code"]
            response = _first_present(responses, [code, f"{code[0]}XX", f"{code[0]}xx", "default"])
            if response is None:
                return mock_error(
                    500,
                    f"The spec documents no {code} response for {route.method} {route.template}",
                    documented=list(responses.keys()),
                )
            status = int(code)
        else:
            keys = list(responses.keys())
            success = sorted(k for k in keys if re.fullmatch(r"2\d\d", k))
            if success:
                status, response = int(success[0]), responses[success[0]]
            elif responses.get("2XX") or responses.get("2xx"):
                status, response = 200, responses.get("2XX") or responses.get("2xx")
            elif responses.get("default"):
                status, response = 200, responses["default"]
            else:
                numeric = next((k for k in keys if re.fullmatch(r"\d{3}", k)), None)
                status = int(numeric) if numeric else 200
                response = responses[numeric] if numeric else {}
        response = deref(self.root, response) or {}

        dynamic = prefs["dynamic"] or self.options["dynamic"]
        seed_text = f"{self.options['seed']}|{route.method} {req.path}|{status}"
        headers = {}
        body = None
        source = "empty"
        media_type = None

        content = response.get("content") or {}
        types = list(content.keys())
        if types and status not in (204, 304):
            media_type = _pick_media_type(types, req.headers.get("accept"))
            media = content.get(media_type) or {}
            examples = media.get("examples") if isinstance(media.get("examples"), dict) else {}
            example_names = list(examples.keys())
            if prefs["example"]:
                if prefs["example"] not in examples:
                    return mock_error(
                        400,
                        f'Example "{prefs["example"]}" is not defined for {status} {media_type}',
                        available=example_names,
                    )
                body = clone((deref(self.root, examples[prefs["example"]]) or {}).get("value"))
                source = f"example:{prefs['example']}"
            elif not dynamic and "example" in media:
                body = clone(media["example"])
                source = "example"
            elif not dynamic and example_names:
                body = clone((deref(self.root, examples[example_names[0]]) or {}).get("value"))
                source = f"example:{example_names[0]}"
            elif media.get("schema"):
                rng = Rng(random_seed() if dynamic else fnv1a(seed_text))
                body = generate(media["schema"], Context(self.root, rng, "response"))
                if body is OMIT:
                    body = None
                source = "generated"
                self._echo(body, method, data)
            else:
                media_type = None

        for name, raw_header in (response.get("headers") or {}).items():
            if name.lower() == "content-type":
                continue
            header = deref(self.root, raw_header) or {}
            value = header.get("example", _MISSING)
            if value is _MISSING and header.get("schema"):
                rng = Rng(random_seed() if dynamic else fnv1a(f"{seed_text}|header|{name}"))
                value = generate(header["schema"], Context(self.root, rng, "response"), name)
            if value is not _MISSING and value is not None and value is not OMIT:
                headers[name.lower()] = value if isinstance(value, str) else to_json(value)

        text = None
        if media_type:
            headers["content-type"] = media_type
            text = body if isinstance(body, str) and not is_json_media_type(media_type) else to_json(body)
        headers["x-mock-response"] = source
        return MockResponse(status=status, headers=headers, body=text)

    def _echo(self, body, method, data):
        """Make generated bodies consistent with the request: echo path params and sent fields."""
        if not isinstance(body, dict):
            return
        sent = data["body"]
        if method in ECHO_METHODS and isinstance(sent, dict):
            for key, value in sent.items():
                if key in body:
                    body[key] = clone(value)
        names = list(data["path_values"].keys())
        for name in names:
            if name in body:
                body[name] = data["path_values"][name]
            elif len(names) == 1 and PARAM_ID.search(name) and "id" in body:
                body["id"] = data["path_values"][name]

    # -------------------------------------------------------------- admin

    def _admin(self, path):
        if path in ("/__mock/health", "/__mock"):
            return _json_response(
                200,
                {"status": "ok", "title": self.compiled.title, "version": self.compiled.version, "routes": len(self.routes)},
                "admin",
            )
        if path == "/__mock/routes":
            return _json_response(200, [
                {
                    "method": r.method,
                    "path": r.template,
                    "operationId": r.operation.get("operationId"),
                    "summary": r.operation.get("summary"),
                    "responses": list((r.operation.get("responses") or {}).keys()),
                    "secured": any(len(req or {}) > 0 for req in r.security),
                }
                for r in self.routes
            ], "admin")
        if path == "/__mock/spec":
            return _json_response(200, self.root, "admin")
        return mock_error(404, f"Unknown admin endpoint {path}", available=["/__mock/health", "/__mock/routes", "/__mock/spec"])


# ------------------------------------------------------------------ helpers


def _first_present(mapping, keys):
    for key in keys:
        if mapping.get(key) is not None:
            return mapping[key]
    return None


def _safe_decode(value):
    try:
        return unquote(value, errors="strict")
    except UnicodeDecodeError:
        return value


def parse_prefer(header, query):
    values = {}
    for part in str(header or "").split(","):
        key, _, rest = part.strip().partition("=")
        if not key:
            continue
        values[key.strip().lower()] = re.sub(r'^"|"$', "", rest.strip())
    for key, value in query:
        if key in ("__code", "__example", "__dynamic"):
            values[key[2:]] = value
    code = values.get("code") or ""
    return {
        "code": code if re.fullmatch(r"\d{3}", code) else None,
        "example": values.get("example") or None,
        "dynamic": values.get("dynamic") == "true",
    }


def _has_credential(scheme, headers, query):
    if not isinstance(scheme, dict):
        return True
    authorization = headers.get("authorization") or ""
    kind = scheme.get("type")
    if kind == "http":
        http_scheme = str(scheme.get("scheme") or "").lower()
        if http_scheme == "bearer":
            return bool(re.match(r"^bearer\s+\S+", authorization, re.IGNORECASE))
        if http_scheme == "basic":
            return bool(re.match(r"^basic\s+\S+", authorization, re.IGNORECASE))
        return len(authorization.strip()) > 0
    if kind == "apiKey":
        name = str(scheme.get("name") or "")
        where = scheme.get("in")
        if where == "header":
            return bool(headers.get(name.lower()))
        if where == "query":
            return any(k == name and v != "" for k, v in query)
        if where == "cookie":
            return bool(_parse_cookies(headers.get("cookie")).get(name))
        return False
    if kind in ("oauth2", "openIdConnect"):
        return bool(re.match(r"^bearer\s+\S+", authorization, re.IGNORECASE))
    return True


def _describe_scheme(name, scheme):
    if not isinstance(scheme, dict):
        return {"location": "header", "path": "Authorization", "message": f'credentials for scheme "{name}"'}
    if scheme.get("type") == "apiKey":
        return {"location": scheme.get("in"), "path": scheme.get("name"), "message": f'API key required (scheme "{name}")'}
    kind = str(scheme.get("scheme") or "").lower() if scheme.get("type") == "http" else "bearer"
    if kind == "basic":
        expected = "Basic <credentials>"
    elif kind == "bearer":
        expected = "Bearer <token>"
    else:
        expected = f"{kind} <credentials>"
    return {"location": "header", "path": "Authorization", "message": f'expected "{expected}" (scheme "{name}")'}


def _parse_cookies(header):
    out = {}
    for part in str(header or "").split(";"):
        index = part.find("=")
        if index > 0:
            out[part[:index].strip()] = part[index + 1:].strip()
    return out


def _parse_form(text, schema_in, root):
    schema = deref(root, schema_in) or {}
    properties = schema.get("properties") or {}
    grouped = {}
    for key, value in parse_qsl(text, keep_blank_values=True):
        grouped.setdefault(key, []).append(value)
    out = {}
    for key, values in grouped.items():
        prop_schema = properties.get(key) or {}
        is_array = schema_type(deref(root, prop_schema) or {}) == "array"
        out[key] = coerce(values if is_array else values[0], prop_schema, root)
    return out


def _match_content_type(content_type, types):
    if content_type in types:
        return content_type
    wildcard = next((t for t in types if t == "*/*" or (t.endswith("/*") and content_type.startswith(t[:-1]))), None)
    if wildcard:
        return wildcard
    if is_json_media_type(content_type):
        return next((t for t in types if is_json_media_type(t)), None)
    return None


def _pick_media_type(types, accept):
    if accept and accept != "*/*":
        wanted = next((t for t in types if t in accept), None)
        if wanted:
            return wanted
    return next((t for t in types if t == "application/json"), None) or next((t for t in types if is_json_media_type(t)), None) or types[0]
