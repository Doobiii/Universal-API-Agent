import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import path from 'node:path';

export const SHARED = fileURLToPath(new URL('../../shared/', import.meta.url));
export const SPEC_PATH = path.join(SHARED, 'bookstore.openapi.yaml');
export const CASES = JSON.parse(readFileSync(path.join(SHARED, 'cases.json'), 'utf8')).cases;

/** Build an engine request from a shared case. */
export function toEngineRequest(request) {
  let body = null;
  const headers = { ...(request.headers || {}) };
  if (request.bodyText !== undefined) body = Buffer.from(request.bodyText);
  else if (request.body !== undefined) {
    body = Buffer.from(JSON.stringify(request.body));
    headers['content-type'] ??= 'application/json';
  }
  return { method: request.method, path: request.path, query: request.query || [], headers, body };
}

/** Read "a.b[0].c" from a value. */
export function getPath(value, dotted) {
  let current = value;
  for (const part of dotted.match(/[^.[\]]+/g) || []) {
    if (current === null || typeof current !== 'object') return undefined;
    current = current[/^\d+$/.test(part) ? Number(part) : part];
  }
  return current;
}

/** Returns a list of failure messages (empty when the response satisfies `expect`). */
export function checkExpectations(expect, response) {
  const failures = [];
  const text = response.body;
  let json;
  try {
    json = text ? JSON.parse(text) : undefined;
  } catch {
    json = undefined;
  }
  if (expect.status !== undefined && response.status !== expect.status) {
    failures.push(`status ${response.status} != ${expect.status} (body: ${text})`);
  }
  for (const [key, value] of Object.entries(expect.headers || {})) {
    if (response.headers[key] !== value) failures.push(`header ${key}=${response.headers[key]} != ${value}`);
  }
  for (const key of expect.headerPresent || []) {
    if (!response.headers[key]) failures.push(`header ${key} missing`);
  }
  if ('bodyEquals' in expect && JSON.stringify(json) !== JSON.stringify(expect.bodyEquals)) {
    failures.push(`body ${text} != ${JSON.stringify(expect.bodyEquals)}`);
  }
  if ('bodyText' in expect && text !== expect.bodyText) failures.push(`body text ${JSON.stringify(text)} != ${JSON.stringify(expect.bodyText)}`);
  for (const key of expect.bodyHas || []) {
    if (!json || typeof json !== 'object' || !(key in json)) failures.push(`body lacks "${key}": ${text}`);
  }
  for (const key of expect.bodyLacks || []) {
    if (json && typeof json === 'object' && key in json) failures.push(`body should not contain "${key}"`);
  }
  for (const [dotted, value] of Object.entries(expect.bodyPaths || {})) {
    const actual = getPath(json, dotted);
    if (JSON.stringify(actual) !== JSON.stringify(value)) failures.push(`body.${dotted}=${JSON.stringify(actual)} != ${JSON.stringify(value)}`);
  }
  if (expect.bodyIsArray && !Array.isArray(json)) failures.push(`body is not an array: ${text}`);
  if (expect.bodyEmpty && text) failures.push(`body should be empty: ${text}`);
  for (const wanted of expect.errors || []) {
    const details = json?.details || [];
    if (!details.some((d) => d.location === wanted.location && d.path === wanted.path)) {
      failures.push(`missing error ${wanted.location}:${wanted.path} in ${JSON.stringify(details)}`);
    }
  }
  return failures;
}
