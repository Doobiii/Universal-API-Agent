"""Loading an OpenAPI document and compiling its paths into routes. Mirrors node/src/spec.js."""

import json
import re
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

import yaml

from .schema import SpecError, deref, resolve_pointer

HTTP_METHODS = ["get", "put", "post", "delete", "options", "head", "patch", "trace"]


class _Yaml12Loader(yaml.SafeLoader):
    """SafeLoader that behaves like YAML 1.2 for the cases that matter in specs:
    dates stay strings and only true/false are booleans (not yes/no/on/off)."""


_Yaml12Loader.yaml_implicit_resolvers = {
    first: [(tag, regex) for tag, regex in resolvers if tag not in ("tag:yaml.org,2002:timestamp", "tag:yaml.org,2002:bool")]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_Yaml12Loader.add_implicit_resolver(
    "tag:yaml.org,2002:bool",
    re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"),
    list("tTfF"),
)


def _string_keys(node):
    """JSON (and the Node implementation) only has string keys; YAML can produce `200:` as an int."""
    if isinstance(node, dict):
        return {(k if isinstance(k, str) else _scalar_key(k)): _string_keys(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_string_keys(item) for item in node]
    return node


def _scalar_key(key):
    if isinstance(key, bool):
        return "true" if key else "false"
    if key is None:
        return "null"
    return str(key)


def is_url(source: str) -> bool:
    return bool(re.match(r"^https?://", str(source), re.IGNORECASE))


def read_spec_text(source: str) -> str:
    if is_url(source):
        with urllib.request.urlopen(source, timeout=15) as response:  # noqa: S310 - user-supplied spec URL
            return response.read().decode("utf-8")
    return Path(source).read_text(encoding="utf-8")


def parse_spec_text(text: str, source: str = "spec"):
    try:
        if text.lstrip().startswith("{"):
            return json.loads(text)
        return _string_keys(yaml.load(text, Loader=_Yaml12Loader))  # noqa: S506 - safe loader subclass
    except (json.JSONDecodeError, yaml.YAMLError) as err:
        raise SpecError(f"{source} is not valid JSON or YAML: {err}") from err


@dataclass
class Route:
    method: str
    template: str
    pattern: str
    regex: re.Pattern
    names: list
    literal_segments: int
    operation: dict
    params: list
    request_body: dict | None
    security: list


@dataclass
class CompiledSpec:
    document: dict
    routes: list = field(default_factory=list)
    base_path: str = ""
    title: str = "API"
    version: str = ""


def load_spec(source: str) -> CompiledSpec:
    """Load, check and compile a spec. Raises SpecError with a readable message on any problem."""
    return compile_spec(parse_spec_text(read_spec_text(source), source))


def compile_spec(document) -> CompiledSpec:
    _check_document(document)
    info = document.get("info") or {}
    return CompiledSpec(
        document=document,
        routes=_build_routes(document),
        base_path=_base_path(document),
        title=info.get("title") or "API",
        version=str(info.get("version") or ""),
    )


def _check_document(document):
    if not isinstance(document, dict):
        raise SpecError("The spec must be a JSON/YAML object")
    if document.get("swagger"):
        raise SpecError(
            "Swagger 2.0 specs are not supported yet. Convert it to OpenAPI 3 first "
            "(for example with https://converter.swagger.io)."
        )
    if not re.match(r"^3\.", str(document.get("openapi") or "")):
        raise SpecError('Not an OpenAPI 3.x document (missing "openapi: 3.x" field)')
    if not isinstance(document.get("paths"), dict):
        raise SpecError('The spec has no "paths"')
    problems = []

    def visit(ref):
        if not ref.startswith("#"):
            problems.append(f"external $ref not supported: {ref}")
            return
        try:
            resolve_pointer(document, ref)
        except SpecError:
            problems.append(f"unresolvable $ref: {ref}")

    _walk_refs(document, visit)
    if problems:
        unique = list(dict.fromkeys(problems))
        raise SpecError("Invalid references in spec:\n  - " + "\n  - ".join(unique[:10]))


def _walk_refs(node, visit):
    if isinstance(node, list):
        for item in node:
            _walk_refs(item, visit)
    elif isinstance(node, dict):
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str):
                visit(value)
            else:
                _walk_refs(value, visit)


def _base_path(document) -> str:
    servers = document.get("servers")
    server = servers[0] if isinstance(servers, list) and servers else None
    if not isinstance(server, dict) or not isinstance(server.get("url"), str):
        return ""
    variables = server.get("variables") or {}

    def substitute(match):
        default = (variables.get(match.group(1)) or {}).get("default")
        return "" if default is None else str(default)

    url = re.sub(r"\{([^}]+)\}", substitute, server["url"])
    if re.match(r"^[a-z][a-z0-9+.-]*://", url, re.IGNORECASE):
        try:
            url = urlparse(url).path
        except ValueError:
            return ""
    url = re.sub(r"/+$", "", url)
    return url if url.startswith("/") else ""


def compile_template(template: str):
    names = []
    source = ""
    for piece in re.split(r"(\{[^}/]+\})", template):
        if not piece:
            continue
        if re.fullmatch(r"\{[^}/]+\}", piece):
            names.append(piece[1:-1])
            source += "([^/]+)"
        else:
            source += re.escape(piece)
    literal_segments = len([s for s in template.split("/") if s and "{" not in s])
    pattern = source + "/?"
    return pattern, re.compile(pattern), names, literal_segments


def _merge_parameters(document, shared, own):
    merged = {}
    for raw in [*shared, *own]:
        param = deref(document, raw)
        if not isinstance(param, dict) or not param.get("name") or not param.get("in"):
            continue
        merged[f"{param['in']}:{param['name']}"] = param
    return list(merged.values())


def _build_routes(document):
    routes = []
    for template, raw_item in document["paths"].items():
        item = deref(document, raw_item) or {}
        shared = item.get("parameters") if isinstance(item.get("parameters"), list) else []
        pattern, regex, names, literal_segments = compile_template(template)
        for method in HTTP_METHODS:
            operation = item.get(method)
            if not isinstance(operation, dict):
                continue
            own = operation.get("parameters") if isinstance(operation.get("parameters"), list) else []
            params = _merge_parameters(document, shared, own)
            for name in names:
                if not any(p.get("in") == "path" and p.get("name") == name for p in params):
                    params.append({"name": name, "in": "path", "required": True, "schema": {"type": "string"}})
            if isinstance(operation.get("security"), list):
                security = operation["security"]
            elif isinstance(document.get("security"), list):
                security = document["security"]
            else:
                security = []
            routes.append(Route(
                method=method.upper(),
                template=template,
                pattern=pattern,
                regex=regex,
                names=names,
                literal_segments=literal_segments,
                operation=operation,
                params=params,
                request_body=deref(document, operation["requestBody"]) if operation.get("requestBody") else None,
                security=security,
            ))
    routes.sort(key=lambda r: (-r.literal_segments, len(r.names), r.template, HTTP_METHODS.index(r.method.lower())))
    return routes
