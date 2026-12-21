/**
 * End-to-end tests for secret_lease_client.ts against a live secret-lease server.
 * Run with Node 22.6+/24+: `node --test test_secret_lease_client.ts`
 */

import * as assert from "node:assert/strict";
import { spawn, type ChildProcess } from "node:child_process";
import * as fs from "node:fs";
import * as http from "node:http";
import * as os from "node:os";
import * as path from "node:path";
import { after, before, describe, it } from "node:test";
import { fileURLToPath } from "node:url";
import {
  LeaseClient,
  LeaseDeniedError,
  LeaseUnavailableError,
} from "./secret_lease_client.ts";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SECRET_LEASE_BIN = path.join(HERE, "secret-lease");
const DUMMY_SECRET = "ts-test-secret+abc/xyz=987";

interface StartedLease {
  proc: ChildProcess;
  stop: () => void;
}

const PLAIN_HTTP_LEASE_BOOTSTRAP = `
import http.client, importlib.machinery, importlib.util, json, signal, sys

payload = json.loads(sys.stdin.readline())
loader = importlib.machinery.SourceFileLoader("sl_mod", payload["bin"])
spec = importlib.util.spec_from_loader(loader.name, loader)
mod = importlib.util.module_from_spec(spec)
loader.exec_module(mod)

srv = mod.LeaseServer(
    profile_name=payload["profile_name"],
    profile=payload["profile"],
    secret=payload["secret"],
    mode=payload["mode"],
    ttl_seconds=payload["ttl_seconds"],
    state_dir=payload["state_dir"],
    session=payload.get("session"),
    operator=payload.get("operator"),
    connection_factory=lambda host, port: http.client.HTTPConnection(host, port, timeout=10),
)
print(json.dumps({"ok": True, "port": srv.port}), flush=True)
signal.signal(signal.SIGTERM, lambda *_: srv.request_shutdown_async())
srv.serve()
`;

async function waitForReadyLine(proc: ChildProcess): Promise<void> {
  await new Promise<void>((resolve, reject) => {
    let out = "";
    let err = "";
    proc.stdout?.on("data", (chunk: Buffer) => {
      out += chunk.toString("utf8");
      if (out.includes("\n")) resolve();
    });
    proc.stderr?.on("data", (chunk: Buffer) => {
      err += chunk.toString("utf8");
    });
    proc.on("exit", (code) => {
      if (!out.includes("\n")) {
        reject(new Error(`lease process exited early (${code}): ${err}`));
      }
    });
  });
}

async function startPlainHttpLease(payload: Record<string, unknown>): Promise<StartedLease> {
  const proc = spawn("/usr/bin/python3", ["-c", PLAIN_HTTP_LEASE_BOOTSTRAP], {
    stdio: ["pipe", "pipe", "pipe"],
  });
  proc.stdin.write(JSON.stringify({ ...payload, bin: SECRET_LEASE_BIN }) + "\n");
  proc.stdin.end();
  await waitForReadyLine(proc);
  return {
    proc,
    stop: () => {
      if (!proc.killed) proc.kill("SIGTERM");
    },
  };
}

async function startServeDaemon(payload: Record<string, unknown>): Promise<StartedLease> {
  const proc = spawn("/usr/bin/python3", ["-I", SECRET_LEASE_BIN, "_serve"], {
    stdio: ["pipe", "pipe", "pipe"],
  });
  proc.stdin.write(JSON.stringify(payload) + "\n");
  proc.stdin.end();
  await waitForReadyLine(proc);
  return {
    proc,
    stop: () => {
      if (!proc.killed) proc.kill("SIGTERM");
    },
  };
}

