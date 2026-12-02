// Generates realistic fake data from a JSON Schema.
//
// The algorithm is mirrored line-for-line in python/mockserver/generate.py:
// same rules, same order of random draws, so the same seed produces the same
// data in both implementations. Keep them in sync.

import { CITIES, COMPANIES, COUNTRIES, CURRENCIES, FIRST_NAMES, LAST_NAMES, STATUSES, STREETS, WORDS } from './data.js';
import { clone, deref, isNullSchema, mergeAllOf, schemaType } from './schema.js';

const MAX_DEPTH = 12;
const BASE_TIME_MS = Date.UTC(2024, 0, 1);
const ID_NAME = /(Id|_id|-id|ID)$/;

/**
 * @param {object} schema
 * @param {{root: object, rng: import('./prng.js').Rng, direction: 'request'|'response'}} ctx
 * @returns {unknown} the value, or undefined when it must be omitted (recursion cut-off)
 */
export function generate(schema, ctx, name = '', depth = 0, stack = []) {
  if (schema === null || typeof schema !== 'object') return null;

  if (typeof schema.$ref === 'string') {
    if (stack.includes(schema.$ref) || depth > MAX_DEPTH) return undefined;
    return generate(deref(ctx.root, schema), ctx, name, depth + 1, [...stack, schema.$ref]);
  }
  if ('const' in schema) return clone(schema.const);
  if ('example' in schema) return clone(schema.example);
  if (Array.isArray(schema.examples) && schema.examples.length) return clone(schema.examples[0]);
  if (Array.isArray(schema.enum) && schema.enum.length) return clone(ctx.rng.pick(schema.enum));
  if (Array.isArray(schema.allOf) && schema.allOf.length) {
    return generate(mergeAllOf(ctx.root, schema), ctx, name, depth + 1, stack);
  }
  const alternatives = nonEmpty(schema.oneOf) ?? nonEmpty(schema.anyOf);
  if (alternatives) {
    const choice = alternatives.find((s) => !isNullSchema(deref(ctx.root, s))) ?? alternatives[0];
    return generate(choice, ctx, name, depth + 1, stack);
  }

  switch (schemaType(schema)) {
    case 'object':
      return generateObject(schema, ctx, depth, stack);
    case 'array':
      return generateArray(schema, ctx, name, depth, stack);
    case 'integer':
      return generateInteger(schema, ctx.rng, name);
    case 'number':
      return generateNumber(schema, ctx.rng, name);
    case 'boolean':
      return ctx.rng.bool();
    case 'null':
      return null;
    default:
      return generateString(schema, ctx.rng, name);
  }
}

function nonEmpty(list) {
  return Array.isArray(list) && list.length ? list : null;
}

function generateObject(schema, ctx, depth, stack) {
  const out = {};
  const properties = schema.properties || {};
  for (const [key, sub] of Object.entries(properties)) {
    const resolved = deref(ctx.root, sub) || {};
    if (ctx.direction === 'response' && resolved.writeOnly === true) continue;
    if (ctx.direction === 'request' && resolved.readOnly === true) continue;
    const value = generate(sub, ctx, key, depth + 1, stack);
    if (value !== undefined) out[key] = value;
  }
  const extra = schema.additionalProperties;
  if (Object.keys(properties).length === 0 && extra && typeof extra === 'object') {
    for (let i = 1; i <= 2; i += 1) {
      const value = generate(extra, ctx, '', depth + 1, stack);
      if (value !== undefined) out[`additionalProp${i}`] = value;
    }
  }
  return out;
}

function singular(name) {
  if (name.endsWith('ies') && name.length > 3) return `${name.slice(0, -3)}y`;
  if (name.endsWith('s') && name.length > 1) return name.slice(0, -1);
  return name;
}

function generateArray(schema, ctx, name, depth, stack) {
  let low = schema.minItems ?? 1;
  let high = schema.maxItems ?? low + 2;
  if (high < low) high = low;
  low = Math.max(low, Math.min(1, high));
  const count = ctx.rng.int(low, high);
  const items = schema.items && typeof schema.items === 'object' ? schema.items : {};
  const itemName = singular(name);
  const out = [];
  const seen = new Set();
  let attempts = 0;
  while (out.length < count && attempts < count * 5) {
    attempts += 1;
    const value = generate(items, ctx, itemName, depth + 1, stack);
    if (value === undefined) break;
    if (schema.uniqueItems === true) {
      const key = JSON.stringify(value);
      if (seen.has(key)) continue;
      seen.add(key);
    }
    out.push(value);
  }
  return out;
}

// ---------------------------------------------------------------- numbers

