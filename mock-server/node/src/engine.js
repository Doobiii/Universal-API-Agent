// Framework-independent request handling. The Express server is a thin adapter
// around MockEngine.handle(); python/mockserver/engine.py mirrors this file.

import { generate } from './generate.js';
import { Rng, fnv1a, randomSeed } from './prng.js';
import { clone, deref, isJsonMediaType, isPlainObject, schemaType } from './schema.js';
import { coerce, validateValue } from './validate.js';

export const DEFAULT_OPTIONS = {
  seed: 'mock',
  dynamic: false,
  validate: true,
  auth: true,
  corsOrigin: '*',
};

const SKIPPED_HEADER_PARAMS = new Set(['accept', 'content-type', 'authorization']);
const ECHO_METHODS = new Set(['POST', 'PUT', 'PATCH']);
const PARAM_ID = /(Id|_id)$/;

export function toJson(value) {
  return JSON.stringify(value);
}

export function mockError(status, message, details = [], extra = {}) {
  return {
    status,
    headers: { 'content-type': 'application/json', 'x-mock-error': 'true', 'x-mock-response': 'mock-error' },
    body: toJson({ error: message, details, ...extra }),
  };
}

function jsonResponse(status, value, source) {
  return { status, headers: { 'content-type': 'application/json', 'x-mock-response': source }, body: toJson(value) };
}

export class MockEngine {
  /**
   * @param {ReturnType<import('./spec.js').compileSpec>} compiled
   * @param {Partial<typeof DEFAULT_OPTIONS>} options
   */
  constructor(compiled, options = {}) {
    this.compiled = compiled;
    this.root = compiled.document;
    this.routes = compiled.routes;
    this.basePath = compiled.basePath;
    this.options = { ...DEFAULT_OPTIONS, ...options };
  }

  /**
   * @param {{method: string, path: string, query: [string, string][], headers: Record<string, string>, body: Uint8Array|null}} req
   * @returns {{status: number, headers: Record<string, string>, body: string|null}}
   */
  handle(req) {
    const method = req.method.toUpperCase();
    const cors = this.corsHeaders();
    if (method === 'OPTIONS' && req.headers['access-control-request-method']) {
      return {
        status: 204,
        headers: {
          ...cors,
          'access-control-allow-methods': 'GET, POST, PUT, PATCH, DELETE, OPTIONS, HEAD',
          'access-control-allow-headers': req.headers['access-control-request-headers'] || '*',
          'access-control-max-age': '600',
          'x-mock-response': 'preflight',
        },
        body: null,
      };
    }
    const result = this.dispatch(method, req);
    return { ...result, headers: { ...cors, ...result.headers } };
  }

  corsHeaders() {
    if (!this.options.corsOrigin) return {};
    return { 'access-control-allow-origin': this.options.corsOrigin, 'access-control-expose-headers': '*' };
  }

  dispatch(method, req) {
    if (req.path === '/__mock' || req.path.startsWith('/__mock/')) return this.admin(req.path);

    const found = this.match(method, req.path);
    if (found.status === 404) {
      return mockError(404, `No route matches ${method} ${req.path}`, [], { hint: 'GET /__mock/routes lists every mocked route' });
    }
    if (found.status === 405) {
      const response = mockError(405, `${method} is not allowed on ${found.template}`, [], { allowed: found.allow });
      response.headers.allow = found.allow.join(', ');
      return response;
    }

    const { route, rawParams } = found;
    const prefs = parsePrefer(req.headers.prefer, req.query);
    const query = req.query.filter(([key]) => !key.startsWith('__'));

    if (this.options.auth) {
      const denied = this.checkAuth(route, req.headers, query);
      if (denied) return denied;
    }

    const input = this.readRequest(route, rawParams, query, req);
    if (this.options.validate) {
      if (input.fatal) return mockError(input.fatal.status, input.fatal.message);
      if (input.errors.length) {
        const status = route.operation.responses?.['422'] ? 422 : 400;
        return mockError(status, 'Request validation failed', input.errors);
      }
    }
    return this.respond(method, route, req, prefs, input);
  }

  // ------------------------------------------------------------ routing

