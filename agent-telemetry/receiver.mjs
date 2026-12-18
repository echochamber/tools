#!/usr/bin/env node
// Local cross-harness OTLP/HTTP JSON receiver for Claude Code, Codex, and Antigravity.
// Listens on 127.0.0.1:4320, appends normalized privacy-safe telemetry lines to
// ~/.local/share/agent-telemetry/events.jsonl, and optionally forwards configured
// projects to a separate OTLP endpoint.
//
// Zero external dependencies (Node 20+ stdlib only).
// Usage:
//   node receiver.mjs [--config <file>] [--output <file>] [--port <n>] [--host <addr>]

import { appendFileSync, existsSync, mkdirSync, readFileSync, realpathSync } from 'node:fs';
import { createServer } from 'node:http';
import { homedir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parseArgs as nodeParseArgs } from 'node:util';
import { gunzipSync } from 'node:zlib';

const here = dirname(fileURLToPath(import.meta.url));
const DEFAULT_USER_CONFIG = join(homedir(), '.config', 'agent-telemetry', 'config.json');

function expandHome(p) {
  if (typeof p !== 'string') return p;
  if (p === '~') return homedir();
  if (p.startsWith('~/')) return join(homedir(), p.slice(2));
  return p;
}

export function loadSettings(configPath = null, overrides = {}, { userConfigPath = DEFAULT_USER_CONFIG } = {}) {
  const base = JSON.parse(readFileSync(join(here, 'config.json'), 'utf8'));
  let file = {};
  if (configPath) {
    file = JSON.parse(readFileSync(configPath, 'utf8'));
  } else if (userConfigPath && existsSync(userConfigPath)) {
    file = JSON.parse(readFileSync(userConfigPath, 'utf8'));
  }
  const s = { ...base, ...file };
  for (const [k, v] of Object.entries(overrides)) {
    if (v !== undefined) s[k] = v;
  }
  s.port = Number(s.port);
  if (!Number.isInteger(s.port) || s.port < 0 || s.port > 65535) {
    throw new Error(`port must be 0 to 65535, not ${s.port}`);
  }
  if (typeof s.output !== 'string' || !s.output) {
    throw new Error('output (the JSONL file to append to) must be set');
  }
  s.output = resolve(expandHome(s.output));
  s.forward_projects = Array.isArray(s.forward_projects) ? s.forward_projects : [];
  s.store_forwarded = Boolean(s.store_forwarded);
  return s;
}

function plain(v) {
  if (!v || typeof v !== 'object') return null;
  if ('stringValue' in v) return v.stringValue;
  if ('intValue' in v) return Number(v.intValue);
  if ('doubleValue' in v) return Number(v.doubleValue);
  if ('boolValue' in v) return Boolean(v.boolValue);
  return null;
}

const attrs = (list) =>
  Object.fromEntries(
    (Array.isArray(list) ? list : [])
      .filter((a) => a && typeof a.key === 'string')
      .map((a) => [a.key, plain(a.value)]),
  );

const count = (v) => (Number.isFinite(Number(v)) && Number(v) >= 0 ? Number(v) : 0);
const numberOrNull = (v) => (v == null || v === '' || !Number.isFinite(Number(v)) ? null : Number(v));
const stringOrNull = (v) => (v == null || v === '' ? null : String(v));
const boolOrNull = (v) => {
  if (typeof v === 'boolean') return v;
  if (v === 'true' || v === 1 || v === '1') return true;
  if (v === 'false' || v === 0 || v === '0') return false;
  return null;
};

function timeOf(record, a) {
  for (const k of ['event.timestamp', 'ts', 'created_at']) {
    if (typeof a[k] === 'string' && !Number.isNaN(Date.parse(a[k]))) {
      return new Date(a[k]).toISOString();
    }
  }
  for (const k of ['timeUnixNano', 'observedTimeUnixNano']) {
    const ns = Number(record?.[k]);
    if (ns > 0) return new Date(ns / 1e6).toISOString();
  }
  return new Date().toISOString();
}

