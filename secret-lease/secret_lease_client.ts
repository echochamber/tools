/**
 * Zero-dependency Node/TypeScript client for scripts calling an active
 * `secret-lease` proxy (HTTP or pinned wrapper leases) without holding raw secrets.
 *
 * Compatible with Node 22.6+/24 native TypeScript stripping, tsx, pnpm ts, and tsc --strict.
 */

import * as fs from "node:fs";
import * as http from "node:http";
import * as os from "node:os";
import * as path from "node:path";
import { fileURLToPath } from "node:url";

export const DEFAULT_STATE_DIR = path.join(os.homedir(), ".local", "state", "secret-lease");
export const USER_PROFILES_PATH = path.join(os.homedir(), ".config", "secret-lease", "profiles.json");
export const DEFAULT_OPERATOR = "the user";
export const SESSION_ENV_VARS = ["PASEO_AGENT_ID", "CODEX_THREAD_ID"] as const;

const DENIED_ERROR_CODES = new Set([
  "write_blocked_by_ro_lease",
  "write_outside_guild_scope",
  "session_scope_mismatch",
  "lease_expired",
  "invalid_lease_token",
  "invalid_host",
  "invalid_path",
  "wrapper_profile_requires_run",
  "http_profile_forbids_run",
]);

function callerSessionIds(env: NodeJS.ProcessEnv = process.env): string[] {
  const ids: string[] = [];
  for (const key of SESSION_ENV_VARS) {
    const val = env[key];
    if (typeof val === "string" && val.trim()) {
      const norm = val.trim().toLowerCase();
      if (!ids.includes(norm)) {
        ids.push(norm);
      }
    }
  }
  return ids;
}

function sessionMatches(allowed: string, callerIds: readonly string[]): boolean {
  const needle = allowed.trim().toLowerCase();
  if (!needle) return true;
  for (const cid of callerIds) {
    const norm = cid.trim().toLowerCase();
    if (norm === needle) return true;
    if (needle.length >= 6 && norm.startsWith(needle)) return true;
  }
  return false;
}

function defaultProfilesPath(): string {
  try {
    const here = path.dirname(fs.realpathSync(fileURLToPath(import.meta.url)));
    const sibling = path.join(here, "profiles.json");
    if (fs.existsSync(sibling) && fs.statSync(sibling).isFile()) {
      return sibling;
    }
  } catch {
    // Fall back to user config path if import.meta.url cannot be resolved.
  }
  return USER_PROFILES_PATH;
}

export function loadOperator(profilesPath?: string): string {
  const target = profilesPath ?? defaultProfilesPath();
  try {
    const parsed = JSON.parse(fs.readFileSync(target, "utf8")) as { operator?: unknown };
    if (typeof parsed.operator === "string" && parsed.operator.trim()) {
      return parsed.operator.trim();
    }
  } catch {
    // Fall back to default operator label.
  }
  return DEFAULT_OPERATOR;
}

export class LeaseError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "LeaseError";
  }
}

export class LeaseUnavailableError extends LeaseError {
  constructor(message: string) {
    super(message);
    this.name = "LeaseUnavailableError";
  }
}

export class LeaseDeniedError extends LeaseError {
  constructor(message: string) {
    super(message);
    this.name = "LeaseDeniedError";
  }
}

export class LeaseResponse {
  readonly status: number;
  readonly headers: Record<string, string>;
  readonly body: Buffer;

  constructor(status: number, headers: Record<string, string>, body: Buffer) {
    this.status = status;
    this.headers = headers;
    this.body = body;
  }

  text(encoding: BufferEncoding = "utf8"): string {
    return this.body.toString(encoding);
  }

  json<T = unknown>(): T {
    return JSON.parse(this.body.toString("utf8")) as T;
  }
}

export class LeaseRunResult {
  readonly returncode: number;
  readonly stdout: Buffer;
  readonly stderr: Buffer;

  constructor(returncode: number, stdout: Buffer, stderr: Buffer) {
    this.returncode = returncode;
    this.stdout = stdout;
    this.stderr = stderr;
  }

  stdoutText(encoding: BufferEncoding = "utf8"): string {
    return this.stdout.toString(encoding);
  }

  stderrText(encoding: BufferEncoding = "utf8"): string {
    return this.stderr.toString(encoding);
  }

  stdoutJson<T = unknown>(): T {
    return JSON.parse(this.stdout.toString("utf8")) as T;
  }
}

export interface LeaseClientOptions {
  stateDir?: string;
  timeoutMs?: number;
  operator?: string;
  env?: NodeJS.ProcessEnv;
}