  match(method, rawPath) {
    const candidates = [rawPath];
    if (this.basePath && (rawPath === this.basePath || rawPath.startsWith(`${this.basePath}/`))) {
      candidates.push(rawPath.slice(this.basePath.length) || '/');
    }
    for (const candidate of candidates) {
      const hits = this.routes.filter((route) => route.regex.test(candidate));
      if (!hits.length) continue;
      const route = hits.find((r) => r.method === method) ?? (method === 'HEAD' ? hits.find((r) => r.method === 'GET') : undefined);
      if (route) {
        const groups = route.regex.exec(candidate).slice(1);
        const rawParams = {};
        route.names.forEach((name, i) => {
          rawParams[name] = safeDecode(groups[i]);
        });
        return { route, rawParams };
      }
      const template = hits[0].template;
      return { status: 405, template, allow: hits.filter((r) => r.template === template).map((r) => r.method) };
    }
    return { status: 404 };
  }

  // ------------------------------------------------------------ auth

  checkAuth(route, headers, query) {
    if (!route.security.length) return null;
    const schemes = this.root.components?.securitySchemes || {};
    const satisfied = route.security.some((requirement) =>
      Object.keys(requirement || {}).every((name) => hasCredential(deref(this.root, schemes[name]), headers, query)));
    if (satisfied) return null;
    const details = [];
    for (const requirement of route.security) {
      for (const name of Object.keys(requirement || {})) {
        details.push(describeScheme(name, deref(this.root, schemes[name])));
      }
    }
    return mockError(401, 'Missing or malformed credentials', details);
  }

  // ------------------------------------------------------------ request parsing + validation

  readRequest(route, rawParams, query, req) {
    const errors = [];
    const pathValues = {};
    const add = (location, found) => {
      for (const error of found) errors.push({ location, path: error.path, message: error.message });
    };

    for (const param of route.params) {
      const schema = param.schema || {};
      if (param.in === 'path') {
        if (!(param.name in rawParams)) continue;
        const value = coerce(rawParams[param.name], schema, this.root);
        pathValues[param.name] = value;
        add('path', validateValue(value, schema, this.root, param.name, [], 'request'));
      } else if (param.in === 'query') {
        const values = query.filter(([key]) => key === param.name).map(([, value]) => value);
        if (!values.length) {
          if (param.required) errors.push({ location: 'query', path: param.name, message: 'is required' });
          continue;
        }
        const value = coerce(values, schema, this.root, param.explode !== false);
        add('query', validateValue(value, schema, this.root, param.name, [], 'request'));
      } else if (param.in === 'header') {
        const key = param.name.toLowerCase();
        if (SKIPPED_HEADER_PARAMS.has(key)) continue;
        if (!(key in req.headers)) {
          if (param.required) errors.push({ location: 'header', path: param.name, message: 'is required' });
          continue;
        }
        const value = coerce(req.headers[key], schema, this.root);
        add('header', validateValue(value, schema, this.root, param.name, [], 'request'));
      } else if (param.in === 'cookie') {
        const cookies = parseCookies(req.headers.cookie);
        if (!(param.name in cookies)) {
          if (param.required) errors.push({ location: 'cookie', path: param.name, message: 'is required' });
          continue;
        }
        const value = coerce(cookies[param.name], schema, this.root);
        add('cookie', validateValue(value, schema, this.root, param.name, [], 'request'));
      }
    }

    let body;
    let fatal = null;
    const spec = route.requestBody;
    const raw = req.body && req.body.length ? req.body : null;
    if (spec) {
      const content = spec.content || {};
      const types = Object.keys(content);
      if (!raw) {
        if (spec.required) errors.push({ location: 'body', path: '$', message: 'request body is required' });
      } else if (types.length) {
        const contentType = (req.headers['content-type'] || '').split(';')[0].trim().toLowerCase();
        const mediaType = contentType ? matchContentType(contentType, types) : types[0];
        if (!mediaType) {
          fatal = { status: 415, message: `Unsupported Content-Type "${contentType}". Expected one of: ${types.join(', ')}` };
        } else {
          const schema = content[mediaType]?.schema;
          const text = Buffer.from(raw).toString('utf8');
          if (isJsonMediaType(mediaType)) {
            try {
              body = JSON.parse(text);
            } catch {
              fatal = { status: 400, message: 'Request body is not valid JSON' };
            }
          } else if (mediaType === 'application/x-www-form-urlencoded') {
            body = parseForm(text, schema, this.root);
          }
          if (body !== undefined && schema && !fatal) {
            add('body', validateValue(body, schema, this.root, '$', [], 'request'));
          }
        }
      }
    }
    return { errors: errors.slice(0, 20), pathValues, body, fatal };
  }

  // ------------------------------------------------------------ response

