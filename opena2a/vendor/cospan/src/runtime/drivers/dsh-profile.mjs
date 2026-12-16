import fs from 'node:fs';
import path from 'node:path';
import { TARGET_EFFORTS } from '../targets/config.mjs';

// Desktop emits block mappings and sequences. Decode that subset and JSON flow values as data.
// Leave other YAML syntax (including Cordis expressions, anchors and block scalars) to dsh.
function parseScalar(text) {
  text = text.trim();
  try {
    return JSON.parse(text);
  } catch {}
  const quoted = /^('(?:[^']|'')*'|"(?:[^"\\]|\\.)*")(?:\s+#.*)?$/.exec(text);
  if (quoted) {
    if (text[0] === "'") return quoted[1].slice(1, -1).replaceAll("''", "'");
    try {
      return JSON.parse(quoted[1]);
    } catch {
      return undefined;
    }
  }
  const plain = text.replace(/(?:^|\s+)#.*$/, '').trim();
  if (!plain || /^[!&*|>{[\]}"'%@`]/.test(plain) || /:\s/.test(plain)) return undefined;
  if (plain !== text) return parseScalar(plain);
  return plain === '~' ? null : plain;
}

const ITEM = /^-(?:\s|$)/;
const FIELD = /^("(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[\w.$/-]+):(?:\s+(.*)|$)/;

// Split on siblings, keeping indented children (and YAML's unindented list values) together.
function parseBlock(lines) {
  const indent = lines[0].search(/\S/);
  const list = ITEM.test(lines[0].slice(indent));
  const items = [];
  const fields = [];
  for (let i = 0; i < lines.length;) {
    const head = lines[i++].slice(indent);
    const start = i;
    while (i < lines.length) {
      const depth = lines[i].search(/\S/);
      if (depth < indent || (depth === indent && (list || !ITEM.test(lines[i].trimStart())))) break;
      i++;
    }
    const children = lines.slice(start, i);
    if (list) {
      if (!ITEM.test(head)) return undefined;
      const rest = head.slice(1).trimStart();
      if (rest) children.unshift(' '.repeat(indent + head.length - rest.length) + rest);
      items.push(children.length ? parseBlock(children) : null);
      continue;
    }
    const field = FIELD.exec(head);
    if (!field) return lines.length === 1 ? parseScalar(head) : undefined;
    const key = parseScalar(field[1]);
    if (typeof key !== 'string') return undefined;
    const value = field[2]?.trim();
    if (!value || value.startsWith('#')) {
      fields.push([key, children.length ? parseBlock(children) : null]);
    } else {
      // Keep the key even when its value uses unsupported YAML (e.g. a multiline !!js ref).
      fields.push([key, children.length ? undefined : parseScalar(value)]);
    }
  }
  return list ? items : Object.fromEntries(fields);
}

function parsePatchList(raw) {
  try {
    const json = JSON.parse(raw);
    return Array.isArray(json) ? json : null;
  } catch {}
  const lines = raw
    .replace(/^\uFEFF/, '')
    .split(/\r?\n/)
    .filter((line) => !/^\s*(?:#.*)?$|^(?:---|\.\.\.)\s*$/.test(line));
  if (!lines.length) return [];
  const entries = parseBlock(lines);
  return Array.isArray(entries) ? entries : null;
}

export const NATIVE_DSH_EFFORTS = new Set(TARGET_EFFORTS.dsh.values);
const UNSAFE_TEXT = /!!js|[\r\n]|^\s*(?:[/\\]{2}|(?:basic|bearer)\s+\S+\s*$)/i;
const URL_TEXT = /:\/\/|^\s*(?:https?|file|data|javascript|ftp|wss?|mailto):/i;

function isIdentifier(value) {
  return (
    typeof value === 'string' &&
    value.trim().length > 0 &&
    !UNSAFE_TEXT.test(value) &&
    !URL_TEXT.test(value)
  );
}

function isSettings(value) {
  if (!value || typeof value !== 'object' || Object.hasOwn(value, '__jsExpr')) return false;
  const prototype = Object.getPrototypeOf(value);
  return prototype === Object.prototype || prototype === null;
}

function isRoutingURL(value) {
  // Credentials can appear in userinfo, query strings, or fragments.
  if (typeof value !== 'string' || UNSAFE_TEXT.test(value)) return false;
  if (!/^https?:\/\/[^/?#@\s\\]+(?:\/[^?#\s\\]*)?$/i.test(value)) return false;
  try {
    return Boolean(new URL(value).hostname);
  } catch {
    return false;
  }
}

// DSH resolves this name against its own credential store and launch environment.
const CREDENTIAL_REF = /^[A-Za-z_][A-Za-z0-9_]*$/;
const HEADERS_KEY = /^(?:(?:default|custom|extra|request)[-_]?)?headers$/i;
const INLINE_CREDENTIAL =
  /^(?:(?:x[-_]?)?api[-_]?key|(?:access|secret|private|signing|auth)[-_]?key|(?:access|refresh|auth|bearer|api|session|id)?[-_]?token|(?:client|api|app|signing)?[-_]?secret|(?:custom[-_]?)?credentials?|pass(?:word|phrase)|authorization|bearer|cookie)$/i;
const UNSAFE_OBJECT_KEY = /^(?:__proto__|constructor|prototype|__jsExpr)$/i;
const RESERVED_METADATA_KEY = /^(?:baseURL|apiKeyEnv)$/i;

function credentialBindingError(config, baseURL) {
  if (Object.hasOwn(config, 'apiKeyEnv')) {
    if (typeof config.apiKeyEnv !== 'string' || !CREDENTIAL_REF.test(config.apiKeyEnv)) {
      return 'Cannot inherit DSH provider: apiKeyEnv must be a literal environment-variable name.';
    }
    if (Object.hasOwn(config, 'baseURL') && !baseURL) {
      return 'Cannot inherit DSH provider: baseURL cannot be preserved with apiKeyEnv.';
    }
  }
  // Custom headers can supply authentication under any name, including on a default endpoint.
  const hasHeaders = Object.entries(config).some(
    ([key, value]) => HEADERS_KEY.test(key) && (!isSettings(value) || Object.keys(value).length > 0)
  );
  if (hasHeaders || Object.keys(config).some((key) => INLINE_CREDENTIAL.test(key))) {
    return (
      'Cannot inherit DSH provider with inline credentials or custom headers. ' +
      'Use a literal apiKeyEnv reference or configure the provider in the headless profile.'
    );
  }
  if (Object.hasOwn(config, 'baseURL') && !baseURL) {
    return 'Cannot inherit DSH provider: the configured baseURL cannot be preserved safely.';
  }
  return null;
}

function isSafeMetadataKey(key) {
  return (
    isIdentifier(key) &&
    !UNSAFE_OBJECT_KEY.test(key) &&
    !HEADERS_KEY.test(key) &&
    !RESERVED_METADATA_KEY.test(key) &&
    !INLINE_CREDENTIAL.test(key)
  );
}

function sanitizeSafeData(value) {
  if (value === null || typeof value === 'boolean' || Number.isFinite(value)) return value;
  if (typeof value === 'string') {
    if (UNSAFE_TEXT.test(value) || (URL_TEXT.test(value) && !isRoutingURL(value))) return undefined;
    return value;
  }
  if (Array.isArray(value)) {
    const items = value.map(sanitizeSafeData).filter((item) => item !== undefined);
    return items.length || !value.length ? items : undefined;
  }
  if (!isSettings(value)) return undefined;
  const entries = Object.entries(value);
  const safe = [];
  for (const [key, item] of entries) {
    if (!isSafeMetadataKey(key)) continue;
    const sanitized = sanitizeSafeData(item);
    if (sanitized !== undefined) safe.push([key, sanitized]);
  }
  return safe.length || !entries.length ? Object.fromEntries(safe) : undefined;
}

function providerRouting(config, provider, selectedProvider) {
  if (!isSettings(config)) return {};
  const baseURL = isRoutingURL(config.baseURL) ? config.baseURL : undefined;
  const error = credentialBindingError(config, baseURL);
  if (error) {
    // If the native profile could not resolve its provider, this route might still be selected.
    if (!selectedProvider || provider === selectedProvider) throw new Error(error);
    return null;
  }
  const route = sanitizeSafeData(config) || {};
  if (baseURL) route.baseURL = baseURL;
  if (Object.hasOwn(config, 'apiKeyEnv')) route.apiKeyEnv = config.apiKeyEnv;
  if (!isIdentifier(route.api)) delete route.api;
  const models = Array.isArray(route.models)
    ? route.models.filter(
        (model) => isSettings(model) && Object.hasOwn(model, 'id') && isIdentifier(model.id)
      )
    : [];
  if (models.length) route.models = models;
  else delete route.models;
  return route;
}

function routingConfig(id, config, selectedProvider) {
  if (id === 'agent-default-model') {
    const model = modelFromDshConfig(config);
    if (!model) return {};
    if (NATIVE_DSH_EFFORTS.has(config.reasoningEffort)) {
      model.reasoningEffort = config.reasoningEffort;
    }
    return model;
  }
  // The official adapter registers deepseek-official under the llm-deepseek plugin id.
  if (id !== 'llm-pi-ai') {
    const provider = id === 'llm-deepseek' ? 'deepseek-official' : id.slice('llm-'.length);
    return providerRouting(config, provider, selectedProvider);
  }
  const providers = [];
  if (isSettings(config) && isSettings(config.providers)) {
    for (const [provider, value] of Object.entries(config.providers)) {
      if (!isIdentifier(provider) || UNSAFE_OBJECT_KEY.test(provider)) continue;
      const settings = providerRouting(value, provider, selectedProvider);
      if (settings && Object.keys(settings).length) providers.push([provider, settings]);
    }
  }
  return providers.length ? { providers: Object.fromEntries(providers) } : {};
}

export function inheritedDshPatch(entry, selectedProvider) {
  const config = routingConfig(entry.id, entry.config, selectedProvider);
  if (!config) return null;
  const patch = { id: entry.id };
  if (Object.keys(config).length) patch.config = config;
  if (typeof entry.disabled === 'boolean') patch.disabled = entry.disabled;
  return patch.config || patch.disabled !== undefined ? patch : null;
}

// Keep selectors even when there is no safe config to copy: an explicit id owns its whole entry.
function indexProfile(entries, explicit) {
  if (!entries) return null;
  const indexed = new Map();
  for (const entry of entries) {
    if (Array.isArray(entry?.insert)) {
      if (explicit) {
        for (const [id, item] of indexProfile(entry.insert, false)) indexed.set(id, item);
      }
      continue;
    }
    if (typeof entry?.id !== 'string') {
      if (explicit) return null;
      continue;
    }
    const { id } = entry;
    if (id !== 'agent-default-model' && !(id.startsWith('llm-') && isIdentifier(id))) continue;
    const patch = indexed.get(id) || { id };
    if (Object.hasOwn(entry, 'config')) patch.config = entry.config;
    if (typeof entry.disabled === 'boolean') patch.disabled = entry.disabled;
    indexed.set(id, patch);
  }
  return indexed;
}

export function readDshProfilePatch(home, profile) {
  const dir = profile ? path.join(home, 'profiles', profile) : home;
  try {
    const entries = parsePatchList(fs.readFileSync(path.join(dir, 'cordis.patch.yml'), 'utf8'));
    return indexProfile(entries, !profile || profile === 'headless');
  } catch (error) {
    return error.code === 'ENOENT' ? undefined : null;
  }
}

export function modelFromDshConfig(config) {
  if (!isSettings(config)) return null;
  const { provider, model } = config;
  if (!isIdentifier(provider) || !isIdentifier(model)) return null;
  return { provider, model };
}

export function extractDshAgentDefaultModelFromText(text) {
  const entries = parsePatchList(String(text || ''));
  const entry = entries?.findLast((item) => item?.id === 'agent-default-model');
  return modelFromDshConfig(entry?.config);
}
