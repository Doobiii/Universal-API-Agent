"""Helpers for OpenAPI / JSON Schema documents. Mirrors node/src/schema.js."""

import copy
import re
from urllib.parse import unquote


class SpecError(ValueError):
    """The spec cannot be used (bad reference, unsupported version, ...)."""


def is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def js_truthy(value) -> bool:
    """JavaScript truthiness: {} and [] are truthy, 0/''/None/False are not."""
    if value is None or value is False:
        return False
    if is_number(value):
        return value != 0
    if isinstance(value, str):
        return value != ""
    return True


def resolve_pointer(root, ref):
    if not isinstance(ref, str) or not ref.startswith("#"):
        raise SpecError(f"External $ref is not supported: {ref}")
    parts = ref[1:].split("/")
    if parts and parts[0] == "":
        parts.pop(0)
    current = root
    for raw in parts:
        key = unquote(raw).replace("~1", "/").replace("~0", "~")
        if isinstance(current, list) and key.isdigit() and int(key) < len(current):
            current = current[int(key)]
            continue
        if not isinstance(current, dict) or key not in current:
            raise SpecError(f"Unresolvable $ref: {ref}")
        current = current[key]
    return current


def deref(root, node):
    """Follow a chain of $refs until a non-ref node is reached."""
    current = node
    hops = 0
    while isinstance(current, dict) and isinstance(current.get("$ref"), str):
        hops += 1
        if hops > 32:
            raise SpecError(f"Circular $ref chain at {current['$ref']}")
        current = resolve_pointer(root, current["$ref"])
    return current


def schema_type(schema) -> str:
    """The type used when generating or coercing a value."""
    declared = schema.get("type")
    if isinstance(declared, list):
        return next((t for t in declared if t != "null"), "null")
    if isinstance(declared, str):
        return declared
    if js_truthy(schema.get("properties")) or js_truthy(schema.get("additionalProperties")):
        return "object"
    if js_truthy(schema.get("items")):
        return "array"
    return "string"


def is_null_schema(schema) -> bool:
    if not isinstance(schema, dict):
        return False
    declared = schema.get("type")
    if declared == "null":
        return True
    return isinstance(declared, list) and len(declared) == 1 and declared[0] == "null"


def merge_all_of(root, schema, depth=0):
    """Flatten allOf into one object schema (properties and required are merged)."""
    out = {key: value for key, value in schema.items() if key != "allOf"}
    for raw in schema["allOf"]:
        part = deref(root, raw)
        if not isinstance(part, dict):
            continue
        if isinstance(part.get("allOf"), list) and depth < 8:
            part = merge_all_of(root, part, depth + 1)
        for key, value in part.items():
            if key == "properties":
                out["properties"] = {**(out.get("properties") or {}), **value}
            elif key == "required":
                out["required"] = list(dict.fromkeys([*(out.get("required") or []), *value]))
            elif key not in out:
                out[key] = value
    return out


def is_plain_object(value) -> bool:
    return isinstance(value, dict)


def clone(value):
    return copy.deepcopy(value)


def is_json_media_type(media_type: str) -> bool:
    return media_type == "application/json" or bool(re.search(r"\+json$", media_type)) or bool(re.search(r"/json$", media_type))
