// Request validation against OpenAPI 3.0 / 3.1 schemas.
// Mirrored in python/mockserver/validate.py — error messages must match exactly.

import { deref, isPlainObject, mergeAllOf, schemaType } from './schema.js';

const MAX_ERRORS = 20;

const FORMATS = {
  email: /^[^\s@]+@[^\s@]+\.[^\s@]+$/,
  uuid: /^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/,
  date: /^\d{4}-\d{2}-\d{2}$/,
  'date-time': /^\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}:\d{2}(\.\d+)?([Zz]|[+-]\d{2}:\d{2})$/,
};

export function jsonType(value) {
  if (value === null) return 'null';
  if (Array.isArray(value)) return 'array';
  if (typeof value === 'number') return Number.isInteger(value) ? 'integer' : 'number';
  if (typeof value === 'object') return 'object';
  return typeof value; // string | boolean
}

export function deepEqual(a, b) {
  if (a === b) return true;
  if (jsonType(a) !== jsonType(b)) return false;
  if (Array.isArray(a)) return a.length === b.length && a.every((x, i) => deepEqual(x, b[i]));
  if (isPlainObject(a)) {
    const ka = Object.keys(a);
    const kb = Object.keys(b);
    return ka.length === kb.length && ka.every((k) => Object.hasOwn(b, k) && deepEqual(a[k], b[k]));
  }
  return false;
}

function show(value) {
  return JSON.stringify(value);
}

/**
 * Validate `value` against `schema`, appending {path, message} to `errors`.
 * mode 'request' ignores readOnly properties in `required`.
 */
export function validateValue(value, schemaIn, root, path, errors, mode = 'request', depth = 0) {
  if (errors.length >= MAX_ERRORS || depth > 40) return errors;
  if (schemaIn === true || schemaIn === null || schemaIn === undefined) return errors;
  if (schemaIn === false) {
    errors.push({ path, message: 'is not allowed' });
    return errors;
  }
  const schema = deref(root, schemaIn);
  if (!schema || typeof schema !== 'object') return errors;

  if (value === null && schema.nullable === true) return errors;

  if (Array.isArray(schema.allOf)) {
    for (const part of schema.allOf) validateValue(value, part, root, path, errors, mode, depth + 1);
  }
  for (const key of ['anyOf', 'oneOf']) {
    const options = schema[key];
    if (Array.isArray(options) && options.length) {
      const ok = options.some((option) => validateValue(value, option, root, path, [], mode, depth + 1).length === 0);
      if (!ok) errors.push({ path, message: 'does not match any of the allowed schemas' });
    }
  }
  if ('const' in schema && !deepEqual(value, schema.const)) {
    errors.push({ path, message: `must be equal to ${show(schema.const)}` });
  }
  if (Array.isArray(schema.enum) && !schema.enum.some((option) => deepEqual(option, value))) {
    errors.push({ path, message: `must be one of: ${schema.enum.map(show).join(', ')}` });
  }

  const types = Array.isArray(schema.type) ? schema.type : typeof schema.type === 'string' ? [schema.type] : null;
  const actual = jsonType(value);
  if (types && !types.some((t) => t === actual || (t === 'number' && actual === 'integer'))) {
    errors.push({ path, message: `expected ${types.join(' or ')}, got ${actual}` });
    return errors;
  }

  if (actual === 'string') validateString(value, schema, path, errors);
  else if (actual === 'integer' || actual === 'number') validateNumber(value, schema, path, errors);
  else if (actual === 'array') validateArray(value, schema, root, path, errors, mode, depth);
  else if (actual === 'object') validateObject(value, schema, root, path, errors, mode, depth);
  return errors;
}

function validateString(value, schema, path, errors) {
  if (typeof schema.minLength === 'number' && value.length < schema.minLength) {
    errors.push({ path, message: `must be at least ${schema.minLength} characters` });
  }
  if (typeof schema.maxLength === 'number' && value.length > schema.maxLength) {
    errors.push({ path, message: `must be at most ${schema.maxLength} characters` });
  }
  if (typeof schema.pattern === 'string') {
    let regex = null;
    try {
      regex = new RegExp(schema.pattern, 'u');
    } catch {
      regex = null; // invalid or engine-specific pattern: skip rather than reject valid input
    }
    if (regex && !regex.test(value)) errors.push({ path, message: `must match pattern ${schema.pattern}` });
  }
  const format = FORMATS[schema.format];
  if (format && !format.test(value)) errors.push({ path, message: `must be a valid ${schema.format}` });
}

