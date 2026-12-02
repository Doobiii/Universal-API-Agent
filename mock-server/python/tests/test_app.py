import shutil
import time

from fastapi.testclient import TestClient

from mockserver.app import EngineHolder, create_app

from .helpers import SPEC_PATH


def make_client(source=str(SPEC_PATH), **kwargs):
    holder = EngineHolder(source, {})
    return TestClient(create_app(holder, quiet=True, **kwargs)), holder


def test_fastapi_server_serves_mocks_over_http():
    client, _ = make_client(watch=False)
    with client:
        ok = client.get("/api/v1/books/9")
        assert ok.status_code == 200
        assert ok.headers["access-control-allow-origin"] == "*"
        assert ok.json()["id"] == 9

        created = client.post(
            "/books",
            headers={"authorization": "Bearer x"},
            json={"title": "Dune", "authorId": 1, "genre": "fiction", "price": 10},
        )
        assert created.status_code == 201
        assert created.headers.get("location")

        deleted = client.delete("/books/1", headers={"authorization": "Bearer x"})
        assert deleted.status_code == 204
        assert deleted.content == b""

        # FastAPI's own /docs and /openapi.json must not shadow the mocked API.
        assert client.get("/openapi.json").status_code == 404
        assert client.get("/__mock/health").json()["title"] == "Bookstore API"


def test_spec_changes_are_picked_up_without_restarting(tmp_path):
    spec = tmp_path / "spec.yaml"
    shutil.copy(SPEC_PATH, spec)
    client, holder = make_client(str(spec), watch=True)
    with client:
        assert client.get("/health").status_code == 200
        time.sleep(0.05)
        spec.write_text(spec.read_text(encoding="utf-8").replace("  /health:", "  /status:"), encoding="utf-8")
        deadline = time.time() + 5
        while time.time() < deadline and client.get("/status").status_code != 200:
            time.sleep(0.2)
        assert client.get("/status").status_code == 200
        assert client.get("/health").status_code == 404