function normalizeClaudeApiRequest(record, a) {
  const tokens = {
    input: count(a.input_tokens),
    cache_write: count(a.cache_creation_tokens),
    cache_read: count(a.cache_read_tokens),
    output: count(a.output_tokens),
  };
  if (a.cache_creation_5m_tokens != null || a.cache_creation_1h_tokens != null) {
    tokens.cache_write_5m = count(a.cache_creation_5m_tokens);
    tokens.cache_write_1h = count(a.cache_creation_1h_tokens);
  }
  const ms = numberOrNull(a.duration_ms);
  return {
    ts: timeOf(record, a),
    source: 'claude',
    kind: 'api_request',
    session: stringOrNull(a['session.id']),
    model: stringOrNull(a.model),
    effort: stringOrNull(a.effort),
    query_source: stringOrNull(a.query_source),
    agent_id: stringOrNull(a.agent_id),
    parent_agent_id: stringOrNull(a.parent_agent_id),
    request_id: stringOrNull(a.request_id),
    prompt_id: stringOrNull(a['prompt.id']),
    project: stringOrNull(a.project),
    tokens,
    cost_usd: numberOrNull(a.cost_usd),
    seconds: ms == null ? null : ms / 1000,
    ttft_ms: numberOrNull(a.ttft_ms),
  };
}

function normalizeClaudeToolResult(record, a) {
  // Privacy invariant: never record tool_parameters, tool_input, or tool output text.
  return {
    ts: timeOf(record, a),
    source: 'claude',
    kind: 'tool_result',
    session: stringOrNull(a['session.id']),
    prompt_id: stringOrNull(a['prompt.id']),
    tool_name: stringOrNull(a.tool_name),
    success: boolOrNull(a.success ?? a.tool_result_success),
    duration_ms: numberOrNull(a.duration_ms ?? a.tool_duration_ms),
    result_size_bytes: numberOrNull(a.tool_result_size_bytes),
    decision: stringOrNull(a.decision),
    decision_source: stringOrNull(a.decision_source),
    project: stringOrNull(a.project),
  };
}

function normalizeCodexApiRequest(record, a) {
  const input = count(a.input_token_count ?? a.input_tokens);
  const cacheRead = count(a.cached_token_count ?? a.cache_read_tokens);
  const output = count(a.output_token_count ?? a.output_tokens);
  const reasoning = count(a.reasoning_token_count);
  const toolTokens = count(a.tool_token_count);
  const ms = numberOrNull(a.duration_ms);
  return {
    ts: timeOf(record, a),
    source: 'codex',
    kind: 'api_request',
    session: stringOrNull(a['conversation.id'] ?? a['session.id'] ?? a['thread.id']),
    model: stringOrNull(a.model ?? a['gen_ai.request.model'] ?? a['gen_ai.response.model']),
    effort: stringOrNull(a.reasoning_effort ?? a.effort),
    query_source: stringOrNull(a['event.kind'] ?? a.query_source ?? 'codex'),
    agent_id: stringOrNull(a.agent_id),
    parent_agent_id: stringOrNull(a.parent_agent_id),
    request_id: stringOrNull(a.request_id ?? a.response_id ?? a['event.sequence']),
    prompt_id: stringOrNull(a['prompt.id'] ?? a.turn_id),
    project: stringOrNull(a.project),
    tokens: {
      input,
      cache_write: 0,
      cache_read: cacheRead,
      output,
      ...(reasoning > 0 ? { reasoning } : {}),
      ...(toolTokens > 0 ? { tool: toolTokens } : {}),
    },
    cost_usd: numberOrNull(a.cost_usd),
    seconds: ms == null ? null : ms / 1000,
    ttft_ms: numberOrNull(a.ttft_ms),
  };
}

function normalizeCodexToolResult(record, a) {
  return {
    ts: timeOf(record, a),
    source: 'codex',
    kind: 'tool_result',
    session: stringOrNull(a['conversation.id'] ?? a['session.id'] ?? a['thread.id']),
    prompt_id: stringOrNull(a.turn_id ?? a['prompt.id']),
    tool_name: stringOrNull(a.tool_name ?? a.call_name),
    success: boolOrNull(a.success),
    duration_ms: numberOrNull(a.duration_ms),
    result_size_bytes: numberOrNull(a.result_size_bytes),
    decision: stringOrNull(a.decision),
    decision_source: stringOrNull(a.decision_source),
    project: stringOrNull(a.project),
  };
}

