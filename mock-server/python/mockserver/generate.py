"""Fake data from JSON Schema. Mirrors node/src/generate.js line for line: same rules,
same order of random draws, so the same seed gives the same data in both implementations."""

import base64
import json
import math
import re
from datetime import datetime, timedelta, timezone

from .data import CITIES, COMPANIES, COUNTRIES, CURRENCIES, FIRST_NAMES, LAST_NAMES, STATUSES, STREETS, WORDS
from .schema import clone, deref, is_null_schema, is_number, merge_all_of, schema_type

MAX_DEPTH = 12
BASE_TIME = datetime(2024, 1, 1, tzinfo=timezone.utc)
ID_NAME = re.compile(r"(Id|_id|-id|ID)$")


class _Omit:
    """Returned when a value must be left out (recursion cut-off). Equivalent of `undefined` in JS."""

    def __repr__(self):
        return "OMIT"


OMIT = _Omit()


class Context:
    def __init__(self, root, rng, direction="response"):
        self.root = root
        self.rng = rng
        self.direction = direction


def generate(schema, ctx, name="", depth=0, stack=()):
    if not isinstance(schema, dict):
        return None

    ref = schema.get("$ref")
    if isinstance(ref, str):
        if ref in stack or depth > MAX_DEPTH:
            return OMIT
        return generate(deref(ctx.root, schema), ctx, name, depth + 1, (*stack, ref))
    if "const" in schema:
        return clone(schema["const"])
    if "example" in schema:
        return clone(schema["example"])
    if isinstance(schema.get("examples"), list) and schema["examples"]:
        return clone(schema["examples"][0])
    if isinstance(schema.get("enum"), list) and schema["enum"]:
        return clone(ctx.rng.pick(schema["enum"]))
    if isinstance(schema.get("allOf"), list) and schema["allOf"]:
        return generate(merge_all_of(ctx.root, schema), ctx, name, depth + 1, stack)
    alternatives = _non_empty(schema.get("oneOf")) or _non_empty(schema.get("anyOf"))
    if alternatives:
        choice = next((s for s in alternatives if not is_null_schema(deref(ctx.root, s))), alternatives[0])
        return generate(choice, ctx, name, depth + 1, stack)

    kind = schema_type(schema)
    if kind == "object":
        return _object(schema, ctx, depth, stack)
    if kind == "array":
        return _array(schema, ctx, name, depth, stack)
    if kind == "integer":
        return _integer(schema, ctx.rng, name)
    if kind == "number":
        return _number(schema, ctx.rng, name)
    if kind == "boolean":
        return ctx.rng.bool()
    if kind == "null":
        return None
    return _string(schema, ctx.rng, name)


def _non_empty(items):
    return items if isinstance(items, list) and items else None


def _object(schema, ctx, depth, stack):
    out = {}
    properties = schema.get("properties") or {}
    for key, sub in properties.items():
        resolved = deref(ctx.root, sub) or {}
        if ctx.direction == "response" and resolved.get("writeOnly") is True:
            continue
        if ctx.direction == "request" and resolved.get("readOnly") is True:
            continue
        value = generate(sub, ctx, key, depth + 1, stack)
        if value is not OMIT:
            out[key] = value
    extra = schema.get("additionalProperties")
    if not properties and isinstance(extra, dict):
        for i in range(1, 3):
            value = generate(extra, ctx, "", depth + 1, stack)
            if value is not OMIT:
                out[f"additionalProp{i}"] = value
    return out


def _singular(name):
    if name.endswith("ies") and len(name) > 3:
        return name[:-3] + "y"
    if name.endswith("s") and len(name) > 1:
        return name[:-1]
    return name


def _array(schema, ctx, name, depth, stack):
    low = schema.get("minItems")
    low = 1 if low is None else low
    high = schema.get("maxItems")
    high = low + 2 if high is None else high
    if high < low:
        high = low
    low = max(low, min(1, high))
    count = ctx.rng.int(low, high)
    items = schema.get("items") if isinstance(schema.get("items"), dict) else {}
    item_name = _singular(name)
    out = []
    seen = set()
    attempts = 0
    while len(out) < count and attempts < count * 5:
        attempts += 1
        value = generate(items, ctx, item_name, depth + 1, stack)
        if value is OMIT:
            break
        if schema.get("uniqueItems") is True:
            key = json.dumps(value, sort_keys=False, separators=(",", ":"))
            if key in seen:
                continue
            seen.add(key)
        out.append(value)
    return out


# ------------------------------------------------------------------ numbers