  respond(method, route, req, prefs, input) {
    const responses = route.operation.responses || {};
    let status;
    let response;
    if (prefs.code) {
      const code = prefs.code;
      response = responses[code] ?? responses[`${code[0]}XX`] ?? responses[`${code[0]}xx`] ?? responses.default;
      if (!response) {
        return mockError(500, `The spec documents no ${code} response for ${route.method} ${route.template}`, [], {
          documented: Object.keys(responses),
        });
      }
      status = Number(code);
    } else {
      const keys = Object.keys(responses);
      const success = keys.filter((key) => /^2\d\d$/.test(key)).sort();
      if (success.length) {
        status = Number(success[0]);
        response = responses[success[0]];
      } else if (responses['2XX'] || responses['2xx']) {
        status = 200;
        response = responses['2XX'] || responses['2xx'];
      } else if (responses.default) {
        status = 200;
        response = responses.default;
      } else {
        const numeric = keys.find((key) => /^\d{3}$/.test(key));
        status = numeric ? Number(numeric) : 200;
        response = numeric ? responses[numeric] : {};
      }
    }
    response = deref(this.root, response) || {};

    const dynamic = prefs.dynamic || this.options.dynamic;
    const seedText = `${this.options.seed}|${route.method} ${req.path}|${status}`;
    const headers = {};
    let body = null;
    let source = 'empty';
    let mediaType = null;

    const content = response.content || {};
    const types = Object.keys(content);
    if (types.length && status !== 204 && status !== 304) {
      mediaType = pickMediaType(types, req.headers.accept);
      const media = content[mediaType] || {};
      const examples = isPlainObject(media.examples) ? media.examples : {};
      const exampleNames = Object.keys(examples);
      if (prefs.example) {
        if (!(prefs.example in examples)) {
          return mockError(400, `Example "${prefs.example}" is not defined for ${status} ${mediaType}`, [], { available: exampleNames });
        }
        body = clone(deref(this.root, examples[prefs.example])?.value ?? null);
        source = `example:${prefs.example}`;
      } else if (!dynamic && 'example' in media) {
        body = clone(media.example);
        source = 'example';
      } else if (!dynamic && exampleNames.length) {
        body = clone(deref(this.root, examples[exampleNames[0]])?.value ?? null);
        source = `example:${exampleNames[0]}`;
      } else if (media.schema) {
        const rng = new Rng(dynamic ? randomSeed() : fnv1a(seedText));
        body = generate(media.schema, { root: this.root, rng, direction: 'response' });
        if (body === undefined) body = null;
        source = 'generated';
        this.echo(body, method, input);
      } else {
        mediaType = null;
      }
    }

    for (const [name, rawHeader] of Object.entries(response.headers || {})) {
      if (name.toLowerCase() === 'content-type') continue;
      const header = deref(this.root, rawHeader) || {};
      let value = header.example;
      if (value === undefined && header.schema) {
        const rng = new Rng(dynamic ? randomSeed() : fnv1a(`${seedText}|header|${name}`));
        value = generate(header.schema, { root: this.root, rng, direction: 'response' }, name);
      }
      if (value !== undefined && value !== null) headers[name.toLowerCase()] = typeof value === 'string' ? value : toJson(value);
    }

    let text = null;
    if (mediaType) {
      headers['content-type'] = mediaType;
      text = typeof body === 'string' && !isJsonMediaType(mediaType) ? body : toJson(body);
    }
    headers['x-mock-response'] = source;
    return { status, headers, body: text };
  }

  /** Make generated bodies consistent with the request: echo path params and sent fields. */
  echo(body, method, input) {
    if (!isPlainObject(body)) return;
    if (ECHO_METHODS.has(method) && isPlainObject(input.body)) {
      for (const [key, value] of Object.entries(input.body)) {
        if (Object.hasOwn(body, key)) body[key] = clone(value);
      }
    }
    const names = Object.keys(input.pathValues);
    for (const name of names) {
      if (Object.hasOwn(body, name)) body[name] = input.pathValues[name];
      else if (names.length === 1 && PARAM_ID.test(name) && Object.hasOwn(body, 'id')) body.id = input.pathValues[name];
    }
  }

  // ------------------------------------------------------------ admin

