// Small helpers for working with OpenAPI / JSON Schema documents.

export function resolvePointer(root, ref) {
  if (typeof ref !== 'string' || !ref.startsWith('#')) {
    throw new Error(`External $ref is not supported: ${ref}`);
  }
  const parts = ref.slice(1).split('/');
  if (parts[0] === '') parts.shift();
  let current = root;
  for (const raw of parts) {
    const key = decodeURIComponent(raw).replace(/~1/g, '/').replace(/~0/g, '~');
    if (current === null || typeof current !== 'object' || !Object.hasOwn(current, key)) {
      throw new Error(`Unresolvable $ref: ${ref}`);
    }
    current = current[key];
  }
  return current;
}

/** Follow a chain of $refs until a non-ref node is reached. */
export function deref(root, node) {
  let current = node;
  let hops = 0;
  while (current && typeof current === 'object' && typeof current.$ref === 'string') {
    hops += 1;
    if (hops > 32) throw new Error(`Circular $ref chain at ${current.$ref}`);
    current = resolvePointer(root, current.$ref);
  }
  return current;
}

/** The type used when *generating* or *coercing* a value. */
export function schemaType(schema) {
  if (Array.isArray(schema.type)) {
    return schema.type.find((t) => t !== 'null') ?? 'null';
  }
  if (typeof schema.type === 'string') return schema.type;
  if (schema.properties || schema.additionalProperties) return 'object';
  if (schema.items) return 'array';
  return 'string';
}

export function isNullSchema(schema) {
  if (!schema || typeof schema !== 'object') return false;
  if (schema.type === 'null') return true;
  return Array.isArray(schema.type) && schema.type.length === 1 && schema.type[0] === 'null';
}

/** Flatten allOf into a single object schema (properties and required are merged). */
export function mergeAllOf(root, schema, depth = 0) {
  const { allOf, ...rest } = schema;
  const out = { ...rest };
  for (const raw of allOf) {
    let part = deref(root, raw);
    if (!part || typeof part !== 'object') continue;
    if (Array.isArray(part.allOf) && depth < 8) part = mergeAllOf(root, part, depth + 1);
    for (const [key, value] of Object.entries(part)) {
      if (key === 'properties') {
        out.properties = { ...(out.properties || {}), ...value };
      } else if (key === 'required') {
        out.required = [...new Set([...(out.required || []), ...value])];
      } else if (!(key in out)) {
        out[key] = value;
      }
    }
  }
  return out;
}

export function isPlainObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

export function clone(value) {
  return value === undefined ? undefined : structuredClone(value);
}

export function isJsonMediaType(type) {
  return type === 'application/json' || /\+json$/.test(type) || /\/json$/.test(type);
}