function normalizeAntigravityRecord(body, record, a) {
  if (body === 'antigravity.api_request' || a['event.name'] === 'antigravity.api_request') {
    const ms = numberOrNull(a.duration_ms);
    return {
      ts: timeOf(record, a),
      source: 'antigravity',
      kind: 'api_request',
      session: stringOrNull(a['session.id']),
      model: stringOrNull(a.model),
      effort: stringOrNull(a.effort),
      query_source: stringOrNull(a.query_source ?? 'planner'),
      agent_id: stringOrNull(a.agent_id),
      parent_agent_id: stringOrNull(a.parent_agent_id),
      request_id: stringOrNull(a.request_id ?? (a.step_index != null ? `step:${a.step_index}` : null)),
      prompt_id: stringOrNull(a['prompt.id']),
      project: stringOrNull(a.project),
      tokens: {
        input: count(a.input_tokens),
        cache_write: count(a.cache_creation_tokens),
        cache_read: count(a.cache_read_tokens),
        output: count(a.output_tokens),
      },
      cost_usd: numberOrNull(a.cost_usd),
      seconds: ms == null ? null : ms / 1000,
      ttft_ms: numberOrNull(a.ttft_ms),
    };
  }
  if (body === 'antigravity.skill_event' || a['event.name'] === 'antigravity.skill_event') {
    return normalizeSkillEvent({
      ts: timeOf(record, a),
      source: 'antigravity',
      session: a['session.id'],
      skill: a.skill,
      rel_path: a.rel_path,
      tool_name: a.tool_name,
      file_sha256: a.file_sha256,
      file_bytes: a.file_bytes,
      file_lines: a.file_lines,
      project: a.project,
    });
  }
  if (body === 'antigravity.tool_result' || a['event.name'] === 'antigravity.tool_result') {
    return {
      ts: timeOf(record, a),
      source: 'antigravity',
      kind: 'tool_result',
      session: stringOrNull(a['session.id']),
      prompt_id: stringOrNull(a['prompt.id']),
      tool_name: stringOrNull(a.tool_name),
      success: boolOrNull(a.success),
      duration_ms: numberOrNull(a.duration_ms),
      result_size_bytes: numberOrNull(a.result_size_bytes),
      decision: null,
      decision_source: null,
      project: stringOrNull(a.project),
    };
  }
  return null;
}

export function normalizeSkillEvent(raw) {
  if (!raw || typeof raw !== 'object') return null;
  const session = stringOrNull(raw.session ?? raw.session_id);
  const skill = stringOrNull(raw.skill ?? raw.skill_name);
  if (!session || !skill) return null;
  const tsRaw = raw.ts;
  const ts =
    typeof tsRaw === 'string' && !Number.isNaN(Date.parse(tsRaw))
      ? new Date(tsRaw).toISOString()
      : new Date().toISOString();
  return {
    ts,
    source: stringOrNull(raw.source) ?? 'claude',
    kind: 'skill_event',
    session,
    skill,
    rel_path: stringOrNull(raw.rel_path) ?? 'SKILL.md',
    tool_name: stringOrNull(raw.tool_name),
    file_sha256: stringOrNull(raw.file_sha256),
    file_bytes: numberOrNull(raw.file_bytes),
    file_lines: numberOrNull(raw.file_lines),
    project: stringOrNull(raw.project),
  };
}

/**
 * Process an OTLP ExportLogsServiceRequest payload.
 * Returns normalized lines to write, any resourceLogs that matched forward_projects,
 * and drop/category counts.
 */
