import { isDeepStrictEqual } from 'node:util';

const OPEN_TAG = '<cospan-json>';
const CLOSE_TAG = '</cospan-json>';
const OPEN_TAG_RE = /<cospan-json>/giu;
const CLOSE_TAG_RE = /<\/cospan-json>/iu;
const FENCE_REGEX = /```(?:json)?\s*\r?\n([\s\S]*?)```/giu;

const SUPPORTED_SCHEMA_KEYWORDS = new Set([
  'type',
  'const',
  'enum',
  'required',
  'properties',
  'additionalProperties',
  'items',
  'minItems',
  'maxItems',
  'minLength',
  'maxLength',
  'pattern',
  'minimum',
  'maximum',
  'description',
  'title',
  'default',
  'examples',
  '$schema',
  '$id',
  '$comment',
]);

export function appendSchemaInstruction(prompt, schema) {
  if (schema == null || (typeof schema !== 'object' && typeof schema !== 'boolean')) return prompt;
  const schemaText = JSON.stringify(schema);
  return (
    `${prompt}\n\n[Structured Output Contract]\n` +
    `Conclude your response with a valid JSON value wrapped inside ${OPEN_TAG} and ${CLOSE_TAG} ` +
    `tags that strictly conforms to this JSON Schema:\n${schemaText}`
  );
}

function tryParseJson(candidate) {
  const trimmed = String(candidate || '').trim();
  if (!trimmed) return { ok: false, value: null };
  try {
    return { ok: true, value: JSON.parse(trimmed) };
  } catch {
    return { ok: false, value: null };
  }
}

export function extractStructuredJson(text) {
  const raw = String(text || '');
  const openMatches = [...raw.matchAll(OPEN_TAG_RE)];
  if (openMatches.length > 0) {
    const lastOpen = openMatches.at(-1);
    const tail = raw.slice(lastOpen.index + lastOpen[0].length);
    const closeIdx = tail.search(CLOSE_TAG_RE);
    if (closeIdx === -1) return { ok: false, value: null };
    return tryParseJson(tail.slice(0, closeIdx));
  }

  const fencedMatches = [...raw.matchAll(FENCE_REGEX)];
  for (let i = fencedMatches.length - 1; i >= 0; i--) {
    const parsed = tryParseJson(fencedMatches[i][1]);
    if (parsed.ok) return parsed;
  }

  return tryParseJson(raw);
}

function matchesPrimitiveType(value, expectedType) {
  if (expectedType === 'null') return value === null;
  if (expectedType === 'array') return Array.isArray(value);
  if (expectedType === 'integer') return Number.isInteger(value);
  if (expectedType === 'number') return typeof value === 'number' && Number.isFinite(value);
  if (expectedType === 'object') {
    return value !== null && typeof value === 'object' && !Array.isArray(value);
  }
  return typeof value === expectedType;
}

function validateSchemaDefinitionNode(schema, path, errors) {
  if (schema === true || schema === false) return;
  if (!schema || typeof schema !== 'object' || Array.isArray(schema)) {
    errors.push(`${path}: invalid schema definition`);
    return;
  }
  for (const key of Object.keys(schema)) {
    if (!SUPPORTED_SCHEMA_KEYWORDS.has(key)) {
      errors.push(`${path}: unsupported schema keyword "${key}"`);
    }
  }
  if (
    schema.properties &&
    typeof schema.properties === 'object' &&
    !Array.isArray(schema.properties)
  ) {
    for (const [k, sub] of Object.entries(schema.properties)) {
      validateSchemaDefinitionNode(sub, `${path}.properties.${k}`, errors);
    }
  }
  if (schema.additionalProperties !== undefined) {
    validateSchemaDefinitionNode(
      schema.additionalProperties,
      `${path}.additionalProperties`,
      errors
    );
  }
  if (schema.items !== undefined) {
    validateSchemaDefinitionNode(schema.items, `${path}.items`, errors);
  }
}

export function validateSchemaDefinition(schema) {
  if (schema === null || schema === undefined) return;
  const errors = [];
  validateSchemaDefinitionNode(schema, '$', errors);
  if (errors.length > 0) {
    throw new Error(`Invalid schema definition (${errors.join('; ')})`);
  }
}

function checkAllowedTypes(value, schemaType, path, errors) {
  if (!schemaType) return true;
  const allowed = Array.isArray(schemaType) ? schemaType : [schemaType];
  if (allowed.some((t) => matchesPrimitiveType(value, t))) return true;
  errors.push(`${path}: expected type ${allowed.join('|')}`);
  return false;
}

