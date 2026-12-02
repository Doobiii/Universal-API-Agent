import json
import re
from pathlib import Path

SHARED = Path(__file__).resolve().parents[2] / "shared"
SPEC_PATH = SHARED / "bookstore.openapi.yaml"
CASES = json.loads((SHARED / "cases.json").read_text(encoding="utf-8"))["cases"]


def request_parts(request):
    """(method, path, query, headers, body bytes) for a shared case."""
    headers = dict(request.get("headers") or {})
    body = None
    if "bodyText" in request:
        body = request["bodyText"].encode("utf-8")
    elif "body" in request:
        body = json.dumps(request["body"]).encode("utf-8")
        headers.setdefault("content-type", "application/json")
    query = [tuple(pair) for pair in request.get("query") or []]
    return request["method"], request["path"], query, headers, body


def get_path(value, dotted):
    current = value
    for part in re.findall(r"[^.\[\]]+", dotted):
        if not isinstance(current, (dict, list)):
            return None
        if isinstance(current, list):
            index = int(part)
            current = current[index] if index < len(current) else None
        else:
            current = current.get(part)
    return current


def same(a, b):
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def check_expectations(expect, status, headers, text):
    """Return a list of failure messages (empty when the response satisfies `expect`)."""
    failures = []
    try:
        data = json.loads(text) if text else None
    except ValueError:
        data = None
    if "status" in expect and status != expect["status"]:
        failures.append(f"status {status} != {expect['status']} (body: {text})")
    for key, value in (expect.get("headers") or {}).items():
        if headers.get(key) != value:
            failures.append(f"header {key}={headers.get(key)} != {value}")
    for key in expect.get("headerPresent") or []:
        if not headers.get(key):
            failures.append(f"header {key} missing")
    if "bodyEquals" in expect and not same(data, expect["bodyEquals"]):
        failures.append(f"body {text} != {expect['bodyEquals']}")
    if "bodyText" in expect and text != expect["bodyText"]:
        failures.append(f"body text {text!r} != {expect['bodyText']!r}")
    for key in expect.get("bodyHas") or []:
        if not isinstance(data, dict) or key not in data:
            failures.append(f'body lacks "{key}": {text}')
    for key in expect.get("bodyLacks") or []:
        if isinstance(data, dict) and key in data:
            failures.append(f'body should not contain "{key}"')
    for dotted, value in (expect.get("bodyPaths") or {}).items():
        actual = get_path(data, dotted)
        if not same(actual, value):
            failures.append(f"body.{dotted}={actual!r} != {value!r}")
    if expect.get("bodyIsArray") and not isinstance(data, list):
        failures.append(f"body is not an array: {text}")
    if expect.get("bodyEmpty") and text:
        failures.append(f"body should be empty: {text}")
    for wanted in expect.get("errors") or []:
        details = (data or {}).get("details") or [] if isinstance(data, dict) else []
        if not any(d.get("location") == wanted["location"] and d.get("path") == wanted["path"] for d in details):
            failures.append(f"missing error {wanted['location']}:{wanted['path']} in {details}")
    return failures