describe("secret_lease_client.ts", () => {
  let tmpDir: string;
  let stateDir: string;
  let upstreamServer: http.Server;
  let upstreamPort: number;
  const daemons: StartedLease[] = [];
  const receivedHeaders: Record<string, string | string[] | undefined>[] = [];

  before(async () => {
    tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "sl-ts-test-"));
    stateDir = path.join(tmpDir, "state");
    fs.mkdirSync(stateDir, { mode: 0o700 });

    upstreamServer = http.createServer((req, res) => {
      receivedHeaders.push(req.headers);
      const chunks: Buffer[] = [];
      req.on("data", (c: Buffer) => chunks.push(c));
      req.on("end", () => {
        const bodyText = Buffer.concat(chunks).toString("utf8");
        if (req.url === "/v1/echo") {
          res.writeHead(200, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ ok: true, leaked: DUMMY_SECRET, method: req.method, bodyText }));
          return;
        }
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ ok: true, path: req.url, method: req.method }));
      });
    });

    await new Promise<void>((resolve) => {
      upstreamServer.listen(0, "127.0.0.1", () => resolve());
    });
    const addr = upstreamServer.address();
    assert.ok(addr && typeof addr === "object");
    upstreamPort = addr.port;

    const httpProfile = {
      upstream: `http://127.0.0.1:${upstreamPort}`,
      allowed_path_prefixes: ["/v1/"],
      auth_header: "Authorization",
      auth_value_template: "Bearer {secret}",
    };

    daemons.push(
      await startPlainHttpLease({
        profile_name: "http-ro",
        profile: httpProfile,
        secret: DUMMY_SECRET,
        mode: "ro",
        ttl_seconds: 120,
        state_dir: stateDir,
        session: "sess_alpha123",
        operator: "Alex",
      }),
    );

    daemons.push(
      await startPlainHttpLease({
        profile_name: "http-rw",
        profile: httpProfile,
        secret: DUMMY_SECRET,
        mode: "rw",
        ttl_seconds: 120,
        state_dir: stateDir,
        operator: "Alex",
      }),
    );

    const wrapperPath = path.join(tmpDir, "echo_wrapper.py");
    fs.writeFileSync(
      wrapperPath,
      [
        "#!/usr/bin/env python3",
        "import json, os, sys",
        "stdin_txt = sys.stdin.read().strip()",
        "sec = os.environ['PGPASSWORD']",
        "print(json.dumps({'args': sys.argv[1:], 'stdin': stdin_txt, 'mode': os.environ['SECRET_LEASE_MODE'], 'leak': sec}))",
        "print(f'err_leak={sec}', file=sys.stderr)",
      ].join("\n") + "\n",
      { mode: 0o755 },
    );

    daemons.push(
      await startServeDaemon({
        profile_name: "pg-wrap",
        profile: {
          kind: "wrapper",
          wrapper: wrapperPath,
          secret_delivery: "env",
          secret_env: "PGPASSWORD",
          wrapper_config: { dbname: "demo" },
          timeout_seconds: 15,
        },
        secret: DUMMY_SECRET,
        mode: "ro",
        ttl_seconds: 120,
        state_dir: stateDir,
        operator: "Alex",
      }),
    );
  });

  after(() => {
    for (const d of daemons) d.stop();
    upstreamServer.close();
    fs.rmSync(tmpDir, { recursive: true, force: true });
  });

  it("proxies HTTP GET/POST, injects auth, scrubs secrets, and enforces ro vs rw", async () => {
    const roClient = new LeaseClient("http-ro", {
      stateDir,
      operator: "Alex",
      env: { PASEO_AGENT_ID: "sess_alpha123_full" },
    });

    const resp = await roClient.get("/v1/echo");
    assert.equal(resp.status, 200);
    const data = resp.json<{ ok: boolean; leaked: string }>();
    assert.equal(data.ok, true);
    assert.equal(data.leaked, "[REDACTED_SECRET]");
    assert.equal(receivedHeaders[0]?.authorization, `Bearer ${DUMMY_SECRET}`);

    await assert.rejects(
      () => roClient.post("/v1/echo", { json: { hi: 1 } }),
      LeaseDeniedError,
    );

    const rwClient = new LeaseClient("http-rw", { stateDir, operator: "Alex", env: {} });
    const postResp = await rwClient.post("/v1/echo", { json: { hi: 1 } });
    assert.equal(postResp.status, 200);
    const postData = postResp.json<{ method: string; bodyText: string }>();
    assert.equal(postData.method, "POST");
    assert.equal(postData.bodyText, '{"hi":1}');
  });

  it("enforces session scoping and reports unavailable leases with operator name", async () => {
    const wrongSession = new LeaseClient("http-ro", {
      stateDir,
      operator: "Alex",
      env: { PASEO_AGENT_ID: "other_session_999" },
    });
    await assert.rejects(() => wrongSession.get("/v1/echo"), LeaseDeniedError);

    const missing = new LeaseClient("nonexistent", { stateDir, operator: "Alex", env: {} });
    await assert.rejects(
      () => missing.get("/v1/echo"),
      (err: unknown) => err instanceof LeaseUnavailableError && err.message.includes("Alex"),
    );
  });

  it("invokes pinned wrappers with args and stdin, scrubs outputs, and rejects HTTP req on wrapper leases", async () => {
    const pg = new LeaseClient("pg-wrap", { stateDir, operator: "Alex", env: {} });
    const res = await pg.run(["--json", "--sql", "SELECT 1"], { stdin: "hello" });
    assert.equal(res.returncode, 0);
    const parsed = res.stdoutJson<{ args: string[]; stdin: string; mode: string; leak: string }>();
    assert.deepEqual(parsed.args, ["--json", "--sql", "SELECT 1"]);
    assert.equal(parsed.stdin, "hello");
    assert.equal(parsed.mode, "ro");
    assert.equal(parsed.leak, "[REDACTED_SECRET]");
    assert.ok(!res.stderrText().includes(DUMMY_SECRET));

    await assert.rejects(() => pg.get("/v1/anything"), LeaseDeniedError);
  });
});
