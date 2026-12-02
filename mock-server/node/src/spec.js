// Loading an OpenAPI document and compiling its paths into routes.

import { readFile } from 'node:fs/promises';
import path from 'node:path';
import YAML from 'yaml';
import { deref, resolvePointer } from './schema.js';

export const HTTP_METHODS = ['get', 'put', 'post', 'delete', 'options', 'head', 'patch', 'trace'];

export function isUrl(source) {
  return /^https?:\/\//i.test(source);
}

export async function readSpecText(source) {
  if (isUrl(source)) {
    const response = await fetch(source, { signal: AbortSignal.timeout(15000) });
    if (!response.ok) throw new Error(`Fetching ${source} failed: HTTP ${response.status}`);
    return response.text();
  }
  return readFile(path.resolve(source), 'utf8');
}

export function parseSpecText(text, source = 'spec') {
  const trimmed = text.trimStart();
  try {
    return trimmed.startsWith('{') ? JSON.parse(text) : YAML.parse(text, { version: '1.2' });
  } catch (err) {
    throw new Error(`${source} is not valid JSON or YAML: ${err.message}`);
  }
}

/** Load, check and compile a spec. Throws with a readable message on any problem. */
export async function loadSpec(source) {
  const document = parseSpecText(await readSpecText(source), source);
  return compileSpec(document);
}

export function compileSpec(document) {
  checkDocument(document);
  const routes = buildRoutes(document);
  return {
    document,
    routes,
    basePath: basePathOf(document),
    title: document.info?.title || 'API',
    version: document.info?.version || '',
  };
}

function checkDocument(document) {
  if (!document || typeof document !== 'object' || Array.isArray(document)) {
    throw new Error('The spec must be a JSON/YAML object');
  }
  if (document.swagger) {
    throw new Error('Swagger 2.0 specs are not supported yet. Convert it to OpenAPI 3 first (for example with https://converter.swagger.io).');
  }
  if (!/^3\./.test(String(document.openapi || ''))) {
    throw new Error('Not an OpenAPI 3.x document (missing "openapi: 3.x" field)');
  }
  if (!document.paths || typeof document.paths !== 'object') {
    throw new Error('The spec has no "paths"');
  }
  const problems = [];
  walkRefs(document, (ref) => {
    if (!ref.startsWith('#')) {
      problems.push(`external $ref not supported: ${ref}`);
      return;
    }
    try {
      resolvePointer(document, ref);
    } catch {
      problems.push(`unresolvable $ref: ${ref}`);
    }
  });
  if (problems.length) {
    const unique = [...new Set(problems)];
    throw new Error(`Invalid references in spec:\n  - ${unique.slice(0, 10).join('\n  - ')}`);
  }
}

function walkRefs(node, visit) {
  if (Array.isArray(node)) {
    for (const item of node) walkRefs(item, visit);
  } else if (node && typeof node === 'object') {
    for (const [key, value] of Object.entries(node)) {
      if (key === '$ref' && typeof value === 'string') visit(value);
      else walkRefs(value, visit);
    }
  }
}

function basePathOf(document) {
  const server = Array.isArray(document.servers) ? document.servers[0] : null;
  if (!server || typeof server.url !== 'string') return '';
  let url = server.url.replace(/\{([^}]+)\}/g, (_, name) => String(server.variables?.[name]?.default ?? ''));
  if (/^[a-z][a-z0-9+.-]*:\/\//i.test(url)) {
    try {
      url = new URL(url).pathname;
    } catch {
      return '';
    }
  }
  url = url.replace(/\/+$/, '');
  return url.startsWith('/') ? url : '';
}

function escapeRegex(text) {
  return text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

export function compileTemplate(template) {
  const names = [];
  let source = '';
  for (const piece of template.split(/(\{[^}/]+\})/)) {
    if (!piece) continue;
    if (/^\{[^}/]+\}$/.test(piece)) {
      names.push(piece.slice(1, -1));
      source += '([^/]+)';
    } else {
      source += escapeRegex(piece);
    }
  }
  const literalSegments = template.split('/').filter((s) => s && !s.includes('{')).length;
  return { pattern: `${source}/?`, regex: new RegExp(`^${source}/?$`), names, literalSegments };
}

function mergeParameters(document, shared, own) {
  const merged = new Map();
  for (const raw of [...shared, ...own]) {
    const param = deref(document, raw);
    if (!param || typeof param !== 'object' || !param.name || !param.in) continue;
    merged.set(`${param.in}:${param.name}`, param);
  }
  return [...merged.values()];
}

function buildRoutes(document) {
  const routes = [];
  for (const [template, rawItem] of Object.entries(document.paths)) {
    const item = deref(document, rawItem) || {};
    const shared = Array.isArray(item.parameters) ? item.parameters : [];
    const compiled = compileTemplate(template);
    for (const method of HTTP_METHODS) {
      const operation = item[method];
      if (!operation || typeof operation !== 'object') continue;
      const params = mergeParameters(document, shared, Array.isArray(operation.parameters) ? operation.parameters : []);
      for (const name of compiled.names) {
        if (!params.some((p) => p.in === 'path' && p.name === name)) {
          params.push({ name, in: 'path', required: true, schema: { type: 'string' } });
        }
      }
      routes.push({
        method: method.toUpperCase(),
        template,
        ...compiled,
        operation,
        params,
        requestBody: operation.requestBody ? deref(document, operation.requestBody) : null,
        security: Array.isArray(operation.security) ? operation.security : Array.isArray(document.security) ? document.security : [],
      });
    }
  }
  const methodIndex = (m) => HTTP_METHODS.indexOf(m.toLowerCase());
  routes.sort((a, b) =>
    b.literalSegments - a.literalSegments
    || a.names.length - b.names.length
    || (a.template < b.template ? -1 : a.template > b.template ? 1 : 0)
    || methodIndex(a.method) - methodIndex(b.method));
  return routes;
}