function numericRange(schema, defaults, step) {
  let low = typeof schema.minimum === 'number' ? schema.minimum : null;
  let high = typeof schema.maximum === 'number' ? schema.maximum : null;
  if (schema.exclusiveMinimum === true) {
    if (low !== null) low += step;
  } else if (typeof schema.exclusiveMinimum === 'number') {
    low = schema.exclusiveMinimum + step;
  }
  if (schema.exclusiveMaximum === true) {
    if (high !== null) high -= step;
  } else if (typeof schema.exclusiveMaximum === 'number') {
    high = schema.exclusiveMaximum - step;
  }
  if (low === null && high === null) {
    low = defaults[0];
    high = defaults[1];
  } else if (low === null) {
    low = Math.min(defaults[0], high);
  } else if (high === null) {
    high = Math.max(defaults[1], low);
  }
  if (high < low) high = low;
  return [low, high];
}

function integerDefaults(name) {
  const n = normalize(name);
  if (n === 'id' || ID_NAME.test(name)) return [1, 1000];
  if (n === 'age') return [18, 80];
  if (n === 'year') return [1990, 2026];
  if (['count', 'total', 'quantity', 'qty', 'stock', 'totalcount'].includes(n)) return [0, 100];
  if (n === 'page') return [1, 10];
  if (['limit', 'size', 'pagesize', 'perpage'].includes(n)) return [10, 50];
  if (['rating', 'stars'].includes(n)) return [1, 5];
  if (n === 'port') return [1024, 65535];
  if (['price', 'amount', 'cost'].includes(n)) return [1, 500];
  return [1, 100];
}

function numberDefaults(name) {
  const n = normalize(name);
  if (['price', 'amount', 'cost', 'total', 'subtotal', 'balance', 'salary', 'fee'].includes(n)) return [1, 500];
  if (n === 'lat' || n === 'latitude') return [-90, 90];
  if (['lng', 'lon', 'long', 'longitude'].includes(n)) return [-180, 180];
  if (['rating', 'score'].includes(n)) return [0, 5];
  if (['percent', 'percentage', 'rate', 'discount'].includes(n)) return [0, 100];
  return [0, 1000];
}

function generateInteger(schema, rng, name) {
  let [low, high] = numericRange(schema, integerDefaults(name), 1);
  low = Math.ceil(low);
  high = Math.floor(high);
  if (high < low) high = low;
  let value = rng.int(low, high);
  const step = schema.multipleOf;
  if (typeof step === 'number' && step > 0) {
    value = Math.floor(value / step + 0.5) * step;
    if (value > high) value -= step;
    if (value < low) value += step;
  }
  return value;
}

function generateNumber(schema, rng, name) {
  const [low, high] = numericRange(schema, numberDefaults(name), 0.01);
  let value = low + rng.next() * (high - low);
  value = Math.floor(value * 100 + 0.5) / 100;
  if (value > high) value = high;
  if (value < low) value = low;
  const step = schema.multipleOf;
  if (typeof step === 'number' && step > 0) {
    value = Math.floor(value / step + 0.5) * step;
    value = Math.floor(value * 1e6 + 0.5) / 1e6;
  }
  return value;
}

// ---------------------------------------------------------------- strings

function normalize(name) {
  return String(name || '').toLowerCase().replace(/[^a-z0-9]/g, '');
}

function words(rng, count) {
  const out = [];
  for (let i = 0; i < count; i += 1) out.push(rng.pick(WORDS));
  return out.join(' ');
}

function capitalize(text) {
  return text ? text[0].toUpperCase() + text.slice(1) : text;
}

function sentence(rng, count) {
  return `${capitalize(words(rng, count))}.`;
}

function hex(rng, length) {
  let out = '';
  for (let i = 0; i < length; i += 1) out += rng.int(0, 15).toString(16);
  return out;
}

export function uuid(rng) {
  const bytes = [];
  for (let i = 0; i < 16; i += 1) bytes.push(rng.int(0, 255));
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const h = bytes.map((b) => b.toString(16).padStart(2, '0')).join('');
  return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}`;
}

export function isoDateTime(rng) {
  const days = rng.int(0, 729);
  const seconds = rng.int(0, 86399);
  const ms = BASE_TIME_MS + days * 86400000 + seconds * 1000;
  return `${new Date(ms).toISOString().slice(0, 19)}Z`;
}

function email(rng) {
  return `${rng.pick(FIRST_NAMES)}.${rng.pick(LAST_NAMES)}${rng.int(1, 99)}@example.com`.toLowerCase();
}

function base64(text) {
  return Buffer.from(text, 'utf8').toString('base64');
}

function stringByFormat(format, rng) {
  switch (format) {
    case 'date-time':
      return isoDateTime(rng);
    case 'date':
      return isoDateTime(rng).slice(0, 10);
    case 'time':
      return isoDateTime(rng).slice(11, 19);
    case 'email':
      return email(rng);
    case 'uuid':
      return uuid(rng);
    case 'uri':
    case 'url':
    case 'uri-reference':
      return `https://example.com/${rng.pick(WORDS)}`;
    case 'hostname':
      return `${rng.pick(WORDS)}.example.com`;
    case 'ipv4':
      return [rng.int(1, 254), rng.int(0, 255), rng.int(0, 255), rng.int(1, 254)].join('.');
    case 'ipv6': {
      const groups = [];
      for (let i = 0; i < 8; i += 1) groups.push(rng.int(0, 65535).toString(16));
      return groups.join(':');
    }
    case 'byte':
      return base64(rng.pick(WORDS));
    case 'binary':
      return '';
    case 'password':
      return `${rng.pick(WORDS)}-${rng.int(1000, 9999)}!`;
    default:
      return null;
  }
}

