"""Build a plausible example value from a JSON Schema, to pre-fill the body editor."""

from __future__ import annotations

_FORMATS = {
    "date-time": "2026-01-01T12:00:00Z", "date": "2026-01-01", "time": "12:00:00",
    "email": "user@example.com", "uuid": "3fa85f64-5717-4562-b3fc-2c963f66afa6",
    "uri": "https://example.com", "url": "https://example.com", "ipv4": "192.0.2.1", "ipv6": "2001:db8::1",
    "hostname": "example.com", "binary": "", "byte": "", "password": "********",
}


def example_for(schema, components: dict, *, depth: int = 0, seen: frozenset = frozenset()):
    if not isinstance(schema, dict) or depth > 8:
        return None
    if "examples" in schema and isinstance(schema["examples"], list) and schema["examples"]:
        return schema["examples"][0]
    for k in ("example", "default", "const"):
        if k in schema:
            return schema[k]
    if "$ref" in schema:
        ref = schema["$ref"]
        name = ref.rsplit("/", 1)[-1]
        if ref in seen:
            return {}
        target = (components.get("schemas") or {}).get(name)
        return example_for(target, components, depth=depth + 1, seen=seen | {ref})
    if schema.get("enum"):
        return schema["enum"][0]
    if "allOf" in schema:
        out = {}
        for s in schema["allOf"]:
            v = example_for(s, components, depth=depth + 1, seen=seen)
            if isinstance(v, dict):
                out.update(v)
        return out
    for k in ("oneOf", "anyOf"):
        if schema.get(k):
            non_null = [s for s in schema[k] if not (isinstance(s, dict) and s.get("type") == "null")]
            return example_for((non_null or schema[k])[0], components, depth=depth + 1, seen=seen)
    t = schema.get("type")
    if isinstance(t, list):
        t = next((x for x in t if x != "null"), None)
    if t is None:
        t = "object" if "properties" in schema else ("array" if "items" in schema else None)
    if t == "object":
        props = schema.get("properties") or {}
        out = {}
        for name, s in props.items():
            if isinstance(s, dict) and s.get("readOnly"):
                continue
            out[name] = example_for(s, components, depth=depth + 1, seen=seen)
        return out
    if t == "array":
        item = example_for(schema.get("items") or {}, components, depth=depth + 1, seen=seen)
        return [] if item is None else [item]
    if t == "string":
        if schema.get("format") in _FORMATS:
            return _FORMATS[schema["format"]]
        n = schema.get("minLength", 0)
        return "string" if n <= 6 else "s" * n
    if t == "integer":
        return int(schema.get("minimum", 0))
    if t == "number":
        return schema.get("minimum", 0)
    if t == "boolean":
        return False
    if t == "null":
        return None
    return None
