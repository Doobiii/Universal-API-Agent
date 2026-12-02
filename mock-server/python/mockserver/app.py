"""FastAPI adapter around MockEngine, plus spec hot-reload."""

import asyncio
import contextlib
import os
import sys
import time
from datetime import datetime
from urllib.parse import parse_qsl

from fastapi import FastAPI, Request, Response

from .engine import MockEngine, MockRequest
from .schema import SpecError
from .spec import is_url, load_spec

ALL_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD", "TRACE"]
MAX_BODY = 10 * 1024 * 1024


class EngineHolder:
    """Keeps the current engine so hot reload can swap it without restarting."""

    def __init__(self, source: str, engine_options: dict):
        self.source = source
        self.engine_options = engine_options
        self.engine = MockEngine(load_spec(source), **engine_options)

    def reload(self):
        self.engine = MockEngine(load_spec(self.source), **self.engine_options)
        return self.engine


def _log(method, path, status, source, ms):
    stamp = datetime.now().strftime("%H:%M:%S")
    print(f"{stamp} {method:<6} {path} → {status} {source or ''} {ms:.1f}ms", flush=True)


def create_app(holder: EngineHolder, *, delay_ms: float = 0, watch: bool = True, quiet: bool = False) -> FastAPI:
    @contextlib.asynccontextmanager
    async def lifespan(_app):
        task = None
        if watch and not is_url(holder.source):
            task = asyncio.create_task(_watch_spec(holder))
        yield
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    # FastAPI's own docs/openapi routes are disabled so they can't shadow mocked paths.
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.holder = holder

    @app.api_route("/{full_path:path}", methods=ALL_METHODS)
    async def mock(request: Request):
        started = time.perf_counter()
        raw_path = request.scope.get("raw_path")
        path = raw_path.decode("latin-1") if raw_path else request.url.path
        query_string = request.scope.get("query_string", b"").decode("latin-1")
        body = await request.body()
        if len(body) > MAX_BODY:
            return Response(status_code=413, content=b'{"error":"Request body too large","details":[]}',
                            headers={"content-type": "application/json", "x-mock-error": "true"})
        headers = {}
        for key, value in request.headers.items():
            key = key.lower()
            headers[key] = f"{headers[key]}, {value}" if key in headers else value
        result = holder.engine.handle(MockRequest(
            method=request.method,
            path=path,
            query=parse_qsl(query_string, keep_blank_values=True),
            headers=headers,
            body=body or None,
        ))
        if delay_ms > 0:
            await asyncio.sleep(delay_ms / 1000)
        content = b"" if result.body is None or request.method == "HEAD" else result.body.encode("utf-8")
        response = Response(content=content, status_code=result.status, headers=result.headers)
        if not quiet:
            _log(request.method, path + (f"?{query_string}" if query_string else ""), result.status,
                 result.headers.get("x-mock-response"), (time.perf_counter() - started) * 1000)
        return response

    return app


async def _watch_spec(holder: EngineHolder, interval: float = 0.5):
    path = holder.source
    last = _mtime(path)
    while True:
        await asyncio.sleep(interval)
        current = _mtime(path)
        if current == last:
            continue
        last = current
        try:
            engine = holder.reload()
            print(f"↻ Spec reloaded — {len(engine.routes)} routes", flush=True)
        except (SpecError, OSError) as err:
            print(f"✗ Spec reload failed, still serving the previous version:\n  {err}", file=sys.stderr, flush=True)


def _mtime(path):
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return None
