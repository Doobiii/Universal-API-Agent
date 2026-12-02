import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadSpec, compileSpec } from '../src/spec.js';
import { MockEngine } from '../src/engine.js';
import { CASES, SPEC_PATH, checkExpectations, toEngineRequest } from './helpers.js';

const compiled = await loadSpec(SPEC_PATH);
const engine = new MockEngine(compiled);

for (const c of CASES) {
  test(`conformance: ${c.name}`, () => {
    const failures = checkExpectations(c.expect, engine.handle(toEngineRequest(c.request)));
    assert.deepEqual(failures, []);
  });
}

test('same request + same seed gives the same body', () => {
  const req = toEngineRequest({ method: 'GET', path: '/books' });
  assert.equal(engine.handle(req).body, engine.handle(req).body);
  const other = new MockEngine(compiled, { seed: 'different' });
  assert.notEqual(other.handle(req).body, engine.handle(req).body);
});

test('different path params give different data', () => {
  const a = JSON.parse(engine.handle(toEngineRequest({ method: 'GET', path: '/books/1' })).body);
  const b = JSON.parse(engine.handle(toEngineRequest({ method: 'GET', path: '/books/2' })).body);
  assert.notEqual(a.title, b.title);
});

test('Prefer dynamic=true varies between requests', () => {
  const req = toEngineRequest({ method: 'GET', path: '/books', headers: { prefer: 'dynamic=true' } });
  const bodies = new Set(Array.from({ length: 5 }, () => engine.handle(req).body));
  assert.ok(bodies.size > 1);
});

test('generated data respects the schema', () => {
  const page = JSON.parse(engine.handle(toEngineRequest({ method: 'GET', path: '/books' })).body);
  assert.ok(page.data.length >= 1 && page.data.length <= 3);
  for (const book of page.data) {
    assert.ok(['fiction', 'non-fiction', 'science', 'history', 'fantasy'].includes(book.genre));
    assert.ok(book.price >= 0 && book.price <= 1000);
    assert.ok(book.title.length >= 1 && book.title.length <= 120);
    assert.match(book.createdAt, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/);
    assert.match(book.author.email, /^[a-z]+\.[a-z]+\d+@example\.com$/);
    assert.equal(new Set(book.tags).size, book.tags.length);
  }
  const user = JSON.parse(engine.handle(toEngineRequest({ method: 'GET', path: '/users/me', headers: { authorization: 'Bearer t' } })).body);
  assert.match(user.id, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
});

test('--no-validate and --no-auth switch checks off', () => {
  const relaxed = new MockEngine(compiled, { validate: false, auth: false });
  const res = relaxed.handle(toEngineRequest({ method: 'POST', path: '/books', bodyText: '{oops', headers: { 'content-type': 'application/json' } }));
  assert.equal(res.status, 201);
});

test('CORS headers can be disabled', () => {
  const noCors = new MockEngine(compiled, { corsOrigin: '' });
  const res = noCors.handle(toEngineRequest({ method: 'GET', path: '/health' }));
  assert.equal(res.headers['access-control-allow-origin'], undefined);
});

test('bad specs fail with readable messages', () => {
  assert.throws(() => compileSpec({ swagger: '2.0', paths: {} }), /Swagger 2.0/);
  assert.throws(() => compileSpec({ openapi: '3.0.0' }), /no "paths"/);
  assert.throws(
    () => compileSpec({ openapi: '3.0.0', paths: { '/a': { get: { responses: { 200: { $ref: '#/components/responses/Nope' } } } } } }),
    /unresolvable \$ref/,
  );
  assert.throws(
    () => compileSpec({ openapi: '3.0.0', paths: { '/a': { $ref: 'other.yaml#/paths/a' } } }),
    /external \$ref/,
  );
});

test('OpenAPI 3.0 nullable and exclusiveMinimum (boolean form)', () => {
  const spec = compileSpec({
    openapi: '3.0.3',
    paths: {
      '/items': {
        post: {
          requestBody: {
            content: {
              'application/json': {
                schema: {
                  type: 'object',
                  properties: {
                    note: { type: 'string', nullable: true },
                    qty: { type: 'integer', minimum: 0, exclusiveMinimum: true },
                  },
                },
              },
            },
          },
          responses: { 200: { description: 'ok' } },
        },
      },
    },
  });
  const e = new MockEngine(spec);
  const send = (body) => e.handle(toEngineRequest({ method: 'POST', path: '/items', body }));
  assert.equal(send({ note: null, qty: 1 }).status, 200);
  const bad = JSON.parse(send({ qty: 0 }).body);
  assert.equal(bad.details[0].message, 'must be > 0');
});

test('optional query params typed as anyOf [integer, null] are coerced', () => {
  const spec = compileSpec({
    openapi: '3.1.0',
    paths: {
      '/q': {
        get: {
          parameters: [{ name: 'n', in: 'query', schema: { anyOf: [{ type: 'integer' }, { type: 'null' }] } }],
          responses: { 200: { description: 'ok' } },
        },
      },
    },
  });
  const e = new MockEngine(spec);
  assert.equal(e.handle(toEngineRequest({ method: 'GET', path: '/q', query: [['n', '5']] })).status, 200);
  assert.equal(e.handle(toEngineRequest({ method: 'GET', path: '/q', query: [['n', 'x']] })).status, 400);
});
