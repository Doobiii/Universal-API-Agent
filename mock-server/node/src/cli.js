import { parseArgs } from 'node:util';
import { startMockServer } from './server.js';

const HELP = `uapi-mock — serve fake responses from an OpenAPI 3 spec

Usage
  uapi-mock <spec.yaml|spec.json|http(s)://…/openapi.json> [options]

Options
  -p, --port <n>          Port (default 4010)
      --host <addr>       Interface to bind (default 127.0.0.1)
      --seed <text>       Seed for generated data (default "mock"); same seed → same data
      --dynamic           Random data on every request instead of deterministic data
      --delay <ms>        Add latency to every response
      --cors-origin <o>   Access-Control-Allow-Origin value (default "*")
      --no-cors           Do not send CORS headers
      --no-validate       Do not validate requests against the spec
      --no-auth           Do not enforce security requirements
      --no-watch          Do not reload when the spec file changes
  -q, --quiet             Do not log requests
  -h, --help              Show this help

Per-request control
  Prefer: code=404               Return the documented 404 response
  Prefer: example=notFound       Return a named example
  Prefer: dynamic=true           Random data for this request
  ?__code=404&__example=…        Same, as query parameters (handy in a browser)

Admin
  GET /__mock/health   GET /__mock/routes   GET /__mock/spec`;

export async function main(argv) {
  const { values, positionals } = parseArgs({
    args: argv,
    allowPositionals: true,
    options: {
      port: { type: 'string', short: 'p', default: '4010' },
      host: { type: 'string', default: '127.0.0.1' },
      seed: { type: 'string', default: 'mock' },
      dynamic: { type: 'boolean', default: false },
      delay: { type: 'string', default: '0' },
      'cors-origin': { type: 'string', default: '*' },
      'no-cors': { type: 'boolean', default: false },
      'no-validate': { type: 'boolean', default: false },
      'no-auth': { type: 'boolean', default: false },
      'no-watch': { type: 'boolean', default: false },
      quiet: { type: 'boolean', short: 'q', default: false },
      help: { type: 'boolean', short: 'h', default: false },
    },
  });

  if (values.help || positionals.length !== 1) {
    console.log(HELP);
    if (!values.help) process.exitCode = 1;
    return;
  }

  const port = Number(values.port);
  const delay = Number(values.delay);
  if (!Number.isInteger(port) || port < 0 || port > 65535) throw new Error(`Invalid --port: ${values.port}`);
  if (!Number.isFinite(delay) || delay < 0) throw new Error(`Invalid --delay: ${values.delay}`);

  const [source] = positionals;
  const server = await startMockServer(source, {
    port,
    host: values.host,
    delay,
    watch: !values['no-watch'],
    engineOptions: {
      seed: values.seed,
      dynamic: values.dynamic,
      validate: !values['no-validate'],
      auth: !values['no-auth'],
      corsOrigin: values['no-cors'] ? '' : values['cors-origin'],
    },
    log: values.quiet ? () => {} : logRequest,
    onReload: (err, engine) => {
      if (err) console.error(`✗ Spec reload failed, still serving the previous version:\n  ${err.message}`);
      else console.log(`↻ Spec reloaded — ${engine.routes.length} routes`);
    },
  });

  const engine = server.engine();
  console.log(`Mock server for "${engine.compiled.title}" ${engine.compiled.version} (${engine.routes.length} routes)`);
  console.log(`→ ${server.url}${engine.basePath ? `   (base path ${engine.basePath} is also accepted)` : ''}`);
  console.log('  Prefer: code=404 | example=<name> | dynamic=true   ·   GET /__mock/routes');

  const shutdown = async () => {
    await server.close();
    process.exit(0);
  };
  process.once('SIGINT', shutdown);
  process.once('SIGTERM', shutdown);
}

function logRequest({ method, path, status, source, ms }) {
  const time = new Date().toTimeString().slice(0, 8);
  console.log(`${time} ${method.padEnd(6)} ${path} → ${status} ${source ?? ''} ${ms.toFixed(1)}ms`);
}
