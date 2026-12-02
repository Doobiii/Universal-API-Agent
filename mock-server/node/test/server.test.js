import { test } from 'node:test';
import assert from 'node:assert/strict';
import { copyFile, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { startMockServer } from '../src/server.js';
import { SPEC_PATH } from './helpers.js';

test('express server serves mocks over HTTP', async () => {
  const server = await startMockServer(SPEC_PATH, { port: 0, watch: false });
  try {
    const ok = await fetch(`${server.url}/api/v1/books/9?__code=200`);
    assert.equal(ok.status, 200);
    assert.equal(ok.headers.get('access-control-allow-origin'), '*');
    assert.equal((await ok.json()).id, 9);

    const created = await fetch(`${server.url}/books`, {
      method: 'POST',
      headers: { authorization: 'Bearer x', 'content-type': 'application/json' },
      body: JSON.stringify({ title: 'Dune', authorId: 1, genre: 'fiction', price: 10 }),
    });
    assert.equal(created.status, 201);
    assert.ok(created.headers.get('location'));

    const deleted = await fetch(`${server.url}/books/1`, { method: 'DELETE', headers: { authorization: 'Bearer x' } });
    assert.equal(deleted.status, 204);
    assert.equal(await deleted.text(), '');

    const head = await fetch(`${server.url}/books`, { method: 'HEAD' });
    assert.equal(head.status, 200);
  } finally {
    await server.close();
  }
});

test('spec changes are picked up without restarting', async () => {
  const dir = await mkdtemp(path.join(os.tmpdir(), 'uapi-mock-'));
  const file = path.join(dir, 'spec.yaml');
  await copyFile(SPEC_PATH, file);
  let reloaded;
  const done = new Promise((resolve) => {
    reloaded = resolve;
  });
  const server = await startMockServer(file, { port: 0, onReload: (err) => reloaded(err) });
  try {
    assert.equal((await fetch(`${server.url}/health`)).status, 200);
    const text = await readFile(file, 'utf8');
    await new Promise((r) => setTimeout(r, 1100)); // make sure mtime changes on coarse filesystems
    await writeFile(file, text.replace('  /health:', '  /status:'));
    assert.equal(await done, null);
    assert.equal((await fetch(`${server.url}/health`)).status, 404);
    assert.equal((await fetch(`${server.url}/status`)).status, 200);
  } finally {
    await server.close();
    await rm(dir, { recursive: true, force: true });
  }
});
