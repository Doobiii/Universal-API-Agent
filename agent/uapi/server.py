"""Local explorer server (FR-13, FR-14; security rules from PLAN.md §8).

* binds to 127.0.0.1 only;
* rejects any request whose Host header is not 127.0.0.1:<port> or
  localhost:<port> (DNS rebinding);
* every /api call must carry the per-session random token in
  X-UAPI-Token; the token is injected into the HTML page only (CSRF);
* POST bodies must be application/json; no CORS headers are ever sent and a
  foreign Origin is refused;
* secrets (auth tokens typed into the UI) live only in the browser tab's
  memory and pass through this process; they are never written to disk.
"""

from __future__ import annotations

import hmac
import json
import mimetypes
import secrets
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .config import add_target, load_config, save_config
from .examples import example_for
from .execute import Outgoing, RequestRejected, send, validate_response
from .store import LockError, load_registry
from .sync import sync

MAX_REQUEST_BYTES = 5_000_000
_UI_DIR = Path(__file__).parent / "ui"
_UI_FILES = {"/": "index.html", "/static/app.js": "app.js", "/static/style.css": "style.css"}
_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


class ExplorerState:
    def __init__(self, root: Path, port: int):
        self.root = root
        self.port = port
        self.token = secrets.token_urlsafe(32)
        self._lock = threading.Lock()

    def allowed_hosts(self) -> set[str]:
        return {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}

    def snapshot(self) -> dict:
        reg, notes = load_registry(self.root)
        cfg = load_config(self.root)
        return {
            "project": reg.get("project", {}),
            "lastSyncAt": reg.get("lastSyncAt"),
            "endpoints": reg.get("endpoints", []),
            "components": reg.get("components", {}),
            "warnings": [*notes, *reg.get("warnings", [])],
            "unsupported": reg.get("unsupported", []),
            "detectedPort": reg.get("detectedPort"),
            "targets": cfg.get("targets", []),
            "imports": [{"source": i.get("source"), "fetchedAt": i.get("fetchedAt")} for i in reg.get("imports", [])],
        }