def _numeric_range(schema, defaults, step):
    low = schema.get("minimum") if is_number(schema.get("minimum")) else None
    high = schema.get("maximum") if is_number(schema.get("maximum")) else None
    exclusive_min = schema.get("exclusiveMinimum")
    exclusive_max = schema.get("exclusiveMaximum")
    if exclusive_min is True:
        if low is not None:
            low += step
    elif is_number(exclusive_min):
        low = exclusive_min + step
    if exclusive_max is True:
        if high is not None:
            high -= step
    elif is_number(exclusive_max):
        high = exclusive_max - step
    if low is None and high is None:
        low, high = defaults
    elif low is None:
        low = min(defaults[0], high)
    elif high is None:
        high = max(defaults[1], low)
    if high < low:
        high = low
    return low, high


def _integer_defaults(name):
    n = _normalize(name)
    if n == "id" or ID_NAME.search(name or ""):
        return (1, 1000)
    if n == "age":
        return (18, 80)
    if n == "year":
        return (1990, 2026)
    if n in ("count", "total", "quantity", "qty", "stock", "totalcount"):
        return (0, 100)
    if n == "page":
        return (1, 10)
    if n in ("limit", "size", "pagesize", "perpage"):
        return (10, 50)
    if n in ("rating", "stars"):
        return (1, 5)
    if n == "port":
        return (1024, 65535)
    if n in ("price", "amount", "cost"):
        return (1, 500)
    return (1, 100)


def _number_defaults(name):
    n = _normalize(name)
    if n in ("price", "amount", "cost", "total", "subtotal", "balance", "salary", "fee"):
        return (1, 500)
    if n in ("lat", "latitude"):
        return (-90, 90)
    if n in ("lng", "lon", "long", "longitude"):
        return (-180, 180)
    if n in ("rating", "score"):
        return (0, 5)
    if n in ("percent", "percentage", "rate", "discount"):
        return (0, 100)
    return (0, 1000)


def _integer(schema, rng, name):
    low, high = _numeric_range(schema, _integer_defaults(name), 1)
    low = math.ceil(low)
    high = math.floor(high)
    if high < low:
        high = low
    value = rng.int(low, high)
    step = schema.get("multipleOf")
    if is_number(step) and step > 0:
        value = math.floor(value / step + 0.5) * step
        if value > high:
            value -= step
        if value < low:
            value += step
    return value


def _number(schema, rng, name):
    low, high = _numeric_range(schema, _number_defaults(name), 0.01)
    value = low + rng.next() * (high - low)
    value = math.floor(value * 100 + 0.5) / 100
    if value > high:
        value = high
    if value < low:
        value = low
    step = schema.get("multipleOf")
    if is_number(step) and step > 0:
        value = math.floor(value / step + 0.5) * step
        value = math.floor(value * 1e6 + 0.5) / 1e6
    return value


# ------------------------------------------------------------------ strings


def _normalize(name):
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())


def _words(rng, count):
    return " ".join(rng.pick(WORDS) for _ in range(count))


def _capitalize(text):
    return text[0].upper() + text[1:] if text else text


def _sentence(rng, count):
    return _capitalize(_words(rng, count)) + "."


def _hex(rng, length):
    return "".join(format(rng.int(0, 15), "x") for _ in range(length))


