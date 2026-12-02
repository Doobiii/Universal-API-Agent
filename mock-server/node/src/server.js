// Express adapter around MockEngine, plus spec hot-reload.

import { watchFile, unwatchFile } from 'node:fs';
import path from 'node:path';
import express from 'express';
import { MockEngine } from './engine.js';
import { isUrl, loadSpec } from './spec.js';

const MAX_BODY = '10mb';

/**
 * Build the Express app. `getEngine` is called per request so the spec can be
 * swapped by hot reload without restarting.
 */
export function createApp(getEngine, { delay = 0, log = () => {} } = {}) {
  const app = express();
  app.disable('x-powered-by');
  app.set('etag', false);
  app.use(express.raw({ type: () => true, limit: MAX_BODY }));

  app.use(async (req, res) => {
    const started = performance.now();
    const url = new URL(req.originalUrl, 'http://mock.local');
    const headers = {};
    for (const [key, value] of Object.entries(req.headers)) {
      headers[key.toLowerCase()] = Array.isArray(value) ? value.join(', ') : String(value);
    }
    const result = getEngine().handle({
      method: req.method,
      path: url.pathname,
      query: [...url.searchParams],
      headers,
      body: Buffer.isBuffer(req.body) ? req.body : null,
    });
    if (delay > 0) await new Promise((resolve) => setTimeout(resolve, delay));
    res.status(result.status);
    for (const [key, value] of Object.entries(result.headers)) res.setHeader(key, value);
    res.end(result.body ?? undefined);
    log({ method: req.method, path: url.pathname + url.search, status: result.status, source: result.headers['x-mock-response'], ms: performance.now() - started });
  });

  // Errors from the body parser (too large, bad encoding) arrive here.
  // eslint-disable-next-line no-unused-vars
  app.use((err, req, res, next) => {
    const status = err.status || err.statusCode || 500;
    res.status(status).set({ 'content-type': 'application/json', 'x-mock-error': 'true' })
      .end(JSON.stringify({ error: err.expose ? err.message : 'Mock server error', details: [] }));
  });
  return app;
}

/**
 * Start a mock server for `source` (file path or URL).
 * Returns { url, close, engine() }.
 */
export async function startMockServer(source, {
  port = 4010,
  host = '127.0.0.1',
  delay = 0,
  watch = true,
  engineOptions = {},
  log = () => {},
  onReload = () => {},
} = {}) {
  let engine = new MockEngine(await loadSpec(source), engineOptions);
  const app = createApp(() => engine, { delay, log });

  const server = await new Promise((resolve, reject) => {
    const s = app.listen(port, host, () => resolve(s));
    s.once('error', reject);
  });

  let watching = null;
  if (watch && !isUrl(source)) {
    watching = path.resolve(source);
    watchFile(watching, { interval: 500 }, async (current, previous) => {
      if (current.mtimeMs === previous.mtimeMs) return;
      try {
        engine = new MockEngine(await loadSpec(source), engineOptions);
        onReload(null, engine);
      } catch (err) {
        onReload(err, engine);
      }
    });
  }

  const address = server.address();
  return {
    url: `http://${host.includes(':') ? `[${host}]` : host}:${address.port}`,
    port: address.port,
    engine: () => engine,
    close: () => new Promise((resolve) => {
      if (watching) unwatchFile(watching);
      server.close(() => resolve());
      server.closeAllConnections?.();
    }),
  };
}
