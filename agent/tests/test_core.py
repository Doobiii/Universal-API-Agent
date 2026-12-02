"""Core tests: walker, model, importer, export, incremental sync, execution safety,
response validation and explorer-server security. Framework adapters have their
own test files."""

from __future__ import annotations

import json
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from uapi import adapters as adapter_registry
from uapi import model
from uapi.adapters.base import ResolveResult
from uapi.config import add_target, init_project, load_config, save_config
from uapi.execute import Outgoing, RequestRejected, build_url, needs_confirmation, send, validate_response
from uapi.export import to_openapi
from uapi.importer import parse_spec_text, schema_30_to_31, spec_to_endpoints
from uapi.store import load_registry, project_dir
from uapi.sync import sync
from uapi.walker import walk

BOOKSTORE = Path(__file__).resolve().parents[2] / "mock-server" / "shared" / "bookstore.openapi.yaml"


# ---------------------------------------------------------------- walker

def test_walker_skips_deps_ignored_generated_and_symlinks(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.js").write_text("x")
    (tmp_path / "src" / "app.min.js").write_text("x")
    (tmp_path / "src" / "types.d.ts").write_text("x")
    (tmp_path / "node_modules" / "express").mkdir(parents=True)
    (tmp_path / "node_modules" / "express" / "index.js").write_text("x")
    (tmp_path / "gen").mkdir()
    (tmp_path / "gen" / "a.py").write_text("x")
    (tmp_path / "keep.py").write_text("x")
    (tmp_path / "README.md").write_text("x")
    (tmp_path / ".gitignore").write_text("gen/\n*.secret.py\n")
    (tmp_path / "x.secret.py").write_text("x")
    (tmp_path / "package.json").write_text("{}")
    (tmp_path / "link.py").symlink_to(tmp_path / "keep.py")
    (tmp_path / "loop").symlink_to(tmp_path)
    files = walk(tmp_path, exclude=["skipme/*"])
    assert set(files) == {"src/app.js", "keep.py", "package.json"}


def test_walker_nested_gitignore_and_negation(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / ".gitignore").write_text("*.py\n!keep.py\n")
    (tmp_path / "pkg" / "drop.py").write_text("x")
    (tmp_path / "pkg" / "keep.py").write_text("x")
    (tmp_path / "top.py").write_text("x")
    assert set(walk(tmp_path)) == {"pkg/keep.py", "top.py"}


# ---------------------------------------------------------------- model

def test_join_paths_and_keys():
    assert model.join_paths("/api", "/users/", "/{id}") == "/api/users/{id}"
    assert model.join_paths("", "/") == "/"
    assert model.join_paths("/api", "items/") == "/api/items/"
    assert model.path_key("/Users/{userId}/") == model.path_key("/users/{id}")


def test_merge_prefers_spec_and_keeps_static_extras():
    spec = model.new_endpoint("GET", "/users/{id}", source={"adapter": "openapi", "location": "x"})
    spec["parameters"] = [{"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}, "provenance": "declared"}]
    spec["responses"] = {"200": {"description": "ok", "provenance": "declared"}}
    static = model.new_endpoint("GET", "/users/{userId}", source={"adapter": "express", "file": "a.js", "line": 3})
    static["parameters"] = [
        {"name": "userId", "in": "path", "required": True, "schema": {"type": "string"}, "provenance": "inferred"},
        {"name": "q", "in": "query", "required": False, "schema": {"type": "string"}, "provenance": "inferred"},
    ]
    static["responses"] = {"200": {"schema": {"type": "object"}, "provenance": "inferred"},
                           "404": {"schema": {"type": "object"}, "provenance": "inferred"}}
    static["summary"] = "Get user"
    [merged] = model.combine([[spec], [static]])
    assert merged["path"] == "/users/{id}"
    names = {(p["in"], p["name"]): p for p in merged["parameters"]}
    assert set(names) == {("path", "id"), ("query", "q")}
    assert names[("path", "id")]["schema"] == {"type": "integer"}
    # The spec documented 200 without a schema; the gap is filled from static
    # analysis and labelled with *its* provenance, so validation stays cautious.
    assert merged["responses"]["200"]["schema"] == {"type": "object"}
    assert merged["responses"]["200"]["provenance"] == "inferred"
    assert merged["responses"]["200"]["description"] == "ok"
    assert "404" in merged["responses"]
    assert merged["summary"] == "Get user"
    assert len(merged["sources"]) == 2


def test_duplicate_static_route_is_flagged_shadowed():
    a = model.new_endpoint("GET", "/x", source={"adapter": "express", "file": "a.js", "line": 1})
    b = model.new_endpoint("GET", "/x/", source={"adapter": "express", "file": "b.js", "line": 9})
    [ep] = model.combine([[a, b]])
    assert ep["source"]["file"] == "a.js"
    assert any("shadowed" in w for w in ep["warnings"])


def test_diff_ignores_source_line_moves():
    a = model.new_endpoint("GET", "/x", source={"adapter": "express", "file": "a.js", "line": 1})
    b = json.loads(json.dumps(a))
    b["source"]["line"] = 40
    b["sources"] = [b["source"]]
    c = model.new_endpoint("POST", "/y")
    d = model.diff_endpoints([a], [b, c])
    assert d == {"added": ["POST /y"], "removed": [], "changed": []}
    b["summary"] = "now documented"
    assert model.diff_endpoints([a], [b])["changed"] == ["GET /x"]


# ---------------------------------------------------------------- importer / export

def test_openapi30_nullable_conversion_is_schema_aware():
    s = schema_30_to_31({"type": "object", "properties": {
        "nullable": {"type": "string"},
        "name": {"type": "string", "nullable": True, "example": "a"},
        "ref": {"allOf": [{"$ref": "#/components/schemas/X"}], "nullable": True},
    }})
    assert s["properties"]["nullable"] == {"type": "string"}
    assert s["properties"]["name"] == {"type": ["string", "null"], "examples": ["a"]}
    assert s["properties"]["ref"]["anyOf"][1] == {"type": "null"}


def test_swagger2_import():
    sw = {
        "swagger": "2.0", "info": {"title": "t", "version": "1"}, "host": "api.example.com", "basePath": "/v1",
        "securityDefinitions": {"key": {"type": "apiKey", "name": "X-Key", "in": "header"}},
        "paths": {"/pets/{id}": {
            "parameters": [{"name": "id", "in": "path", "required": True, "type": "integer"}],
            "put": {"security": [{"key": []}],
                    "parameters": [{"name": "body", "in": "body", "required": True, "schema": {"$ref": "#/definitions/Pet"}}],
                    "responses": {"200": {"description": "ok", "schema": {"$ref": "#/definitions/Pet"}}}},
            "post": {"consumes": ["multipart/form-data"],
                     "parameters": [{"name": "file", "in": "formData", "type": "file", "required": True}],
                     "responses": {"201": {"description": "c"}}}}},
        "definitions": {"Pet": {"type": "object", "properties": {"name": {"type": "string"}}}},
    }
    eps, comps, _ = spec_to_endpoints(sw, "sw.json")
    put = next(e for e in eps if e["method"] == "PUT")
    assert put["parameters"][0]["schema"] == {"type": "integer"}
    assert put["requestBody"]["schema"] == {"$ref": "#/components/schemas/Pet"}
    assert put["responses"]["200"]["schema"] == {"$ref": "#/components/schemas/Pet"}
    assert put["auth"] == {"required": True, "schemes": ["key"], "provenance": "declared"}
    post = next(e for e in eps if e["method"] == "POST")
    assert post["requestBody"]["contentType"] == "multipart/form-data"
    assert post["requestBody"]["schema"]["properties"]["file"]["format"] == "binary"
    assert "Pet" in comps["schemas"] and comps["securitySchemes"]["key"]["in"] == "header"


def test_bookstore_roundtrip_export_is_valid_openapi31():
    spec = parse_spec_text(BOOKSTORE.read_text(), "bookstore")
    eps, comps, _ = spec_to_endpoints(spec, "bookstore")
    assert len(eps) == len({e["id"] for e in eps}) >= 10
    doc = to_openapi(eps, comps, title="Bookstore")
    assert doc["openapi"] == "3.1.0"
    op_ids = [op["operationId"] for item in doc["paths"].values() for op in item.values()]
    assert len(op_ids) == len(set(op_ids))
    for item in doc["paths"].values():
        for op in item.values():
            assert op["responses"] and all("description" in r for r in op["responses"].values())


def test_export_synthesizes_security_schemes_and_skips_unmounted():
    a = model.new_endpoint("GET", "/a", auth={"required": True, "schemes": ["bearer"], "provenance": "inferred"})
    b = model.new_endpoint("GET", "/b", mounted=False)
    doc = to_openapi([a, b], {}, title="t")
    assert list(doc["paths"]) == ["/a"]
    assert doc["components"]["securitySchemes"]["bearer"] == {"type": "http", "scheme": "bearer"}
    assert doc["paths"]["/a"]["get"]["security"] == [{"bearer": []}]


# ---------------------------------------------------------------- incremental sync

class FakeAdapter:
    """Line-based toy framework so sync can be tested independently of the real adapters.

    `ROUTE <router> <METHOD> <path>` defines a route; `MOUNT <router> <prefix>` mounts it.
    """
    name = "fake"
    extensions = (".fk",)
    parsed: list[str] = []

    def wants(self, rel, text):
        return "ROUTE" in text or "MOUNT" in text or "BOOM" in text

    def parse_file(self, rel, text):
        FakeAdapter.parsed.append(rel)
        if "BOOM" in text:
            raise SyntaxError("boom")
        facts = {"routes": [], "mounts": []}
        for i, line in enumerate(text.splitlines(), 1):
            parts = line.split()
            if parts[:1] == ["ROUTE"]:
                facts["routes"].append({"router": parts[1], "method": parts[2], "path": parts[3], "line": i})
            elif parts[:1] == ["MOUNT"]:
                facts["mounts"].append({"router": parts[1], "prefix": parts[2]})
        return facts

    def resolve(self, files, ctx):
        prefixes = {m["router"]: m["prefix"] for f in files.values() for m in f["mounts"]}
        eps = []
        for rel, f in files.items():
            for r in f["routes"]:
                path = model.join_paths(prefixes.get(r["router"], ""), r["path"])
                ep = model.new_endpoint(r["method"], path, source={"adapter": "fake", "file": rel, "line": r["line"]},
                                        mounted=r["router"] in prefixes)
                eps.append(ep)
        return ResolveResult(endpoints=eps)


@pytest.fixture
def fake_project(tmp_path, monkeypatch):
    monkeypatch.setattr(adapter_registry, "available", lambda: ["fake"])
    monkeypatch.setattr(adapter_registry, "load", lambda name: FakeAdapter())
    import uapi.walker as w
    monkeypatch.setattr(w, "SOURCE_SUFFIXES", w.SOURCE_SUFFIXES | {".fk"})
    init_project(tmp_path)
    cfg = load_config(tmp_path)
    cfg["adapters"] = ["fake"]
    save_config(tmp_path, cfg)
    (tmp_path / "users.fk").write_text("ROUTE users GET /\nROUTE users POST /\n")
    (tmp_path / "app.fk").write_text("MOUNT users /api/users\n")
    (tmp_path / "other.fk").write_text("nothing here\n")
    FakeAdapter.parsed = []
    return tmp_path


def test_sync_incremental_and_cross_file_remount(fake_project):
    root = fake_project
    rep = sync(root)
    assert sorted(FakeAdapter.parsed) == ["app.fk", "users.fk"]
    assert rep.diff["added"] == ["GET /api/users", "POST /api/users"]

    FakeAdapter.parsed = []
    rep = sync(root)
    assert FakeAdapter.parsed == []
    assert rep.reused == 3 and not any(rep.diff.values())

    # Only app.fk changes, but endpoints defined in users.fk move.
    (root / "app.fk").write_text("MOUNT users /v2/users\n")
    FakeAdapter.parsed = []
    rep = sync(root)
    assert FakeAdapter.parsed == ["app.fk"]
    assert rep.diff == {"added": ["GET /v2/users", "POST /v2/users"],
                        "removed": ["GET /api/users", "POST /api/users"], "changed": []}
    oa = json.loads((project_dir(root) / "openapi.json").read_text())
    assert list(oa["paths"]) == ["/v2/users"]

    (root / "users.fk").unlink()
    rep = sync(root)
    assert rep.removed == 1 and len(rep.diff["removed"]) == 2


def test_sync_parse_error_keeps_previous_facts(fake_project):
    root = fake_project
    sync(root)
    (root / "users.fk").write_text("ROUTE users GET /\nBOOM\n")
    rep = sync(root)
    assert any("users.fk: could not parse" in w and "keeping the previous version" in w for w in rep.warnings)
    assert rep.endpoints == 2 and not any(rep.diff.values())
    (root / "users.fk").write_text("ROUTE users GET /\n")
    rep = sync(root)
    assert rep.diff["removed"] == ["POST /api/users"]


def test_corrupt_registry_and_parser_bump_trigger_rescan(fake_project, monkeypatch):
    root = fake_project
    sync(root)
    (project_dir(root) / "registry.json").write_text("{not json")
    FakeAdapter.parsed = []
    rep = sync(root)
    assert any("unreadable" in n for n in rep.notes)
    assert sorted(FakeAdapter.parsed) == ["app.fk", "users.fk"]
    assert list(project_dir(root).glob("registry.corrupt-*.json"))

    import uapi.store as store
    monkeypatch.setattr(store, "PARSER_VERSION", 999)
    FakeAdapter.parsed = []
    rep = sync(root)
    assert any("Parser upgraded" in n for n in rep.notes)
    assert sorted(FakeAdapter.parsed) == ["app.fk", "users.fk"]


def test_init_writes_gitignore_without_openapi(tmp_path):
    init_project(tmp_path)
    gi = (project_dir(tmp_path) / ".gitignore").read_text()
    assert "registry.json" in gi and "openapi.json" not in gi


def test_sync_merges_imported_spec(tmp_path):
    init_project(tmp_path)
    cfg = load_config(tmp_path)
    cfg["imports"] = [{"location": str(BOOKSTORE)}]
    save_config(tmp_path, cfg)
    rep = sync(tmp_path)
    assert rep.endpoints >= 10
    reg, _ = load_registry(tmp_path)
    assert reg["imports"][0]["hash"]
    assert all(e["source"]["adapter"] == "openapi" for e in reg["endpoints"])


# ---------------------------------------------------------------- execution safety

LOCAL = {"name": "local", "url": "http://localhost:3000/api", "production": False}


@pytest.mark.parametrize("path", ["//evil.com/x", "http://evil.com", "x", "/a/../../b", "/a\\b", "/a b", "/a#frag", ""])
def test_build_url_rejects_escapes(path):
    with pytest.raises(RequestRejected):
        build_url(LOCAL, path, [])


def test_build_url_stays_on_origin():
    assert build_url(LOCAL, "/users/1", [("q", "a b")]) == "http://localhost:3000/api/users/1?q=a+b"
    assert build_url(LOCAL, "/@evil.com", []) == "http://localhost:3000/api/@evil.com"


def test_confirmation_rules():
    assert needs_confirmation(LOCAL, "GET") is None
    assert needs_confirmation(LOCAL, "POST") is None
    assert needs_confirmation(LOCAL, "DELETE")
    remote = {"name": "staging", "url": "https://staging.example.com"}
    assert needs_confirmation(remote, "GET") is None
    assert needs_confirmation(remote, "PATCH")
    assert needs_confirmation({**LOCAL, "production": True}, "GET")
    with pytest.raises(RequestRejected) as e:
        send(Outgoing(LOCAL, "DELETE", "/x", [], {}))
    assert e.value.needs_confirmation


def test_validation_resolves_refs_and_labels_inferred():
    comps = {"schemas": {"User": {"type": "object", "required": ["id"], "properties": {"id": {"type": "integer"},
                                                                                       "best": {"$ref": "#/components/schemas/User"}}}}}
    ep = model.new_endpoint("GET", "/u")
    ep["responses"] = {"200": {"schema": {"$ref": "#/components/schemas/User"}, "provenance": "declared"},
                       "4XX": {"schema": {"type": "object"}, "provenance": "inferred"}}
    ok = validate_response(ep, comps, {"status": 200, "json": {"id": 1, "best": {"id": 2}}})
    assert ok["status"] == "ok"
    bad = validate_response(ep, comps, {"status": 200, "json": {"id": "x", "best": {}}})
    assert bad["status"] == "mismatch" and not bad["maybeFalseAlarm"]
    assert {e["path"] for e in bad["errors"]} == {"/id", "/best"}
    inferred = validate_response(ep, comps, {"status": 404, "json": []})
    assert inferred["status"] == "mismatch" and inferred["matched"] == "4XX" and inferred["maybeFalseAlarm"]
    assert validate_response(ep, comps, {"status": 500, "json": {}})["status"] == "undocumented"


# ---------------------------------------------------------------- explorer server

class _Backend(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "http://evil.example/")
            self.end_headers()
            return
        body = json.dumps({"id": 1, "auth": self.headers.get("Authorization")}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _start(server):
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server


@pytest.fixture
def explorer(tmp_path):
    from uapi.server import ExplorerState, make_handler
    backend = _start(ThreadingHTTPServer(("127.0.0.1", 0), _Backend))
    init_project(tmp_path)
    cfg = load_config(tmp_path)
    add_target(cfg, f"http://127.0.0.1:{backend.server_address[1]}", "local")
    save_config(tmp_path, cfg)
    reg_ep = model.new_endpoint("GET", "/users/{id}")
    reg_ep["responses"] = {"200": {"schema": {"type": "object", "required": ["id"]}, "provenance": "declared"}}
    from uapi.store import empty_registry, save_registry
    reg = empty_registry("t")
    reg["endpoints"] = [reg_ep]
    save_registry(tmp_path, reg)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), None)
    state = ExplorerState(tmp_path, httpd.server_address[1])
    httpd.RequestHandlerClass = make_handler(state)
    _start(httpd)
    yield state
    httpd.shutdown()
    backend.shutdown()


def _req(state, path, *, body=None, headers=None, host=None):
    h = {"Host": host or f"127.0.0.1:{state.port}"}
    h.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h.setdefault("Content-Type", "application/json")
    r = urllib.request.Request(f"http://127.0.0.1:{state.port}{path}", data=data, headers=h,
                               method="POST" if body is not None else "GET")
    try:
        with urllib.request.urlopen(r) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def test_server_security_rules(explorer):
    s = explorer
    status, html = _req(s, "/")
    assert status == 200 and s.token in html
    assert _req(s, "/", host="evil.com")[0] == 403                     # DNS rebinding
    assert _req(s, "/api/state")[0] == 401                             # no token
    tok = {"X-UAPI-Token": s.token}
    assert _req(s, "/api/state", headers={**tok, "Origin": "http://evil.com"})[0] == 403
    assert _req(s, "/api/state", headers=tok)[0] == 200
    assert _req(s, "/api/send", body={}, headers={**tok, "Content-Type": "text/plain"})[0] == 415
    status, body = _req(s, "/api/send", body={"target": "other", "method": "GET", "path": "/x"}, headers=tok)
    assert status == 400 and "allow-list" in body


def test_server_send_validates_and_does_not_follow_redirects(explorer):
    tok = {"X-UAPI-Token": explorer.token}
    status, body = _req(explorer, "/api/send", headers=tok, body={
        "target": "local", "method": "GET", "path": "/users/1", "endpointId": "GET /users/{id}",
        "headers": {"Authorization": "Bearer abc"}})
    data = json.loads(body)
    assert status == 200 and data["status"] == 200
    assert data["json"]["auth"] == "Bearer abc"
    assert data["validation"]["status"] == "ok"
    data = json.loads(_req(explorer, "/api/send", headers=tok, body={"target": "local", "method": "GET", "path": "/redirect"})[1])
    assert data["status"] == 302 and data["redirect"] == "http://evil.example/"
    # Secrets never reach disk.
    for f in project_dir(explorer.root).iterdir():
        assert "Bearer abc" not in f.read_text(errors="replace")