def make_handler(state: ExplorerState):
    class Handler(BaseHTTPRequestHandler):
        server_version = "uapi"
        sys_version = ""

        def log_message(self, fmt, *args):  # quiet by default
            pass

        # -- plumbing -----------------------------------------------------
        def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, status: int, data):
            self._send(status, json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8")

        def _error(self, status: int, message: str, **extra):
            self._json(status, {"error": message, **extra})

        def _guard(self, api: bool) -> bool:
            host = (self.headers.get("Host") or "").lower()
            if host not in state.allowed_hosts():
                self._error(HTTPStatus.FORBIDDEN, "Unexpected Host header")
                return False
            origin = self.headers.get("Origin")
            if origin and origin.lower() not in {f"http://{h}" for h in state.allowed_hosts()}:
                self._error(HTTPStatus.FORBIDDEN, "Cross-origin requests are not allowed")
                return False
            if api:
                tok = self.headers.get("X-UAPI-Token", "")
                if not hmac.compare_digest(tok.encode(), state.token.encode()):
                    self._error(HTTPStatus.UNAUTHORIZED, "Missing or invalid session token")
                    return False
            return True

        def _read_json(self):
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                self._error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Content-Type must be application/json")
                return None
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if n < 0 or n > MAX_REQUEST_BYTES:
                self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Request too large")
                return None
            try:
                data = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                self._error(HTTPStatus.BAD_REQUEST, "Invalid JSON")
                return None
            if not isinstance(data, dict):
                self._error(HTTPStatus.BAD_REQUEST, "Expected a JSON object")
                return None
            return data

        # -- routes ---------------------------------------------------------
        def do_GET(self):
            url = urlsplit(self.path)
            if url.path in _UI_FILES:
                if not self._guard(api=False):
                    return
                return self._ui(url.path)
            if not url.path.startswith("/api/"):
                if not self._guard(api=False):
                    return
                return self._error(HTTPStatus.NOT_FOUND, "Not found")
            if not self._guard(api=True):
                return
            if url.path == "/api/state":
                return self._json(200, state.snapshot())
            if url.path == "/api/example":
                q = parse_qs(url.query)
                return self._example(q.get("id", [""])[0])
            return self._error(HTTPStatus.NOT_FOUND, "Not found")

        do_HEAD = do_GET

        def do_POST(self):
            url = urlsplit(self.path)
            if not self._guard(api=True):
                return
            data = self._read_json()
            if data is None:
                return
            if url.path == "/api/sync":
                return self._sync()
            if url.path == "/api/send":
                return self._send_request(data)
            if url.path == "/api/targets":
                return self._add_target(data)
            return self._error(HTTPStatus.NOT_FOUND, "Not found")

        def do_PUT(self):
            self._guard(api=False) and self._error(HTTPStatus.METHOD_NOT_ALLOWED, "Method not allowed")

        do_DELETE = do_PATCH = do_OPTIONS = do_PUT

        def _ui(self, path: str):
            name = _UI_FILES[path]
            body = (_UI_DIR / name).read_bytes()
            if name == "index.html":
                body = body.replace(b"__UAPI_TOKEN__", state.token.encode())
            ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype.endswith("javascript"):
                ctype += "; charset=utf-8"
            self._send(200, body, ctype, {"Content-Security-Policy": _CSP})

        def _example(self, endpoint_id: str):
            snap = state.snapshot()
            ep = next((e for e in snap["endpoints"] if e["id"] == endpoint_id), None)
            if ep is None:
                return self._error(HTTPStatus.NOT_FOUND, "Unknown endpoint")
            rb = ep.get("requestBody") or {}
            value = example_for(rb.get("schema"), snap["components"]) if rb else None
            return self._json(200, {"example": value})

        def _sync(self):
            try:
                with state._lock:
                    rep = sync(state.root)
            except LockError as e:
                return self._error(HTTPStatus.CONFLICT, str(e))
            return self._json(200, {"report": rep.__dict__, "state": state.snapshot()})

        def _add_target(self, data: dict):
            try:
                cfg = load_config(state.root)
                t = add_target(cfg, str(data.get("url", "")), data.get("name") or None,
                               production=bool(data.get("production")), insecure_tls=bool(data.get("insecureTls")))
                save_config(state.root, cfg)
            except ValueError as e:
                return self._error(HTTPStatus.BAD_REQUEST, str(e))
            return self._json(200, {"target": t, "targets": cfg["targets"]})

        def _send_request(self, data: dict):
            cfg = load_config(state.root)
            target = next((t for t in cfg.get("targets", []) if t.get("name") == data.get("target")), None)
            if target is None:
                return self._error(HTTPStatus.BAD_REQUEST, "Unknown target. Add it first (it must be on the allow-list).")
            headers = data.get("headers") or {}
            query = data.get("query") or []
            if not isinstance(headers, dict) or not isinstance(query, list):
                return self._error(HTTPStatus.BAD_REQUEST, "headers must be an object and query a list of [name, value]")
            body = data.get("body")
            if body is not None and not isinstance(body, str):
                return self._error(HTTPStatus.BAD_REQUEST, "body must be a string")
            try:
                out = Outgoing(target=target, method=str(data.get("method", "GET")).upper(),
                               path=str(data.get("path", "")),
                               query=[(str(k), str(v)) for k, v in query],
                               headers={str(k): str(v) for k, v in headers.items()}, body=body)
                view = send(out, confirmed=bool(data.get("confirmed")))
            except RequestRejected as e:
                return self._error(HTTPStatus.CONFLICT if e.needs_confirmation else HTTPStatus.BAD_REQUEST,
                                   str(e), needsConfirmation=e.needs_confirmation)
            except (TypeError, ValueError) as e:
                return self._error(HTTPStatus.BAD_REQUEST, f"Bad request: {e}")
            if "status" in view and data.get("endpointId"):
                snap = state.snapshot()
                ep = next((e for e in snap["endpoints"] if e["id"] == data["endpointId"]), None)
                if ep:
                    view["validation"] = validate_response(ep, snap["components"], view)
            return self._json(200, view)

    return Handler


def serve(root: Path, *, port: int = 4600, open_browser: bool = True) -> None:
    httpd = None
    for p in range(port, port + 20):
        try:
            state = ExplorerState(root, p)
            httpd = ThreadingHTTPServer(("127.0.0.1", p), make_handler(state))
            break
        except OSError:
            continue
    if httpd is None:
        raise SystemExit(f"No free port in {port}-{port + 19}")
    httpd.daemon_threads = True
    url = f"http://127.0.0.1:{state.port}/"
    print(f"uapi explorer running at {url}  (Ctrl+C to stop)")
    if open_browser:
        import webbrowser
        threading.Timer(0.3, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        httpd.server_close()