export function processOtlpPayload(
  payload,
  { forwardProjects = [], forwardEnabled = true, storeForwarded = false, projectAttribute = 'project' } = {},
) {
  const forwardSet = forwardEnabled ? new Set(forwardProjects) : new Set();
  const out = {
    lines: [],
    forwardResourceLogs: [],
    counts: { api_request: 0, tool_result: 0, skill_event: 0, forwarded: 0, dropped: 0 },
  };

  for (const rl of Array.isArray(payload?.resourceLogs) ? payload.resourceLogs : []) {
    const resource = attrs(rl?.resource?.attributes);
    const serviceName = String(resource['service.name'] ?? '').toLowerCase();
    const forwardedScopeLogs = [];

    for (const sl of Array.isArray(rl?.scopeLogs) ? rl.scopeLogs : []) {
      const scopeName = String(sl?.scope?.name ?? '').toLowerCase();
      const forwardedRecords = [];
      for (const record of Array.isArray(sl?.logRecords) ? sl.logRecords : []) {
        const a = { ...resource, ...attrs(record?.attributes) };
        const proj = stringOrNull(a[projectAttribute]);

        if (proj && forwardSet.has(proj)) {
          forwardedRecords.push(record);
          out.counts.forwarded++;
          if (!storeForwarded) continue;
        }

        const body = stringOrNull(plain(record?.body));
        const eventName = stringOrNull(a['event.name']);

        let line = null;
        if (
          serviceName === 'antigravity' ||
          scopeName.includes('antigravity') ||
          (body && body.startsWith('antigravity.'))
        ) {
          line = normalizeAntigravityRecord(body, record, a);
        } else if (
          body === 'claude_code.api_request' ||
          (eventName === 'api_request' && !serviceName.includes('codex'))
        ) {
          line = normalizeClaudeApiRequest(record, a);
        } else if (
          body === 'claude_code.tool_result' ||
          (eventName === 'tool_result' && !serviceName.includes('codex'))
        ) {
          line = normalizeClaudeToolResult(record, a);
        } else if (
          body === 'codex.sse_event' ||
          eventName === 'codex.sse_event' ||
          (serviceName.includes('codex') &&
            (a.input_token_count != null || a['event.kind'] === 'response.completed'))
        ) {
          if (a.input_token_count != null || a.output_token_count != null || a['event.kind'] === 'response.completed') {
            line = normalizeCodexApiRequest(record, a);
          }
        } else if (body === 'codex.tool_result' || eventName === 'codex.tool_result') {
          line = normalizeCodexToolResult(record, a);
        }

        if (line) {
          out.lines.push(line);
          if (line.kind in out.counts) out.counts[line.kind]++;
        } else {
          out.counts.dropped++;
        }
      }
      if (forwardedRecords.length) {
        forwardedScopeLogs.push({ ...sl, logRecords: forwardedRecords });
      }
    }

    if (forwardedScopeLogs.length) {
      out.forwardResourceLogs.push({ ...rl, scopeLogs: forwardedScopeLogs });
    }
  }

  return out;
}

function forwardPayload(endpoint, resourceLogs) {
  if (!endpoint || !resourceLogs.length) return;
  const body = JSON.stringify({ resourceLogs });
  fetch(endpoint, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body,
    signal: AbortSignal.timeout(2000),
  })
    .then((res) => {
      if (!res.ok) {
        console.error(`${new Date().toISOString()} forward to ${endpoint} returned HTTP ${res.status}`);
      }
      return res.body?.cancel();
    })
    .catch((err) => {
      // Non-fatal: the downstream OTLP receiver may be stopped.
      console.error(`${new Date().toISOString()} forward to ${endpoint} failed: ${err.message}`);
    });
}

function reply(res, status, body) {
  res.writeHead(status, { 'content-type': 'application/json' });
  res.end(JSON.stringify(body));
}

function readJsonBody(req, maxBytes) {
  return new Promise((resolvePromise, rejectPromise) => {
    const chunks = [];
    let size = 0;
    let over = false;
    req.on('data', (c) => {
      size += c.length;
      if (size > maxBytes) over = true;
      else chunks.push(c);
    });
    req.on('end', () => {
      if (over) return rejectPromise(Object.assign(new Error(`body over ${maxBytes} bytes`), { status: 413 }));
      try {
        let buf = Buffer.concat(chunks);
        if (/gzip/i.test(req.headers['content-encoding'] ?? '')) {
          buf = gunzipSync(buf, { maxOutputLength: maxBytes });
        }
        resolvePromise(JSON.parse(buf.toString('utf8')));
      } catch (e) {
        if (e.code === 'ERR_BUFFER_TOO_LARGE') {
          return rejectPromise(Object.assign(new Error(`decompressed body over ${maxBytes} bytes`), { status: 413 }));
        }
        rejectPromise(Object.assign(new Error(`not a JSON payload: ${e.message}`), { status: 400 }));
      }
    });
    req.on('error', (e) => rejectPromise(Object.assign(e, { status: 400 })));
  });
}

