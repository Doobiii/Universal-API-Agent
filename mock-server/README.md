# Mock server

Give it an OpenAPI 3 spec and it serves realistic fake responses. Frontend work can start before the backend exists.

It ships in two implementations with identical behaviour:

| | Stack | Run |
|---|---|---|
| [node/](node/) | Node.js ≥ 20 + Express 5 | `node node/bin/mock-server.js spec.yaml` |
| [python/](python/) | Python ≥ 3.10 + FastAPI | `python -m mockserver spec.yaml` |

Same spec + same seed gives **byte-identical responses** from both. [scripts/parity.mjs](scripts/parity.mjs) checks this.

## Quick start

```bash
# Node
cd node && npm install
node bin/mock-server.js ../shared/bookstore.openapi.yaml          # → http://127.0.0.1:4010

# Python
cd python && python3 -m venv .venv && .venv/bin/pip install -e ".[test]"
.venv/bin/python -m mockserver ../shared/bookstore.openapi.yaml   # → http://127.0.0.1:4010
```

The spec can also be a URL, e.g. a running FastAPI app's `http://localhost:8000/openapi.json`.

```bash
curl localhost:4010/books/42                                   # generated Book, id echoed as 42
curl -H 'Prefer: code=404' localhost:4010/books/42              # documented 404 example
curl -X POST localhost:4010/books -H 'authorization: Bearer x' \
     -H 'content-type: application/json' -d '{"title":""}'      # 422 with field-level errors
```

## What it does

**Responses**
1. Picks the lowest documented 2xx status. If there is none, it falls back to `2XX`, then `default`, then the first documented status.
2. Uses the body in this order:
   - a named example, when one is requested
   - `example`
   - the first entry of `examples`
   - data generated from the `schema`
3. Generated data is **deterministic**: seeded from `seed | METHOD path | status`.
   - Reloading the page gives the same data.
   - `/books/1` and `/books/2` give different data.
4. Data looks realistic. It is based on `format` (email, uuid, date-time, uri, ipv4…) and property names (`name`, `email`, `phone`, `price`, `createdAt`, `avatarUrl`, `city`…).
5. It respects `enum`, `const`, `min/max`, `minLength/maxLength`, `minItems/maxItems`, `uniqueItems`, `multipleOf`, `allOf`/`oneOf`/`anyOf`, `nullable` and `additionalProperties`.
6. `writeOnly` fields such as `password` are never returned.
7. Recursive schemas (trees) stop cleanly.
8. The response stays consistent with the request:
   - Path params are echoed (`GET /books/42` returns `id: 42`).
   - On POST/PUT/PATCH, fields you sent are echoed back.
9. Response headers declared in the spec are generated too (e.g. `Location`).

**Requests**
- Path, query, header and cookie params are type-coerced and validated. Array params support `explode: false`.
- JSON and form bodies are validated. `readOnly` fields are not required in requests.
- Errors return `422` if the operation documents a 422 response, otherwise `400`. Field-level details are included.
- Malformed JSON returns `400`. A wrong `Content-Type` returns `415`.
- Security requirements are enforced with any non-empty credential: Bearer, Basic, API key (header/query/cookie), OAuth2/OIDC as Bearer. Alternatives (OR) and combined schemes (AND) work as specified.

**Routing**
- Literal path segments beat parameters, so `/users/me` matches before `/users/{id}`.
- Literal text around params works (`/reports/{id}.csv`).
- The `servers[0]` base path is accepted too: `/api/v1/books` = `/books`.
- Unknown path returns `404`. A known path with the wrong method returns `405` with an `Allow` header.
- `HEAD` falls back to `GET`.
- CORS preflight is answered, and CORS headers go on every response.

**Errors from the mock itself** (routing, validation, auth, bad `Prefer`) have the shape `{"error", "details": [{location, path, message}]}` and the header `X-Mock-Error: true`. They are never confused with your API's real error bodies. To get the spec's documented error shape, ask for it with `Prefer: code=…`.

Every response carries `X-Mock-Response`: `generated`, `example`, `example:<name>`, `empty` or `mock-error`.

## Per-request control

| Header | Query equivalent | Effect |
|---|---|---|
| `Prefer: code=404` | `?__code=404` | Return that documented status (`4XX`/`default` also match) |
| `Prefer: example=notFound` | `?__example=notFound` | Return a named example |
| `Prefer: dynamic=true` | `?__dynamic=true` | Random data for this request |

Combine them: `Prefer: code=404, example=deleted`.

## Options

| Flag | Default | |
|---|---|---|
| `-p, --port` | `4010` | |
| `--host` | `127.0.0.1` | Use `0.0.0.0` to expose on your network |
| `--seed` | `mock` | Different seed → different (but still stable) data |
| `--dynamic` | off | Random data on every request |
| `--delay <ms>` | `0` | Simulate latency |
| `--cors-origin` / `--no-cors` | `*` | |
| `--no-validate` | | Accept any request |
| `--no-auth` | | Ignore security requirements |
| `--no-watch` | | By default the spec file is watched and reloaded on save. A broken edit keeps the previous version running. |
| `-q, --quiet` | | No request log |

Admin endpoints: `GET /__mock/health`, `/__mock/routes`, `/__mock/spec`.

## Layout

```
shared/
  bookstore.openapi.yaml   example spec covering the tricky cases
  cases.json               35 conformance cases run by BOTH test suites
node/    src/{prng,data,schema,generate,validate,spec,engine,server,cli}.js
python/  mockserver/{prng,data,schema,generate,validate,spec,engine,app,cli}.py
scripts/parity.mjs         sends every case + every operation × status through both engines
```

`engine` is framework-independent: it takes `{method, path, query, headers, body}` and returns `{status, headers, body}`. Express and FastAPI are thin adapters around it, so the same core can later run inside the uapi explorer.

## Tests

```bash
cd node && npm test                                    # 47 tests
cd python && .venv/bin/python -m pytest -q             # 48 tests
node scripts/parity.mjs [spec]                         # Node vs Python, response by response
```

When changing generation or validation, change both implementations and run the parity script. The order of random draws is part of the contract.

## Known limitations

- `pattern` is validated on requests but **not** used to generate data. A `^[0-9]{4}$` field gets ordinary words.
- `discriminator` is not used to pick a `oneOf` branch; the first non-null branch is used.
- `not`, `if/then/else`, `dependentSchemas`, `patternProperties` are ignored.
- Multipart bodies are accepted but not validated. Uploaded files are not inspected.
- Swagger 2.0 must be converted to OpenAPI 3 first. External `$ref`s (other files/URLs) are not resolved.
- Stateless: `POST` then `GET` won't return what you created. A stateful CRUD mode is a possible next step.
- String length counts UTF-16 units in Node and code points in Python, so the two can differ for emoji in `minLength`/`maxLength` checks.