def uuid(rng):
    data = [rng.int(0, 255) for _ in range(16)]
    data[6] = (data[6] & 0x0F) | 0x40
    data[8] = (data[8] & 0x3F) | 0x80
    h = "".join(format(b, "02x") for b in data)
    return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def iso_date_time(rng):
    days = rng.int(0, 729)
    seconds = rng.int(0, 86399)
    moment = BASE_TIME + timedelta(days=days, seconds=seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%S") + "Z"


def _email(rng):
    return f"{rng.pick(FIRST_NAMES)}.{rng.pick(LAST_NAMES)}{rng.int(1, 99)}@example.com".lower()


def _string_by_format(fmt, rng):
    if fmt == "date-time":
        return iso_date_time(rng)
    if fmt == "date":
        return iso_date_time(rng)[:10]
    if fmt == "time":
        return iso_date_time(rng)[11:19]
    if fmt == "email":
        return _email(rng)
    if fmt == "uuid":
        return uuid(rng)
    if fmt in ("uri", "url", "uri-reference"):
        return f"https://example.com/{rng.pick(WORDS)}"
    if fmt == "hostname":
        return f"{rng.pick(WORDS)}.example.com"
    if fmt == "ipv4":
        return ".".join(str(x) for x in [rng.int(1, 254), rng.int(0, 255), rng.int(0, 255), rng.int(1, 254)])
    if fmt == "ipv6":
        return ":".join(format(rng.int(0, 65535), "x") for _ in range(8))
    if fmt == "byte":
        return base64.b64encode(rng.pick(WORDS).encode("utf-8")).decode("ascii")
    if fmt == "binary":
        return ""
    if fmt == "password":
        return f"{rng.pick(WORDS)}-{rng.int(1000, 9999)}!"
    return None


NAME_KEYS = ("name", "fullname", "displayname")
FIRST_KEYS = ("firstname", "givenname")
LAST_KEYS = ("lastname", "surname", "familyname")
USERNAME_KEYS = ("username", "login", "handle", "nickname")
STREET_KEYS = ("street", "address", "addressline1", "line1")
ZIP_KEYS = ("zip", "zipcode", "postalcode", "postcode")
COMPANY_KEYS = ("company", "organization", "organisation", "org", "employer", "publisher")
TITLE_KEYS = ("title", "subject", "headline")
TEXT_KEYS = ("description", "summary", "bio", "body", "content", "comment", "message", "text", "notes", "note", "details")
IMAGE_KEYS = ("avatar", "image", "photo", "picture", "thumbnail", "icon", "logo", "imageurl", "avatarurl", "photourl", "cover", "coverurl")
URL_KEYS = ("url", "website", "link", "href", "homepage", "uri")
TOKEN_KEYS = ("token", "accesstoken", "refreshtoken", "apikey", "secret", "idtoken")
LANG_KEYS = ("language", "lang", "locale")
DATE_KEYS = ("date", "timestamp", "createdat", "updatedat")
DATE_NAME = re.compile(r"(At|_at|Date|_date)$")


def _string_by_name(name, rng):
    n = _normalize(name)
    if not n:
        return None
    if n in ("id", "uuid") or ID_NAME.search(name):
        return uuid(rng)
    if n in NAME_KEYS:
        return f"{rng.pick(FIRST_NAMES)} {rng.pick(LAST_NAMES)}"
    if n in FIRST_KEYS:
        return rng.pick(FIRST_NAMES)
    if n in LAST_KEYS:
        return rng.pick(LAST_NAMES)
    if n in USERNAME_KEYS:
        return f"{rng.pick(FIRST_NAMES).lower()}{rng.int(1, 99)}"
    if "email" in n:
        return _email(rng)
    if "phone" in n or n in ("mobile", "tel"):
        return f"+1-555-{rng.int(100, 999)}-{rng.int(1000, 9999)}"
    if n == "city":
        return rng.pick(CITIES)
    if n == "country":
        return rng.pick(COUNTRIES)
    if n in STREET_KEYS:
        return f"{rng.int(1, 9999)} {rng.pick(STREETS)}"
    if n in ZIP_KEYS:
        return str(rng.int(10000, 99999))
    if n in COMPANY_KEYS:
        return rng.pick(COMPANIES)
    if n in TITLE_KEYS:
        return _capitalize(_words(rng, 3))
    if n in TEXT_KEYS:
        return _sentence(rng, 8)
    if n in IMAGE_KEYS:
        return f"https://picsum.photos/seed/{rng.pick(WORDS)}/400"
    if n in URL_KEYS:
        return f"https://example.com/{rng.pick(WORDS)}"
    if n in ("color", "colour"):
        return "#" + format(rng.int(0, 0xFFFFFF), "06x")
    if n == "currency":
        return rng.pick(CURRENCIES)
    if n == "tokentype":
        return "Bearer"
    if n in TOKEN_KEYS:
        return _hex(rng, 32)
    if n == "slug":
        return f"{rng.pick(WORDS)}-{rng.pick(WORDS)}"
    if n == "status":
        return rng.pick(STATUSES)
    if n in LANG_KEYS:
        return "en"
    if n == "isbn":
        return f"978-{rng.int(0, 9)}-{rng.int(100, 999)}-{rng.int(10000, 99999)}-{rng.int(0, 9)}"
    if DATE_NAME.search(name) or n in DATE_KEYS:
        return iso_date_time(rng)
    if n == "password":
        return f"{rng.pick(WORDS)}-{rng.int(1000, 9999)}!"
    return None


def _string(schema, rng, name):
    value = _string_by_format(schema.get("format"), rng)
    if value is None:
        value = _string_by_name(name, rng)
    if value is None:
        count = rng.int(1, 3)
        value = _words(rng, count)
    minimum = schema.get("minLength") if is_number(schema.get("minLength")) else 0
    while len(value) < minimum:
        value += (" " if value else "") + rng.pick(WORDS)
    maximum = schema.get("maxLength")
    if is_number(maximum) and len(value) > maximum:
        value = value[:maximum]
    return value