export function createReceiver(settings, { forwardFn = forwardPayload } = {}) {
  const s = settings;
  const stats = {
    requests: 0,
    written: 0,
    api_requests: 0,
    tool_results: 0,
    skill_events: 0,
    forwarded: 0,
    dropped: 0,
    errors: 0,
  };
  mkdirSync(dirname(s.output), { recursive: true, mode: 0o700 });

  function writeLines(res, lines) {
    if (!lines.length) return true;
    try {
      appendFileSync(s.output, lines.map((l) => JSON.stringify(l) + '\n').join(''));
      return true;
    } catch (e) {
      stats.errors++;
      console.error(`${new Date().toISOString()} could not append to ${s.output}: ${e.message}`);
      reply(res, 500, { error: 'could not write' });
      return false;
    }
  }

  const server = createServer(async (req, res) => {
    try {
      const path = (req.url ?? '').split('?')[0];
      if (req.method === 'GET' && path === '/health') {
        return reply(res, 200, {
          ok: true,
          port: s.port,
          output: s.output,
          forward_projects: s.forward_projects,
          forward_endpoint: s.forward_endpoint,
          ...stats,
        });
      }

      if (req.method !== 'POST' || (path !== '/v1/logs' && path !== '/v1/skill-event')) {
        return reply(res, 404, { error: 'only POST /v1/logs, POST /v1/skill-event, and GET /health' });
      }

      if (!/json/i.test(req.headers['content-type'] ?? '')) {
        req.resume();
        return reply(res, 415, { error: 'only JSON payloads supported (set OTEL_EXPORTER_OTLP_PROTOCOL=http/json)' });
      }

      let payload;
      try {
        payload = await readJsonBody(req, s.max_body_bytes);
      } catch (e) {
        stats.requests++;
        return reply(res, e.status || 400, { error: e.message });
      }

      stats.requests++;

      if (path === '/v1/skill-event') {
        const items = Array.isArray(payload?.events) ? payload.events : [payload];
        const lines = items.map(normalizeSkillEvent).filter(Boolean);
        if (!writeLines(res, lines)) return;
        stats.written += lines.length;
        stats.skill_events += lines.length;
        stats.dropped += items.length - lines.length;
        return reply(res, 200, { written: lines.length });
      }

      const r = processOtlpPayload(payload, {
        forwardProjects: s.forward_projects,
        forwardEnabled: Boolean(s.forward_endpoint),
        storeForwarded: s.store_forwarded,
        projectAttribute: s.project_attribute,
      });

      if (r.forwardResourceLogs.length && s.forward_endpoint) {
        forwardFn(s.forward_endpoint, r.forwardResourceLogs);
      }

      if (!writeLines(res, r.lines)) return;

      stats.written += r.lines.length;
      stats.api_requests += r.counts.api_request;
      stats.tool_results += r.counts.tool_result;
      stats.skill_events += r.counts.skill_event;
      stats.forwarded += r.counts.forwarded;
      stats.dropped += r.counts.dropped;
      return reply(res, 200, {});
    } catch (err) {
      stats.errors++;
      console.error(`${new Date().toISOString()} unexpected request error: ${err?.stack || err}`);
      if (!res.headersSent) reply(res, 500, { error: 'internal error' });
    }
  });

  return server;
}

function parseArgs(argv) {
  try {
    const { values, positionals } = nodeParseArgs({
      args: argv,
      strict: true,
      allowPositionals: false,
      options: {
        config: { type: 'string' },
        output: { type: 'string' },
        port: { type: 'string' },
        host: { type: 'string' },
        'forward-endpoint': { type: 'string' },
      },
    });
    if (positionals.length) throw new Error('unexpected positional argument');
    const o = {};
    if (values.config !== undefined) o.config = values.config;
    if (values.output !== undefined) o.output = values.output;
    if (values.port !== undefined) o.port = values.port;
    if (values.host !== undefined) o.host = values.host;
    if (values['forward-endpoint'] !== undefined) o.forward_endpoint = values['forward-endpoint'];
    return o;
  } catch {
    throw new Error(
      'usage: receiver.mjs [--config <file>] [--output <file>] [--port <n>] [--host <addr>] [--forward-endpoint <url>]',
    );
  }
}

function isMainEntry() {
  if (!process.argv[1]) return false;
  try {
    return realpathSync(resolve(process.argv[1])) === realpathSync(fileURLToPath(import.meta.url));
  } catch {
    return resolve(process.argv[1]) === fileURLToPath(import.meta.url);
  }
}

if (isMainEntry()) {
  let s;
  try {
    const { config, ...overrides } = parseArgs(process.argv.slice(2));
    s = loadSettings(config ?? null, overrides);
  } catch (e) {
    console.error(e.message);
    process.exit(2);
  }
  const server = createReceiver(s);
  server.on('error', (e) => {
    console.error(`${new Date().toISOString()} ${e.message}`);
    process.exit(1);
  });
  for (const sig of ['SIGTERM', 'SIGINT']) {
    process.on(sig, () => {
      server.close(() => process.exit(0));
    });
  }
  server.listen(s.port, s.host, () => {
    console.log(
      `${new Date().toISOString()} listening on http://${s.host}:${server.address().port}/v1/logs, writing ${s.output} (forwarding [${s.forward_projects.join(',')}] -> ${s.forward_endpoint})`,
    );
  });
}