const NAME_KEYS = ['name', 'fullname', 'displayname'];
const FIRST_KEYS = ['firstname', 'givenname'];
const LAST_KEYS = ['lastname', 'surname', 'familyname'];
const USERNAME_KEYS = ['username', 'login', 'handle', 'nickname'];
const STREET_KEYS = ['street', 'address', 'addressline1', 'line1'];
const ZIP_KEYS = ['zip', 'zipcode', 'postalcode', 'postcode'];
const COMPANY_KEYS = ['company', 'organization', 'organisation', 'org', 'employer', 'publisher'];
const TITLE_KEYS = ['title', 'subject', 'headline'];
const TEXT_KEYS = ['description', 'summary', 'bio', 'body', 'content', 'comment', 'message', 'text', 'notes', 'note', 'details'];
const IMAGE_KEYS = ['avatar', 'image', 'photo', 'picture', 'thumbnail', 'icon', 'logo', 'imageurl', 'avatarurl', 'photourl', 'cover', 'coverurl'];
const URL_KEYS = ['url', 'website', 'link', 'href', 'homepage', 'uri'];
const TOKEN_KEYS = ['token', 'accesstoken', 'refreshtoken', 'apikey', 'secret', 'idtoken'];
const LANG_KEYS = ['language', 'lang', 'locale'];
const DATE_KEYS = ['date', 'timestamp', 'createdat', 'updatedat'];
const DATE_NAME = /(At|_at|Date|_date)$/;

function stringByName(name, rng) {
  const n = normalize(name);
  if (!n) return null;
  if (n === 'id' || n === 'uuid' || ID_NAME.test(name)) return uuid(rng);
  if (NAME_KEYS.includes(n)) return `${rng.pick(FIRST_NAMES)} ${rng.pick(LAST_NAMES)}`;
  if (FIRST_KEYS.includes(n)) return rng.pick(FIRST_NAMES);
  if (LAST_KEYS.includes(n)) return rng.pick(LAST_NAMES);
  if (USERNAME_KEYS.includes(n)) return `${rng.pick(FIRST_NAMES).toLowerCase()}${rng.int(1, 99)}`;
  if (n.includes('email')) return email(rng);
  if (n.includes('phone') || n === 'mobile' || n === 'tel') return `+1-555-${rng.int(100, 999)}-${rng.int(1000, 9999)}`;
  if (n === 'city') return rng.pick(CITIES);
  if (n === 'country') return rng.pick(COUNTRIES);
  if (STREET_KEYS.includes(n)) return `${rng.int(1, 9999)} ${rng.pick(STREETS)}`;
  if (ZIP_KEYS.includes(n)) return String(rng.int(10000, 99999));
  if (COMPANY_KEYS.includes(n)) return rng.pick(COMPANIES);
  if (TITLE_KEYS.includes(n)) return capitalize(words(rng, 3));
  if (TEXT_KEYS.includes(n)) return sentence(rng, 8);
  if (IMAGE_KEYS.includes(n)) return `https://picsum.photos/seed/${rng.pick(WORDS)}/400`;
  if (URL_KEYS.includes(n)) return `https://example.com/${rng.pick(WORDS)}`;
  if (n === 'color' || n === 'colour') return `#${rng.int(0, 0xffffff).toString(16).padStart(6, '0')}`;
  if (n === 'currency') return rng.pick(CURRENCIES);
  if (n === 'tokentype') return 'Bearer';
  if (TOKEN_KEYS.includes(n)) return hex(rng, 32);
  if (n === 'slug') return `${rng.pick(WORDS)}-${rng.pick(WORDS)}`;
  if (n === 'status') return rng.pick(STATUSES);
  if (LANG_KEYS.includes(n)) return 'en';
  if (n === 'isbn') return `978-${rng.int(0, 9)}-${rng.int(100, 999)}-${rng.int(10000, 99999)}-${rng.int(0, 9)}`;
  if (DATE_NAME.test(name) || DATE_KEYS.includes(n)) return isoDateTime(rng);
  if (n === 'password') return `${rng.pick(WORDS)}-${rng.int(1000, 9999)}!`;
  return null;
}

function generateString(schema, rng, name) {
  let value = stringByFormat(schema.format, rng);
  if (value === null) value = stringByName(name, rng);
  if (value === null) {
    const count = rng.int(1, 3);
    value = words(rng, count);
  }
  const min = typeof schema.minLength === 'number' ? schema.minLength : 0;
  while (value.length < min) value += (value ? ' ' : '') + rng.pick(WORDS);
  if (typeof schema.maxLength === 'number' && value.length > schema.maxLength) {
    value = value.slice(0, schema.maxLength);
  }
  return value;
}
