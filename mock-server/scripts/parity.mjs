#!/usr/bin/env node
// Cross-implementation check: every request is sent through the Node engine and
// the Python engine, and status, headers and (parsed) bodies must be identical.
//
// Usage: node scripts/parity.mjs [spec] [--python path/to/python]
// Default spec: shared/bookstore.openapi.yaml. Default python: python/.venv/bin/python.

import { spawnSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { MockEngine, loadSpec } from '../node/src/index.js';

const ROOT = fileURLToPath(new URL('..', import.meta.url));
const args = process.argv.slice(2);
const pyFlag = args.indexOf('--python');
const python = pyFlag >= 0 ? args.splice(pyFlag, 2)[1] : path.join(ROOT, 'python/.venv/bin/python');
const specPath = path.resolve(args[0] || path.join(ROOT, 'shared/bookstore.openapi.yaml'));

const compiled = await loadSpec(specPath);
const engine = new MockEngine(compiled);

// 1. The shared conformance cases.
const requests = JSON.parse(readFileSync(path.join(ROOT, 'shared/cases.json'), 'utf8')).cases.map(({ request }) => {
  const headers = { ...(request.headers || {}) };
  let bodyText = request.bodyText;
  if (bodyText === undefined && request.body !== undefined) {
    bodyText = JSON.stringify(request.body);
    headers['content-type'] ??= 'application/json';
  }
  return { method: request.method, path: request.path, query: request.query || [], headers, bodyText };
});

// 2. Every operation in the spec, with credentials, for several path-parameter values
//    and every documented status code — this exercises the generator broadly.
for (const route of engine.routes) {
  for (const value of ['1', '27', 'abc-9']) {
    const concrete = route.template.replace(/\{[^}]+\}/g, value);
    for (const code of [null, ...Object.keys(route.operation.responses || {}).filter((c) => /^\d{3}$/.test(c))]) {
      requests.push({
        method: route.method,
        path: concrete,
        query: code ? [['__code', code]] : [],
        headers: { authorization: 'Bearer token', 'x-api-key': 'key' },
      });
    }
  }
}

const nodeResults = requests.map((r) => engine.handle({
  method: r.method,
  path: r.path,
  query: r.query,
  headers: r.headers,
  body: r.bodyText === undefined ? null : Buffer.from(r.bodyText),
}));

const dir = mkdtempSync(path.join(os.tmpdir(), 'uapi-parity-'));
let pythonResults;
try {
  const file = path.join(dir, 'requests.json');
  writeFileSync(file, JSON.stringify(requests));
  const run = spawnSync(python, ['-m', 'mockserver.dump', specPath, file], {
    cwd: path.join(ROOT, 'python'),
    encoding: 'utf8',
    maxBuffer: 64 * 1024 * 1024,
  });
  if (run.status !== 0) {
    console.error(run.error?.message || run.stderr);
    process.exit(2);
  }
  pythonResults = JSON.parse(run.stdout);
} finally {
  rmSync(dir, { recursive: true, force: true });
}

const parse = (text) => {
  if (text === null) return null;
  try {
    return JSON.parse(text);
  } catch {
    return text;
  }
};

let mismatches = 0;
requests.forEach((req, i) => {
  const a = nodeResults[i];
  const b = pythonResults[i];
  const problems = [];
  if (a.status !== b.status) problems.push(`status node=${a.status} python=${b.status}`);
  if (JSON.stringify(sortKeys(a.headers)) !== JSON.stringify(sortKeys(b.headers))) {
    problems.push(`headers\n    node:   ${JSON.stringify(sortKeys(a.headers))}\n    python: ${JSON.stringify(sortKeys(b.headers))}`);
  }
  if (JSON.stringify(parse(a.body)) !== JSON.stringify(parse(b.body))) {
    problems.push(`body\n    node:   ${a.body}\n    python: ${b.body}`);
  }
  if (problems.length) {
    mismatches += 1;
    console.log(`✗ ${req.method} ${req.path}${req.query.length ? `?${new URLSearchParams(req.query)}` : ''}\n  ${problems.join('\n  ')}`);
  }
});

console.log(`${requests.length - mismatches}/${requests.length} requests identical across Node and Python`);
process.exit(mismatches ? 1 : 0);

function sortKeys(object) {
  return Object.fromEntries(Object.entries(object).sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0)));
}
