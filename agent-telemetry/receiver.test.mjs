import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { describe, it } from 'node:test';
import { gzipSync } from 'node:zlib';

import { createReceiver, loadSettings, processOtlpPayload } from './receiver.mjs';

function makeClaudePayload({ project = null } = {}) {
  const resourceAttrs = [{ key: 'service.name', value: { stringValue: 'claude-code' } }];
  if (project) resourceAttrs.push({ key: 'project', value: { stringValue: project } });
  return {
    resourceLogs: [
      {
        resource: { attributes: resourceAttrs },
        scopeLogs: [
          {
            scope: { name: 'com.anthropic.claude_code.events' },
            logRecords: [
              {
                body: { stringValue: 'claude_code.user_prompt' },
                attributes: [
                  { key: 'session.id', value: { stringValue: 'sess-1' } },
                  { key: 'prompt', value: { stringValue: 'SUPER SECRET PROMPT' } },
                ],
              },
              {
                body: { stringValue: 'claude_code.api_request' },
                attributes: [
                  { key: 'event.timestamp', value: { stringValue: '2026-12-04T20:00:00.000Z' } },
                  { key: 'session.id', value: { stringValue: 'sess-1' } },
                  { key: 'model', value: { stringValue: 'claude-sonnet-5' } },
                  { key: 'effort', value: { stringValue: 'high' } },
                  { key: 'query_source', value: { stringValue: 'repl_main_thread' } },
                  { key: 'request_id', value: { stringValue: 'req_abc' } },
                  { key: 'input_tokens', value: { intValue: '120' } },
                  { key: 'cache_creation_tokens', value: { intValue: '5000' } },
                  { key: 'cache_creation_5m_tokens', value: { intValue: '5000' } },
                  { key: 'cache_creation_1h_tokens', value: { intValue: '0' } },
                  { key: 'cache_read_tokens', value: { intValue: '40000' } },
                  { key: 'output_tokens', value: { intValue: '350' } },
                  { key: 'cost_usd', value: { doubleValue: 0.042 } },
                  { key: 'duration_ms', value: { intValue: '2100' } },
                  { key: 'ttft_ms', value: { intValue: '420' } },
                ],
              },
              {
                body: { stringValue: 'claude_code.tool_result' },
                attributes: [
                  { key: 'event.timestamp', value: { stringValue: '2026-12-04T20:00:03.000Z' } },
                  { key: 'session.id', value: { stringValue: 'sess-1' } },
                  { key: 'tool_name', value: { stringValue: 'Bash' } },
                  { key: 'success', value: { boolValue: true } },
                  { key: 'tool_duration_ms', value: { intValue: '150' } },
                  { key: 'tool_result_size_bytes', value: { intValue: '2048' } },
                  { key: 'tool_parameters', value: { stringValue: '{"full_command":"echo SECRET_TOKEN"}' } },
                ],
              },
            ],
          },
        ],
      },
    ],
  };
}

function makeCodexPayload() {
  return {
    resourceLogs: [
      {
        resource: { attributes: [{ key: 'service.name', value: { stringValue: 'codex-cli' } }] },
        scopeLogs: [
          {
            scope: { name: 'codex.telemetry' },
            logRecords: [
              {
                body: { stringValue: 'codex.sse_event' },
                attributes: [
                  { key: 'event.timestamp', value: { stringValue: '2026-12-04T20:05:00.000Z' } },
                  { key: 'event.kind', value: { stringValue: 'response.completed' } },
                  { key: 'conversation.id', value: { stringValue: 'codex-sess-1' } },
                  { key: 'model', value: { stringValue: 'gpt-6-astra' } },
                  { key: 'input_token_count', value: { intValue: '1500' } },
                  { key: 'cached_token_count', value: { intValue: '12000' } },
                  { key: 'output_token_count', value: { intValue: '400' } },
                  { key: 'reasoning_token_count', value: { intValue: '250' } },
                ],
              },
            ],
          },
        ],
      },
    ],
  };
}