export interface LeaseRequestOptions {
  json?: unknown;
  data?: Buffer | string;
  headers?: Record<string, string>;
  timeoutMs?: number;
}

export interface LeaseRunOptions {
  stdin?: Buffer | string;
  timeoutMs?: number;
}

interface LeaseStateFile {
  port?: unknown;
  lease_header?: unknown;
  lease_token?: unknown;
  expires_at?: unknown;
  session?: unknown;
}

function parseIsoUtc(raw: unknown): number | null {
  if (typeof raw !== "string" || !raw) return null;
  const ms = Date.parse(raw);
  return Number.isNaN(ms) ? null : ms;
}

export class LeaseClient {
  readonly profile: string;
  readonly operator: string;
  readonly stateDir: string;
  readonly timeoutMs: number;
  readonly statePath: string;
  private readonly env: NodeJS.ProcessEnv;

  constructor(profile: string, options: LeaseClientOptions = {}) {
    this.profile = profile;
    this.operator = options.operator ?? loadOperator();
    this.stateDir = options.stateDir ?? DEFAULT_STATE_DIR;
    this.timeoutMs = options.timeoutMs ?? 30_000;
    this.statePath = path.join(this.stateDir, `${profile}.json`);
    this.env = options.env ?? process.env;
  }

  private loadActiveState(): { port: number; leaseHeader: string; leaseToken: string } {
    if (!fs.existsSync(this.statePath)) {
      throw new LeaseUnavailableError(
        `No active lease for '${this.profile}'. Ask ${this.operator} to run: ` +
          `secret-lease start ${this.profile} --ttl 2h`,
      );
    }

    let state: LeaseStateFile;
    try {
      state = JSON.parse(fs.readFileSync(this.statePath, "utf8")) as LeaseStateFile;
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      throw new LeaseUnavailableError(`Unable to read lease state for '${this.profile}': ${msg}`);
    }

    const expiryMs = parseIsoUtc(state.expires_at);
    if (expiryMs === null || expiryMs <= Date.now()) {
      throw new LeaseUnavailableError(
        `Lease '${this.profile}' has expired. Ask ${this.operator} to run: ` +
          `secret-lease start ${this.profile} --ttl 2h`,
      );
    }

    const allowedSession = typeof state.session === "string" ? state.session.trim() : "";
    const cids = callerSessionIds(this.env);
    if (allowedSession && cids.length > 0 && !sessionMatches(allowedSession, cids)) {
      throw new LeaseDeniedError(
        `Active '${this.profile}' lease is scoped to session '${allowedSession}', ` +
          `which does not match this session (${cids.join(", ")}). ` +
          `Ask ${this.operator} to start a lease for your session or without --session.`,
      );
    }

    const port = Number(state.port);
    const leaseToken = typeof state.lease_token === "string" ? state.lease_token : "";
    if (!Number.isInteger(port) || port <= 0 || !leaseToken) {
      throw new LeaseUnavailableError(`Invalid lease state file for '${this.profile}'.`);
    }
    const leaseHeader =
      typeof state.lease_header === "string" && state.lease_header.trim()
        ? state.lease_header.trim()
        : "X-Secret-Lease";

    return { port, leaseHeader, leaseToken };
  }