function validateNumber(value, schema, path, errors) {
  if (typeof schema.minimum === 'number') {
    if (schema.exclusiveMinimum === true ? value <= schema.minimum : value < schema.minimum) {
      errors.push({ path, message: `must be ${schema.exclusiveMinimum === true ? '>' : '>='} ${schema.minimum}` });
    }
  }
  if (typeof schema.exclusiveMinimum === 'number' && value <= schema.exclusiveMinimum) {
    errors.push({ path, message: `must be > ${schema.exclusiveMinimum}` });
  }
  if (typeof schema.maximum === 'number') {
    if (schema.exclusiveMaximum === true ? value >= schema.maximum : value > schema.maximum) {
      errors.push({ path, message: `must be ${schema.exclusiveMaximum === true ? '<' : '<='} ${schema.maximum}` });
    }
  }
  if (typeof schema.exclusiveMaximum === 'number' && value >= schema.exclusiveMaximum) {
    errors.push({ path, message: `must be < ${schema.exclusiveMaximum}` });
  }
  if (typeof schema.multipleOf === 'number' && schema.multipleOf > 0) {
    const quotient = value / schema.multipleOf;
    if (Math.abs(quotient - Math.round(quotient)) > 1e-9) {
      errors.push({ path, message: `must be a multiple of ${schema.multipleOf}` });
    }
  }
}

function validateArray(value, schema, root, path, errors, mode, depth) {
  if (typeof schema.minItems === 'number' && value.length < schema.minItems) {
    errors.push({ path, message: `must have at least ${schema.minItems} items` });
  }
  if (typeof schema.maxItems === 'number' && value.length > schema.maxItems) {
    errors.push({ path, message: `must have at most ${schema.maxItems} items` });
  }
  if (schema.uniqueItems === true) {
    const duplicate = value.some((item, i) => value.slice(0, i).some((other) => deepEqual(item, other)));
    if (duplicate) errors.push({ path, message: 'must not contain duplicate items' });
  }
  if (schema.items && typeof schema.items === 'object') {
    value.forEach((item, i) => validateValue(item, schema.items, root, `${path}[${i}]`, errors, mode, depth + 1));
  }
}

function validateObject(value, schema, root, path, errors, mode, depth) {
  const properties = schema.properties || {};
  for (const key of schema.required || []) {
    if (Object.hasOwn(value, key)) continue;
    const prop = properties[key] ? deref(root, properties[key]) || {} : {};
    if (mode === 'request' && prop.readOnly === true) continue;
    if (mode === 'response' && prop.writeOnly === true) continue;
    errors.push({ path: `${path}.${key}`, message: 'is required' });
  }
  for (const [key, item] of Object.entries(value)) {
    if (Object.hasOwn(properties, key)) {
      validateValue(item, properties[key], root, `${path}.${key}`, errors, mode, depth + 1);
    } else if (schema.additionalProperties === false) {
      errors.push({ path: `${path}.${key}`, message: 'is not allowed' });
    } else if (schema.additionalProperties && typeof schema.additionalProperties === 'object') {
      validateValue(item, schema.additionalProperties, root, `${path}.${key}`, errors, mode, depth + 1);
    }
  }
  const count = Object.keys(value).length;
  if (typeof schema.minProperties === 'number' && count < schema.minProperties) {
    errors.push({ path, message: `must have at least ${schema.minProperties} properties` });
  }
  if (typeof schema.maxProperties === 'number' && count > schema.maxProperties) {
    errors.push({ path, message: `must have at most ${schema.maxProperties} properties` });
  }
}

// ---------------------------------------------------------------- parameter coercion

const INTEGER = /^-?\d+$/;
const NUMBER = /^-?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$/;

/** Turn a raw string (or list of strings) from a URL/header into the type the schema expects. */
export function coerce(raw, schemaIn, root, explode = true) {
  const schema = deref(root, schemaIn) || {};
  const options = (Array.isArray(schema.anyOf) && schema.anyOf.length ? schema.anyOf : null)
    ?? (Array.isArray(schema.oneOf) && schema.oneOf.length ? schema.oneOf : null);
  if (options) {
    for (const option of options) {
      const candidate = coerce(raw, option, root, explode);
      if (validateValue(candidate, option, root, '', [], 'request').length === 0) return candidate;
    }
    return Array.isArray(raw) ? raw[0] : raw;
  }
  if (Array.isArray(schema.allOf) && schema.allOf.length) {
    return coerce(raw, mergeAllOf(root, schema), root, explode);
  }
  const type = schemaType(schema);
  if (type === 'array') {
    let list = Array.isArray(raw) ? raw : [raw];
    if (list.length === 1 && explode === false) list = String(list[0]).split(',');
    return list.map((item) => coerce(item, schema.items || {}, root, true));
  }
  const value = Array.isArray(raw) ? raw[0] : raw;
  if (typeof value !== 'string') return value;
  if (type === 'integer' && INTEGER.test(value)) return Number(value);
  if (type === 'number' && NUMBER.test(value)) return Number(value);
  if (type === 'boolean' && (value === 'true' || value === 'false')) return value === 'true';
  if (type === 'null' && value === '') return null;
  return value;
}