describe('receiver processOtlpPayload', () => {
  it('normalizes Claude api_request and tool_result while stripping prompts and tool_parameters', () => {
    const res = processOtlpPayload(makeClaudePayload(), { forwardProjects: ['isolated-app', 'sandbox'] });
    assert.equal(res.lines.length, 2);
    assert.equal(res.counts.api_request, 1);
    assert.equal(res.counts.tool_result, 1);
    assert.equal(res.counts.dropped, 1);

    const serialized = JSON.stringify(res.lines);
    assert.ok(!serialized.includes('SUPER SECRET PROMPT'));
    assert.ok(!serialized.includes('SECRET_TOKEN'));

    const api = res.lines[0];
    assert.equal(api.source, 'claude');
    assert.equal(api.tokens.cache_write_5m, 5000);
    assert.equal(api.ttft_ms, 420);

    const tool = res.lines[1];
    assert.equal(tool.kind, 'tool_result');
    assert.equal(tool.tool_name, 'Bash');
    assert.equal(tool.result_size_bytes, 2048);
  });

  it('forwards configured project payloads and excludes them from global lines by default', () => {
    const res = processOtlpPayload(makeClaudePayload({ project: 'sandbox' }), {
      forwardProjects: ['isolated-app', 'sandbox'],
      storeForwarded: false,
    });
    assert.equal(res.lines.length, 0);
    assert.equal(res.forwardResourceLogs.length, 1);
    assert.equal(res.counts.forwarded, 3);
  });

  it('does not drop configured forward_projects when forwardEnabled is false', () => {
    const res = processOtlpPayload(makeClaudePayload({ project: 'sandbox' }), {
      forwardProjects: ['isolated-app', 'sandbox'],
      forwardEnabled: false,
      storeForwarded: false,
    });
    assert.equal(res.lines.length, 2);
    assert.equal(res.forwardResourceLogs.length, 0);
    assert.equal(res.counts.forwarded, 0);
  });

  it('normalizes Codex codex.sse_event token usage', () => {
    const res = processOtlpPayload(makeCodexPayload());
    assert.equal(res.lines.length, 1);
    const line = res.lines[0];
    assert.equal(line.source, 'codex');
    assert.equal(line.session, 'codex-sess-1');
    assert.equal(line.tokens.input, 1500);
    assert.equal(line.tokens.cache_read, 12000);
    assert.equal(line.tokens.reasoning, 250);
  });
});

describe('receiver HTTP server', () => {
  it('handles /v1/logs (gzip), /v1/skill-event, project forwarding, and /health', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'agent-otel-test-'));
    const output = join(dir, 'events.jsonl');
    const forwarded = [];
    const settings = loadSettings(
      null,
      {
        port: 0,
        output,
        forward_projects: ['isolated-app', 'sandbox'],
        forward_endpoint: 'http://127.0.0.1:4319/v1/logs',
      },
      { userConfigPath: null },
    );
    const server = createReceiver(settings, {
      forwardFn: (endpoint, rls) => forwarded.push({ endpoint, count: rls.length }),
    });

    await new Promise((r) => server.listen(0, '127.0.0.1', r));
    const base = `http://127.0.0.1:${server.address().port}`;

    try {
      // Gzipped Claude payload
      const gz = gzipSync(JSON.stringify(makeClaudePayload()));
      let res = await fetch(`${base}/v1/logs`, {
        method: 'POST',
        headers: { 'content-type': 'application/json', 'content-encoding': 'gzip' },
        body: gz,
      });
      assert.equal(res.status, 200);

      // Forwarded project payload -> forwarded, not written locally
      res = await fetch(`${base}/v1/logs`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify(makeClaudePayload({ project: 'isolated-app' })),
      });
      assert.equal(res.status, 200);
      assert.equal(forwarded.length, 1);

      // Skill event endpoint
      res = await fetch(`${base}/v1/skill-event`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({
          source: 'claude',
          session: 'sess-1',
          skill: 'my-skill',
          rel_path: 'SKILL.md',
          tool_name: 'Skill',
          file_sha256: 'deadbeef',
          file_bytes: 1234,
          file_lines: 40,
          project: 'demo-app',
        }),
      });
      assert.equal(res.status, 200);

      // Protobuf rejected with 415
      res = await fetch(`${base}/v1/logs`, {
        method: 'POST',
        headers: { 'content-type': 'application/x-protobuf' },
        body: 'binary',
      });
      assert.equal(res.status, 415);

      // Decompressed gzip bomb rejected with 413
      const hugeGz = gzipSync(JSON.stringify({ padding: 'x'.repeat(20000) }));
      const smallServer = createReceiver(
        loadSettings(null, { port: 0, output, max_body_bytes: 1024 }, { userConfigPath: null }),
      );
      await new Promise((r) => smallServer.listen(0, '127.0.0.1', r));
      try {
        const bombRes = await fetch(`http://127.0.0.1:${smallServer.address().port}/v1/logs`, {
          method: 'POST',
          headers: { 'content-type': 'application/json', 'content-encoding': 'gzip' },
          body: hugeGz,
        });
        assert.equal(bombRes.status, 413);
      } finally {
        await new Promise((r) => smallServer.close(r));
      }

      const health = await (await fetch(`${base}/health`)).json();
      assert.equal(health.ok, true);
      assert.equal(health.written, 3);
      assert.equal(health.api_requests, 1);
      assert.equal(health.tool_results, 1);
      assert.equal(health.skill_events, 1);
      assert.equal(health.forwarded, 3);

      const lines = readFileSync(output, 'utf8').trim().split('\n').map((l) => JSON.parse(l));
      assert.equal(lines.length, 3);
      assert.equal(lines[2].kind, 'skill_event');
      assert.equal(lines[2].skill, 'my-skill');
    } finally {
      await new Promise((r) => server.close(r));
      rmSync(dir, { recursive: true, force: true });
    }
  });
});
