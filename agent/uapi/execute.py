"""Send a request to a backend on the allow-list and validate the response
(FR-14, FR-15, PLAN.md §8 and §9.4).

Safety rules enforced here, not in the UI:
* only configured targets; the path must be relative; the final URL must
  have exactly the target's origin and stay under its base path;
* redirects are never followed automatically;
* DELETE, any non-GET to a non-local target, and anything sent to a
  target flagged production require `confirmed=True`;
* 30 s timeout; response body capped at 2 MB.
"""

from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit

import httpx
from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

from .config import is_local_url

TIMEOUT_SECONDS = 30.0
MAX_BODY_BYTES = 2_000_000
_HOP_BY_HOP = {"host", "content-length", "connection", "transfer-encoding", "keep-alive", "upgrade",
               "proxy-authorization", "te", "trailer"}


class RequestRejected(ValueError):
    """The request breaks a safety rule. `needs_confirmation` means the UI may retry with confirmed=True."""

    def __init__(self, message: str, *, needs_confirmation: bool = False):
        super().__init__(message)
        self.needs_confirmation = needs_confirmation


@dataclass
class Outgoing:
    target: dict
    method: str
    path: str
    query: list[tuple[str, str]]
    headers: dict[str, str]
    body: str | None = None


def needs_confirmation(target: dict, method: str) -> str | None:
    method = method.upper()
    if target.get("production"):
        return f"{target['name']} is marked as production"
    if method == "DELETE":
        return "DELETE requests change data"
    if method not in ("GET", "HEAD", "OPTIONS") and not is_local_url(target["url"]):
        return f"{method} to a non-local target ({urlsplit(target['url']).hostname})"
    return None


def build_url(target: dict, path: str, query: list[tuple[str, str]]) -> str:
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//") or "\\" in path:
        raise RequestRejected("Path must be relative and start with a single '/'")
    if any(c in path for c in "\r\n\t ") or "#" in path:
        raise RequestRejected("Path contains characters that are not allowed (whitespace or '#')")
    if any(seg == ".." for seg in path.split("?")[0].split("/")):
        raise RequestRejected("Path may not contain '..' segments")
    base = target["url"].rstrip("/")
    url = base + path
    if query:
        url += ("&" if "?" in path else "?") + urlencode(query, doseq=True)
    t, u = urlsplit(base), urlsplit(url)
    if (u.scheme, u.hostname, u.port) != (t.scheme, t.hostname, t.port) or u.username or u.password:
        raise RequestRejected("Final URL does not match the target's origin")
    if not u.path.startswith(t.path):
        raise RequestRejected("Final URL leaves the target's base path")
    return url


def send(out: Outgoing, *, confirmed: bool = False) -> dict:
    reason = needs_confirmation(out.target, out.method)
    if reason and not confirmed:
        raise RequestRejected(f"Confirmation required: {reason}", needs_confirmation=True)
    url = build_url(out.target, out.path, out.query)
    headers = {k: v for k, v in out.headers.items() if k and k.lower() not in _HOP_BY_HOP}
    for k, v in headers.items():
        if any(c in k + v for c in "\r\n"):
            raise RequestRejected(f"Header {k!r} contains a line break")
    content = out.body.encode() if out.body is not None and out.method.upper() not in ("GET", "HEAD") else None

    started = time.perf_counter()
    try:
        with httpx.Client(timeout=TIMEOUT_SECONDS, follow_redirects=False,
                          verify=not out.target.get("insecureTls"), trust_env=False) as client:
            req = client.build_request(out.method.upper(), url, headers=headers, content=content)
            r = client.send(req, stream=True)
            try:
                chunks, size, truncated = [], 0, False
                for chunk in r.iter_bytes():
                    size += len(chunk)
                    if size > MAX_BODY_BYTES:
                        keep = MAX_BODY_BYTES - (size - len(chunk))
                        chunks.append(chunk[:max(keep, 0)])
                        truncated = True
                        break
                    chunks.append(chunk)
                raw = b"".join(chunks)
                elapsed = int((time.perf_counter() - started) * 1000)
                return _response_view(r, raw, elapsed, truncated, url)
            finally:
                r.close()
    except httpx.ConnectError:
        host = urlsplit(url).netloc
        return {"error": f"Could not reach {host} (connection refused). Is the backend running?", "url": url}
    except httpx.TimeoutException:
        return {"error": f"No response within {int(TIMEOUT_SECONDS)} s", "url": url}
    except httpx.HTTPError as e:
        return {"error": f"{e.__class__.__name__}: {e}", "url": url}


