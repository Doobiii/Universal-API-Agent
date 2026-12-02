"""Request validation against OpenAPI 3.0 / 3.1 schemas. Mirrors node/src/validate.js;
error messages must match exactly."""

import json
import math
import re

from .schema import deref, is_number, merge_all_of, schema_type

MAX_ERRORS = 20

FORMATS = {
    "email": re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$"),
    "uuid": re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"),
    "date": re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$"),
    "date-time": re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ][0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?([Zz]|[+-][0-9]{2}:[0-9]{2})$"),
}


def json_type(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "integer" if value.is_integer() else "number"
    return "string"


def deep_equal(a, b) -> bool:
    if json_type(a) != json_type(b):
        return False
    if isinstance(a, list):
        return len(a) == len(b) and all(deep_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(deep_equal(a[k], b[k]) for k in a)
    return a == b


def show(value) -> str:
    return json.dumps(num(value) if is_number(value) else value, ensure_ascii=False, separators=(",", ":"))


def num(value):
    """Format numbers like JavaScript does (1.0 -> 1)."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def validate_value(value, schema_in, root, path, errors, mode="request", depth=0):
    """Validate `value`, appending {"path", "message"} dicts to `errors`."""
    if len(errors) >= MAX_ERRORS or depth > 40:
        return errors
    if schema_in is True or schema_in is None:
        return errors
    if schema_in is False:
        errors.append({"path": path, "message": "is not allowed"})
        return errors
    schema = deref(root, schema_in)
    if not isinstance(schema, dict):
        return errors

    if value is None and schema.get("nullable") is True:
        return errors

    if isinstance(schema.get("allOf"), list):
        for part in schema["allOf"]:
            validate_value(value, part, root, path, errors, mode, depth + 1)
    for key in ("anyOf", "oneOf"):
        options = schema.get(key)
        if isinstance(options, list) and options:
            ok = any(len(validate_value(value, option, root, path, [], mode, depth + 1)) == 0 for option in options)
            if not ok:
                errors.append({"path": path, "message": "does not match any of the allowed schemas"})
    if "const" in schema and not deep_equal(value, schema["const"]):
        errors.append({"path": path, "message": f"must be equal to {show(schema['const'])}"})
    if isinstance(schema.get("enum"), list) and not any(deep_equal(option, value) for option in schema["enum"]):
        errors.append({"path": path, "message": "must be one of: " + ", ".join(show(v) for v in schema["enum"])})

    declared = schema.get("type")
    types = declared if isinstance(declared, list) else [declared] if isinstance(declared, str) else None
    actual = json_type(value)
    if types is not None and not any(t == actual or (t == "number" and actual == "integer") for t in types):
        errors.append({"path": path, "message": f"expected {' or '.join(types)}, got {actual}"})
        return errors

    if actual == "string":
        _string(value, schema, path, errors)
    elif actual in ("integer", "number"):
        _number(value, schema, path, errors)
    elif actual == "array":
        _array(value, schema, root, path, errors, mode, depth)
    elif actual == "object":
        _object(value, schema, root, path, errors, mode, depth)
    return errors


def _string(value, schema, path, errors):
    if is_number(schema.get("minLength")) and len(value) < schema["minLength"]:
        errors.append({"path": path, "message": f"must be at least {num(schema['minLength'])} characters"})
    if is_number(schema.get("maxLength")) and len(value) > schema["maxLength"]:
        errors.append({"path": path, "message": f"must be at most {num(schema['maxLength'])} characters"})
    pattern = schema.get("pattern")
    if isinstance(pattern, str):
        try:
            regex = re.compile(pattern)
        except re.error:
            regex = None  # invalid or engine-specific pattern: skip rather than reject valid input
        if regex is not None and not regex.search(value):
            errors.append({"path": path, "message": f"must match pattern {pattern}"})
    fmt = FORMATS.get(schema.get("format"))
    if fmt is not None and not fmt.search(value):
        errors.append({"path": path, "message": f"must be a valid {schema['format']}"})


def _number(value, schema, path, errors):
    ex_min = schema.get("exclusiveMinimum")
    ex_max = schema.get("exclusiveMaximum")
    if is_number(schema.get("minimum")):
        minimum = schema["minimum"]
        if (value <= minimum) if ex_min is True else (value < minimum):
            errors.append({"path": path, "message": f"must be {'>' if ex_min is True else '>='} {num(minimum)}"})
    if is_number(ex_min) and value <= ex_min:
        errors.append({"path": path, "message": f"must be > {num(ex_min)}"})
    if is_number(schema.get("maximum")):
        maximum = schema["maximum"]
        if (value >= maximum) if ex_max is True else (value > maximum):
            errors.append({"path": path, "message": f"must be {'<' if ex_max is True else '<='} {num(maximum)}"})
    if is_number(ex_max) and value >= ex_max:
        errors.append({"path": path, "message": f"must be < {num(ex_max)}"})
    step = schema.get("multipleOf")
    if is_number(step) and step > 0:
        quotient = value / step
        if abs(quotient - math.floor(quotient + 0.5)) > 1e-9:
            errors.append({"path": path, "message": f"must be a multiple of {num(step)}"})


def _array(value, schema, root, path, errors, mode, depth):
    if is_number(schema.get("minItems")) and len(value) < schema["minItems"]:
        errors.append({"path": path, "message": f"must have at least {num(schema['minItems'])} items"})
    if is_number(schema.get("maxItems")) and len(value) > schema["maxItems"]:
        errors.append({"path": path, "message": f"must have at most {num(schema['maxItems'])} items"})
    if schema.get("uniqueItems") is True:
        duplicate = any(any(deep_equal(item, other) for other in value[:i]) for i, item in enumerate(value))
        if duplicate:
            errors.append({"path": path, "message": "must not contain duplicate items"})
    if isinstance(schema.get("items"), dict):
        for i, item in enumerate(value):
            validate_value(item, schema["items"], root, f"{path}[{i}]", errors, mode, depth + 1)


def _object(value, schema, root, path, errors, mode, depth):
    properties = schema.get("properties") or {}
    for key in schema.get("required") or []:
        if key in value:
            continue
        prop = (deref(root, properties[key]) or {}) if key in properties else {}
        if mode == "request" and prop.get("readOnly") is True:
            continue
        if mode == "response" and prop.get("writeOnly") is True:
            continue
        errors.append({"path": f"{path}.{key}", "message": "is required"})
    extra = schema.get("additionalProperties")
    for key, item in value.items():
        if key in properties:
            validate_value(item, properties[key], root, f"{path}.{key}", errors, mode, depth + 1)
        elif extra is False:
            errors.append({"path": f"{path}.{key}", "message": "is not allowed"})
        elif isinstance(extra, dict):
            validate_value(item, extra, root, f"{path}.{key}", errors, mode, depth + 1)
    count = len(value)
    if is_number(schema.get("minProperties")) and count < schema["minProperties"]:
        errors.append({"path": path, "message": f"must have at least {num(schema['minProperties'])} properties"})
    if is_number(schema.get("maxProperties")) and count > schema["maxProperties"]:
        errors.append({"path": path, "message": f"must have at most {num(schema['maxProperties'])} properties"})


# ------------------------------------------------------------------ parameter coercion

INTEGER = re.compile(r"-?[0-9]+")
NUMBER = re.compile(r"-?([0-9]+\.?[0-9]*|\.[0-9]+)([eE][+-]?[0-9]+)?")


def coerce(raw, schema_in, root, explode=True):
    """Turn a raw string (or list of strings) from a URL/header into the type the schema expects."""
    schema = deref(root, schema_in) or {}
    options = schema.get("anyOf") if isinstance(schema.get("anyOf"), list) and schema["anyOf"] else None
    if options is None and isinstance(schema.get("oneOf"), list) and schema["oneOf"]:
        options = schema["oneOf"]
    if options:
        for option in options:
            candidate = coerce(raw, option, root, explode)
            if not validate_value(candidate, option, root, "", [], "request"):
                return candidate
        return raw[0] if isinstance(raw, list) else raw
    if isinstance(schema.get("allOf"), list) and schema["allOf"]:
        return coerce(raw, merge_all_of(root, schema), root, explode)
    kind = schema_type(schema)
    if kind == "array":
        items = raw if isinstance(raw, list) else [raw]
        if len(items) == 1 and explode is False:
            items = str(items[0]).split(",")
        return [coerce(item, schema.get("items") or {}, root, True) for item in items]
    value = raw[0] if isinstance(raw, list) else raw
    if not isinstance(value, str):
        return value
    if kind == "integer" and INTEGER.fullmatch(value):
        return int(value)
    if kind == "number" and NUMBER.fullmatch(value):
        return num(float(value))
    if kind == "boolean" and value in ("true", "false"):
        return value == "true"
    if kind == "null" and value == "":
        return None
    return value