function validateStringConstraints(value, schema, path, errors) {
  if (typeof schema.minLength === 'number' && value.length < schema.minLength) {
    errors.push(`${path}: expected string length >= ${schema.minLength}`);
  }
  if (typeof schema.maxLength === 'number' && value.length > schema.maxLength) {
    errors.push(`${path}: expected string length <= ${schema.maxLength}`);
  }
  if (typeof schema.pattern === 'string') {
    let regex;
    try {
      regex = new RegExp(schema.pattern, 'u');
    } catch {
      errors.push(`${path}: invalid schema pattern ${JSON.stringify(schema.pattern)}`);
      return;
    }
    if (!regex.test(value)) {
      errors.push(`${path}: string does not match pattern ${JSON.stringify(schema.pattern)}`);
    }
  }
}

function validateNumberConstraints(value, schema, path, errors) {
  if (typeof schema.minimum === 'number' && value < schema.minimum) {
    errors.push(`${path}: expected value >= ${schema.minimum}`);
  }
  if (typeof schema.maximum === 'number' && value > schema.maximum) {
    errors.push(`${path}: expected value <= ${schema.maximum}`);
  }
}

function validateAdditionalFields(value, props, addl, path, errors) {
  const isSchemaObj = Boolean(addl && typeof addl === 'object' && !Array.isArray(addl));
  if (addl !== false && !isSchemaObj) return;
  for (const key of Object.keys(value)) {
    if (Object.hasOwn(props, key)) continue;
    if (addl === false) errors.push(`${path}.${key}: unexpected property`);
    else validateSchemaNode(value[key], addl, `${path}.${key}`, errors);
  }
}

function validateObjectFields(value, schema, path, errors) {
  if (Array.isArray(schema.required)) {
    for (const reqKey of schema.required) {
      if (!Object.hasOwn(value, reqKey) || value[reqKey] === undefined) {
        errors.push(`${path}.${reqKey}: missing required property`);
      }
    }
  }
  const props = schema.properties && typeof schema.properties === 'object' ? schema.properties : {};
  for (const [key, propSchema] of Object.entries(props)) {
    if (Object.hasOwn(value, key) && value[key] !== undefined) {
      validateSchemaNode(value[key], propSchema, `${path}.${key}`, errors);
    }
  }
  validateAdditionalFields(value, props, schema.additionalProperties, path, errors);
}

function validateArrayItems(value, schema, path, errors) {
  if (typeof schema.minItems === 'number' && value.length < schema.minItems) {
    errors.push(`${path}: expected at least ${schema.minItems} item(s)`);
  }
  if (typeof schema.maxItems === 'number' && value.length > schema.maxItems) {
    errors.push(`${path}: expected at most ${schema.maxItems} item(s)`);
  }
  if (schema.items !== undefined) {
    for (let i = 0; i < value.length; i++) {
      validateSchemaNode(value[i], schema.items, `${path}[${i}]`, errors);
    }
  }
}

// Zero-dep JSON Schema subset; definitions are validated up front via validateSchemaDefinition.
function validateSchemaNode(value, schema, path, errors) {
  if (schema === true) return;
  if (schema === false) {
    errors.push(`${path}: value is disallowed by false schema`);
    return;
  }
  if (!schema || typeof schema !== 'object' || Array.isArray(schema)) return;
  if (!checkAllowedTypes(value, schema.type, path, errors)) return;
  if (Object.hasOwn(schema, 'const') && !isDeepStrictEqual(value, schema.const)) {
    errors.push(`${path}: expected constant ${JSON.stringify(schema.const)}`);
  }
  if (
    Array.isArray(schema.enum) &&
    !schema.enum.some((candidate) => isDeepStrictEqual(value, candidate))
  ) {
    errors.push(`${path}: expected one of ${JSON.stringify(schema.enum)}`);
  }
  if (typeof value === 'string') validateStringConstraints(value, schema, path, errors);
  if (typeof value === 'number') validateNumberConstraints(value, schema, path, errors);
  if (matchesPrimitiveType(value, 'object')) validateObjectFields(value, schema, path, errors);
  if (Array.isArray(value)) validateArrayItems(value, schema, path, errors);
}

export function validateJsonSchema(value, schema) {
  const errors = [];
  validateSchemaDefinitionNode(schema, '$', errors);
  if (errors.length === 0) validateSchemaNode(value, schema, '$', errors);
  return { ok: errors.length === 0, errors };
}

export function buildSchemaRepairPrompt(schema, errors) {
  const detail = errors.length ? errors.join('; ') : 'missing or invalid JSON payload';
  return (
    `Your previous response did not include valid structured JSON (${detail}).\n` +
    `Reply ONLY with ${OPEN_TAG}...${CLOSE_TAG} conforming to:\n${JSON.stringify(schema)}`
  );
}