def _response_view(r: httpx.Response, raw: bytes, elapsed_ms: int, truncated: bool, url: str) -> dict:
    ctype = r.headers.get("content-type", "")
    view = {
        "url": url,
        "status": r.status_code,
        "reason": r.reason_phrase,
        "headers": list(r.headers.multi_items()),
        "timeMs": elapsed_ms,
        "size": len(raw),
        "truncated": truncated,
        "contentType": ctype,
    }
    if r.is_redirect:
        view["redirect"] = r.headers.get("location")
    textual = not ctype or any(t in ctype for t in ("json", "text", "xml", "javascript", "html", "yaml", "x-www-form"))
    if textual:
        text = raw.decode(r.encoding or "utf-8", errors="replace")
        view["body"] = text
        if "json" in ctype or (not ctype and text.lstrip()[:1] in "{["):
            try:
                if not truncated:
                    view["json"] = json.loads(text) if text.strip() else None
            except ValueError:
                view["jsonError"] = "Body is not valid JSON"
    elif ctype.startswith("image/") and not truncated and len(raw) <= 500_000:
        view["imageDataUrl"] = f"data:{ctype.split(';')[0]};base64,{base64.b64encode(raw).decode()}"
    else:
        view["body"] = None
        view["binary"] = True
    return view


# ---------------------------------------------------------------------------
# Response validation
# ---------------------------------------------------------------------------

def pick_response(endpoint: dict, status: int) -> tuple[str | None, dict | None]:
    responses = endpoint.get("responses", {})
    for key in (str(status), f"{str(status)[0]}XX", f"{str(status)[0]}xx", "default"):
        if key in responses:
            return key, responses[key]
    return None, None


def validate_response(endpoint: dict, components: dict, view: dict) -> dict:
    """Return {"status": "ok"|"mismatch"|"undocumented"|"unchecked", ...}."""
    status = view.get("status")
    if status is None:
        return {"status": "unchecked", "message": "No response"}
    key, spec = pick_response(endpoint, status)
    if spec is None:
        documented = ", ".join(sorted(endpoint.get("responses", {}))) or "none"
        return {"status": "undocumented", "message": f"Status {status} is not documented (documented: {documented})"}
    prov = spec.get("provenance", "declared")
    schema = spec.get("schema")
    if schema in (None, {}):
        return {"status": "unchecked", "matched": key, "provenance": prov,
                "message": "No response schema recorded for this status"}
    if "json" not in view:
        if view.get("truncated"):
            return {"status": "unchecked", "matched": key, "message": "Body truncated; not validated"}
        return {"status": "mismatch", "matched": key, "provenance": prov,
                "errors": [{"path": "", "message": f"Expected JSON, got {view.get('contentType') or 'no content type'}"}],
                "maybeFalseAlarm": prov != "declared"}
    errors = schema_errors(schema, components, view["json"])
    if not errors:
        return {"status": "ok", "matched": key, "provenance": prov}
    return {"status": "mismatch", "matched": key, "provenance": prov, "errors": errors[:50],
            "maybeFalseAlarm": prov != "declared"}


def schema_errors(schema: dict, components: dict, instance) -> list[dict]:
    root_doc = {"components": {"schemas": components.get("schemas", {})}}
    resource = Resource.from_contents(root_doc, default_specification=DRAFT202012)
    registry = Registry().with_resource("urn:uapi:root", resource)
    wrapped = {"$schema": "https://json-schema.org/draft/2020-12/schema", **_rebase_refs(schema)}
    v = Draft202012Validator(wrapped, registry=registry)
    out = []
    try:
        for e in sorted(v.iter_errors(instance), key=lambda e: list(e.absolute_path)):
            out.append({"path": "/" + "/".join(str(p) for p in e.absolute_path), "message": e.message})
    except Exception as e:  # noqa: BLE001 - an unresolvable $ref should not crash the explorer
        out.append({"path": "", "message": f"Schema could not be evaluated: {e}"})
    return out


def _rebase_refs(node):
    if isinstance(node, dict):
        return {k: ("urn:uapi:root" + v if k == "$ref" and isinstance(v, str) and v.startswith("#/") else _rebase_refs(v))
                for k, v in node.items()}
    if isinstance(node, list):
        return [_rebase_refs(v) for v in node]
    return node