  async request(
    method: string,
    reqPath: string,
    options: LeaseRequestOptions = {},
  ): Promise<LeaseResponse> {
    const { port, leaseHeader, leaseToken } = this.loadActiveState();
    const upperMethod = method.toUpperCase();

    const headers: Record<string, string> = { ...(options.headers ?? {}) };
    headers["Host"] = `127.0.0.1:${port}`;
    headers[leaseHeader] = leaseToken;
    const cids = callerSessionIds(this.env);
    if (cids.length > 0) {
      headers["X-Secret-Lease-Session"] = cids.join(",");
    }

    let body: Buffer | undefined;
    if (options.json !== undefined) {
      body = Buffer.from(JSON.stringify(options.json), "utf8");
      const hasContentType = Object.keys(headers).some(
        (k) => k.toLowerCase() === "content-type",
      );
      if (!hasContentType) {
        headers["Content-Type"] = "application/json";
      }
    } else if (typeof options.data === "string") {
      body = Buffer.from(options.data, "utf8");
    } else if (Buffer.isBuffer(options.data)) {
      body = options.data;
    }

    if (body !== undefined) {
      headers["Content-Length"] = String(body.length);
    }

    const timeoutMs = options.timeoutMs ?? this.timeoutMs;
    const resp = await new Promise<LeaseResponse>((resolve, reject) => {
      const req = http.request(
        {
          hostname: "127.0.0.1",
          port,
          method: upperMethod,
          path: reqPath,
          headers,
          timeout: timeoutMs,
        },
        (res) => {
          const chunks: Buffer[] = [];
          res.on("data", (chunk: Buffer | string) => {
            chunks.push(typeof chunk === "string" ? Buffer.from(chunk, "utf8") : chunk);
          });
          res.on("end", () => {
            const respHeaders: Record<string, string> = {};
            for (const [k, v] of Object.entries(res.headers)) {
              if (typeof v === "string") {
                respHeaders[k] = v;
              } else if (Array.isArray(v)) {
                respHeaders[k] = v.join(", ");
              }
            }
            const respBody = upperMethod === "HEAD" ? Buffer.alloc(0) : Buffer.concat(chunks);
            resolve(new LeaseResponse(res.statusCode ?? 0, respHeaders, respBody));
          });
        },
      );

      req.on("timeout", () => {
        req.destroy(new Error(`request timed out after ${timeoutMs}ms`));
      });
      req.on("error", () => {
        reject(
          new LeaseUnavailableError(
            `Could not reach secret-lease proxy for '${this.profile}' on port ${port}. ` +
              `Ask ${this.operator} to run: secret-lease start ${this.profile} --ttl 2h`,
          ),
        );
      });

      if (body !== undefined) {
        req.write(body);
      }
      req.end();
    });

    if (resp.status === 403 || resp.status === 410) {
      let errObj: { error?: unknown; message?: unknown } = {};
      try {
        errObj = resp.json<{ error?: unknown; message?: unknown }>();
      } catch {
        // Leave errObj empty if body is not JSON.
      }
      const errCode = typeof errObj.error === "string" ? errObj.error : "";
      if (resp.status === 410 || DENIED_ERROR_CODES.has(errCode)) {
        const msg =
          typeof errObj.message === "string" && errObj.message
            ? errObj.message
            : `Lease denied (${resp.status})`;
        throw new LeaseDeniedError(msg);
      }
    }

    return resp;
  }

  get(reqPath: string, options?: LeaseRequestOptions): Promise<LeaseResponse> {
    return this.request("GET", reqPath, options);
  }

  head(reqPath: string, options?: LeaseRequestOptions): Promise<LeaseResponse> {
    return this.request("HEAD", reqPath, options);
  }

  post(reqPath: string, options?: LeaseRequestOptions): Promise<LeaseResponse> {
    return this.request("POST", reqPath, options);
  }

  put(reqPath: string, options?: LeaseRequestOptions): Promise<LeaseResponse> {
    return this.request("PUT", reqPath, options);
  }

  patch(reqPath: string, options?: LeaseRequestOptions): Promise<LeaseResponse> {
    return this.request("PATCH", reqPath, options);
  }

  delete(reqPath: string, options?: LeaseRequestOptions): Promise<LeaseResponse> {
    return this.request("DELETE", reqPath, options);
  }

  async run(args: readonly string[], options: LeaseRunOptions = {}): Promise<LeaseRunResult> {
    const payload: Record<string, unknown> = { args: [...args] };
    if (options.timeoutMs !== undefined) {
      payload["timeout"] = options.timeoutMs / 1000;
    }
    if (options.stdin !== undefined) {
      const rawIn =
        typeof options.stdin === "string" ? Buffer.from(options.stdin, "utf8") : options.stdin;
      payload["stdin_b64"] = rawIn.toString("base64");
    }

    const reqTimeout =
      options.timeoutMs !== undefined
        ? options.timeoutMs + 10_000
        : Math.max(this.timeoutMs, 70_000);

    const resp = await this.request("POST", "/_lease/run", {
      json: payload,
      timeoutMs: reqTimeout,
    });

    if (resp.status !== 200) {
      let msg = resp.text();
      try {
        const errObj = resp.json<{ message?: unknown }>();
        if (typeof errObj.message === "string" && errObj.message) {
          msg = errObj.message;
        }
      } catch {
        // Keep raw body text.
      }
      throw new LeaseDeniedError(msg);
    }

    const data = resp.json<{
      returncode?: unknown;
      stdout_b64?: unknown;
      stderr_b64?: unknown;
    }>();
    return new LeaseRunResult(
      typeof data.returncode === "number" ? data.returncode : 1,
      Buffer.from(typeof data.stdout_b64 === "string" ? data.stdout_b64 : "", "base64"),
      Buffer.from(typeof data.stderr_b64 === "string" ? data.stderr_b64 : "", "base64"),
    );
  }
}
