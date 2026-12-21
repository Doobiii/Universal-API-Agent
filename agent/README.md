# uapi: Universal API Agent

Point it at a backend codebase. It works out the API contract (endpoints, params, request/response schemas, auth), keeps it in `.universal-api/` on your machine, and gives you a local explorer for sending requests.

- **Local-first.** No cloud and no telemetry. The only network traffic goes to backends you add as targets, and to spec URLs you give it.
- **Never runs your code.** Python is read with `ast.parse` and JS/TS with Tree-sitter. Nothing is imported or executed.
- **Incremental.** Files are hashed, and only changed files are re-parsed. Syncs are fast after the first.
- **Honest.** Every fact is labelled `declared` (from types, decorators or a spec) or `inferred` (from heuristics), and the UI shows which.

Status: MVP (the P0 requirements in [../PLAN.md](../PLAN.md)).

## Install

```bash
cd agent
python3 -m venv .venv && .venv/bin/pip install -e ".[test]"
```

This needs Python 3.10 or newer. Every dependency ships prebuilt wheels, so no compiler is needed.

The `uapi` command is installed inside `.venv`. Activate it in each new terminal, or you get `command not found: uapi`:

```bash
source /path/to/agent/.venv/bin/activate
```

## Quick start

```bash
cd your-backend
uapi init --target http://localhost:8000   # scan + probe the running app for /openapi.json etc.
uapi list                                   # endpoints, 🔒 = auth required
uapi serve                                  # explorer at http://127.0.0.1:4600
uapi export -f yaml -o openapi.yaml         # OpenAPI 3.1
```

## Try it end to end with the mock server

No backend of your own yet? Use the [mock server](../mock-server/README.md) as the backend and a sample app from `tests/fixtures/` as the code to scan. Run these from the repository root, in two terminals.

**Terminal 1: start the mock server** (a fake backend on http://127.0.0.1:4010; keep it running)

```bash
cd mock-server/node
npm install
node bin/mock-server.js ../shared/bookstore.openapi.yaml
```

**Terminal 2: scan a copy of a sample app, then open the explorer**

```bash
source agent/.venv/bin/activate
cp -R agent/tests/fixtures/fastapi_app ~/uapi-try   # or express_app
cd ~/uapi-try
uapi init --target http://127.0.0.1:4010   # scans the code and imports the mock's spec
uapi list                                  # fastapi_app: 36 endpoints (27 from the code + 10 from the mock; /health is in both)
uapi serve                                 # explorer at http://127.0.0.1:4600
```

Work on a copy: `init` writes a `.universal-api/` folder into the scanned project.

In the explorer, open `GET /books/{bookId}`, enter `42` and send. You should get a 200 with `id: 42` and a passing schema check. The mock's own README lists more requests to try.

If a port is already in use, an earlier server is still running. Find it with `lsof -iTCP:4010 -sTCP:LISTEN` (or `:4600`) and stop it with `kill <PID>`.

## Commands

| Command | What it does |
|---|---|
| `uapi init [--target URL] [--no-probe]` | Creates `.universal-api/` and runs the first scan. With `--target`, it also probes well-known spec paths and imports any spec it finds. |
| `uapi sync [--full] [--refresh]` | Re-parses changed files and prints the diff: endpoints added (`+`), removed (`-`) or changed (`~`). `--full` ignores the cache. `--refresh` re-fetches spec URLs. |
| `uapi import FILE\|URL` | Imports an OpenAPI 3.x or Swagger 2.0 spec (JSON or YAML). A base URL is probed for a spec. |
| `uapi list [--method M] [--tag T] [-s TEXT] [--json]` | Lists endpoints. |
| `uapi export [-f json\|yaml] [-o FILE] [--include-unmounted]` | Exports OpenAPI 3.1, with `x-uapi-provenance` and `x-uapi-source` extensions. |
| `uapi serve [-p 4600] [--no-open] [--no-sync]` | Starts the local explorer. |
| `uapi target add URL [--name N] [--production] [--insecure] [--probe]` | Allows the explorer to send requests to a backend. `target list` and `target remove N` also exist. |
| `uapi doctor` | Checks adapters, the registry and whether targets are reachable. |

## Where facts come from

When the same endpoint is found in several places, each field is merged separately, and the most trusted source wins:

1. **Imported or live spec.** Most trusted, because the framework or a person declared it.
2. **Static types.** Pydantic models, FastAPI signatures and decorators.
3. **Static heuristics.** For example `req.body.x`, `res.status(201).json({...})`, and middleware names such as `requireAuth`.

| Framework | How it's read | Docs |
|---|---|---|
| FastAPI | Python `ast` | [uapi/adapters/fastapi.py](uapi/adapters/fastapi.py) |
| Express (JS/TS) | Tree-sitter | [uapi/adapters/express.py](uapi/adapters/express.py) |
| Anything else | Import its spec, or `uapi init --target` it if the framework serves one: springdoc, Swashbuckle, NestJS swagger, FastAPI | |

## `.universal-api/`

| File | Commit? | |
|---|---|---|
| `config.json` | yes | Targets, excludes, imports, adapters. Never contains secrets. |
| `openapi.json` | yes (default) | The exported contract, rewritten on every sync. |
| `registry.json` | no | Cache: per-file hashes, facts and endpoints. |
| `.gitignore` | yes | Written by `init`. |

## Explorer security

The explorer can send real HTTP requests, so it defends against misuse:

- It binds to `127.0.0.1` only.
- Every request must have a `Host` header of `127.0.0.1:<port>` or `localhost:<port>`. This blocks DNS rebinding.
- API calls need a random per-session token, which is embedded only in the page. The server sends no CORS headers and refuses requests from any other `Origin`.
- POST bodies must be JSON.
- Requests only go to targets on the allow-list.
  - The path must be relative.
  - The final URL must keep the target's origin and base path.
  - `..` segments are rejected.
  - Redirects are not followed.
- Confirmation is required, and enforced on the server:
  - for every `DELETE`;
  - for any request other than GET, HEAD or OPTIONS to a non-local target;
  - for every request to a target marked `--production`.
- Requests time out after 30 s, and response bodies are capped at 2 MB.
- Auth tokens stay in the browser tab's memory and are never written to disk.
- The page has a strict CSP, and the UI renders project data with `textContent`, never `innerHTML`.

## Tests

Run the tests before every commit:

```bash
cd "/Users/user/Desktop/Universal API Agent/agent"
.venv/bin/python -m pytest -q
```

Commit only when it ends with `28 passed`. If anything fails, fix it first.