  admin(path) {
    if (path === '/__mock/health' || path === '/__mock') {
      return jsonResponse(200, { status: 'ok', title: this.compiled.title, version: this.compiled.version, routes: this.routes.length }, 'admin');
    }
    if (path === '/__mock/routes') {
      return jsonResponse(200, this.routes.map((route) => ({
        method: route.method,
        path: route.template,
        operationId: route.operation.operationId ?? null,
        summary: route.operation.summary ?? null,
        responses: Object.keys(route.operation.responses || {}),
        secured: route.security.some((r) => Object.keys(r || {}).length > 0),
      })), 'admin');
    }
    if (path === '/__mock/spec') return jsonResponse(200, this.root, 'admin');
    return mockError(404, `Unknown admin endpoint ${path}`, [], { available: ['/__mock/health', '/__mock/routes', '/__mock/spec'] });
  }
}

// ---------------------------------------------------------------- helpers

function safeDecode(value) {
  try {
    return decodeURIComponent(value);
  } catch {
    return value;
  }
}

export function parsePrefer(header, query) {
  const values = {};
  for (const part of String(header || '').split(',')) {
    const [key, ...rest] = part.trim().split('=');
    if (!key) continue;
    values[key.trim().toLowerCase()] = rest.join('=').trim().replace(/^"|"$/g, '');
  }
  for (const [key, value] of query) {
    if (key === '__code' || key === '__example' || key === '__dynamic') values[key.slice(2)] = value;
  }
  return {
    code: /^\d{3}$/.test(values.code || '') ? values.code : null,
    example: values.example || null,
    dynamic: values.dynamic === 'true',
  };
}

function hasCredential(scheme, headers, query) {
  if (!scheme || typeof scheme !== 'object') return true;
  const authorization = headers.authorization || '';
  if (scheme.type === 'http') {
    const kind = String(scheme.scheme || '').toLowerCase();
    if (kind === 'bearer') return /^bearer\s+\S+/i.test(authorization);
    if (kind === 'basic') return /^basic\s+\S+/i.test(authorization);
    return authorization.trim().length > 0;
  }
  if (scheme.type === 'apiKey') {
    const name = String(scheme.name || '');
    if (scheme.in === 'header') return Boolean(headers[name.toLowerCase()]);
    if (scheme.in === 'query') return query.some(([key, value]) => key === name && value !== '');
    if (scheme.in === 'cookie') return Boolean(parseCookies(headers.cookie)[name]);
    return false;
  }
  if (scheme.type === 'oauth2' || scheme.type === 'openIdConnect') return /^bearer\s+\S+/i.test(authorization);
  return true;
}

function describeScheme(name, scheme) {
  if (!scheme) return { location: 'header', path: 'Authorization', message: `credentials for scheme "${name}"` };
  if (scheme.type === 'apiKey') {
    return { location: scheme.in, path: scheme.name, message: `API key required (scheme "${name}")` };
  }
  const kind = scheme.type === 'http' ? String(scheme.scheme || '').toLowerCase() : 'bearer';
  const expected = kind === 'basic' ? 'Basic <credentials>' : kind === 'bearer' ? 'Bearer <token>' : `${kind} <credentials>`;
  return { location: 'header', path: 'Authorization', message: `expected "${expected}" (scheme "${name}")` };
}

function parseCookies(header) {
  const out = {};
  for (const part of String(header || '').split(';')) {
    const index = part.indexOf('=');
    if (index > 0) out[part.slice(0, index).trim()] = part.slice(index + 1).trim();
  }
  return out;
}

function parseForm(text, schemaIn, root) {
  const schema = deref(root, schemaIn) || {};
  const properties = schema.properties || {};
  const grouped = {};
  for (const [key, value] of new URLSearchParams(text)) (grouped[key] ||= []).push(value);
  const out = {};
  for (const [key, values] of Object.entries(grouped)) {
    const propSchema = properties[key] || {};
    const isArray = schemaType(deref(root, propSchema) || {}) === 'array';
    out[key] = coerce(isArray ? values : values[0], propSchema, root);
  }
  return out;
}

function matchContentType(contentType, types) {
  if (types.includes(contentType)) return contentType;
  const wildcard = types.find((t) => t === '*/*' || (t.endsWith('/*') && contentType.startsWith(t.slice(0, -1))));
  if (wildcard) return wildcard;
  if (isJsonMediaType(contentType)) return types.find(isJsonMediaType) ?? null;
  return null;
}

function pickMediaType(types, accept) {
  if (accept && accept !== '*/*') {
    const wanted = types.find((type) => accept.includes(type));
    if (wanted) return wanted;
  }
  return types.find((t) => t === 'application/json') ?? types.find(isJsonMediaType) ?? types[0];
}
