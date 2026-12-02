import json
import re

import pytest

from mockserver import MockEngine, compile_spec, load_spec
from mockserver.engine import MockRequest
from mockserver.schema import SpecError

from .helpers import CASES, SPEC_PATH, check_expectations, request_parts

COMPILED = load_spec(str(SPEC_PATH))
ENGINE = MockEngine(COMPILED)


def run(engine, method, path, query=(), headers=None, body=None):
    return engine.handle(MockRequest(method=method, path=path, query=list(query), headers=headers or {}, body=body))


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_conformance(case):
    method, path, query, headers, body = request_parts(case["request"])
    result = run(ENGINE, method, path, query, headers, body)
    assert check_expectations(case["expect"], result.status, result.headers, result.body) == []


def test_same_seed_same_body():
    a = run(ENGINE, "GET", "/books").body
    assert a == run(ENGINE, "GET", "/books").body
    assert a != run(MockEngine(COMPILED, seed="different"), "GET", "/books").body


def test_different_path_params_give_different_data():
    a = json.loads(run(ENGINE, "GET", "/books/1").body)
    b = json.loads(run(ENGINE, "GET", "/books/2").body)
    assert a["title"] != b["title"]


def test_prefer_dynamic_varies():
    bodies = {run(ENGINE, "GET", "/books", headers={"prefer": "dynamic=true"}).body for _ in range(5)}
    assert len(bodies) > 1


def test_generated_data_respects_schema():
    page = json.loads(run(ENGINE, "GET", "/books").body)
    assert 1 <= len(page["data"]) <= 3
    for book in page["data"]:
        assert book["genre"] in {"fiction", "non-fiction", "science", "history", "fantasy"}
        assert 0 <= book["price"] <= 1000
        assert 1 <= len(book["title"]) <= 120
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", book["createdAt"])
        assert re.fullmatch(r"[a-z]+\.[a-z]+\d+@example\.com", book["author"]["email"])
        assert len(set(book["tags"])) == len(book["tags"])
    user = json.loads(run(ENGINE, "GET", "/users/me", headers={"authorization": "Bearer t"}).body)
    assert re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", user["id"])


def test_checks_can_be_switched_off():
    relaxed = MockEngine(COMPILED, validate=False, auth=False)
    result = run(relaxed, "POST", "/books", headers={"content-type": "application/json"}, body=b"{oops")
    assert result.status == 201


def test_cors_can_be_disabled():
    result = run(MockEngine(COMPILED, cors_origin=""), "GET", "/health")
    assert "access-control-allow-origin" not in result.headers


def test_unknown_option_is_rejected():
    with pytest.raises(TypeError):
        MockEngine(COMPILED, corsOrigin="*")


def test_bad_specs_fail_with_readable_messages():
    with pytest.raises(SpecError, match="Swagger 2.0"):
        compile_spec({"swagger": "2.0", "paths": {}})
    with pytest.raises(SpecError, match='no "paths"'):
        compile_spec({"openapi": "3.0.0"})
    with pytest.raises(SpecError, match=r"unresolvable \$ref"):
        compile_spec({"openapi": "3.0.0", "paths": {"/a": {"get": {"responses": {"200": {"$ref": "#/components/responses/Nope"}}}}}})
    with pytest.raises(SpecError, match=r"external \$ref"):
        compile_spec({"openapi": "3.0.0", "paths": {"/a": {"$ref": "other.yaml#/paths/a"}}})


def test_openapi_30_nullable_and_boolean_exclusive_minimum():
    spec = compile_spec({
        "openapi": "3.0.3",
        "paths": {"/items": {"post": {
            "requestBody": {"content": {"application/json": {"schema": {
                "type": "object",
                "properties": {
                    "note": {"type": "string", "nullable": True},
                    "qty": {"type": "integer", "minimum": 0, "exclusiveMinimum": True},
                },
            }}}},
            "responses": {"200": {"description": "ok"}},
        }}},
    })
    engine = MockEngine(spec)
    send = lambda payload: run(engine, "POST", "/items", headers={"content-type": "application/json"}, body=json.dumps(payload).encode())  # noqa: E731
    assert send({"note": None, "qty": 1}).status == 200
    assert json.loads(send({"qty": 0}).body)["details"][0]["message"] == "must be > 0"


def test_optional_query_anyof_integer_null_is_coerced():
    spec = compile_spec({
        "openapi": "3.1.0",
        "paths": {"/q": {"get": {
            "parameters": [{"name": "n", "in": "query", "schema": {"anyOf": [{"type": "integer"}, {"type": "null"}]}}],
            "responses": {"200": {"description": "ok"}},
        }}},
    })
    engine = MockEngine(spec)
    assert run(engine, "GET", "/q", query=[("n", "5")]).status == 200
    assert run(engine, "GET", "/q", query=[("n", "x")]).status == 400


def test_yaml_dates_and_yes_no_stay_strings():
    from mockserver.spec import parse_spec_text

    doc = parse_spec_text("a: 2024-01-01\nb: yes\nc: true\n200: x\n")
    assert doc == {"a": "2024-01-01", "b": "yes", "c": True, "200": "x"}
