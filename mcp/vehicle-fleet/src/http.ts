/**
 * Small HTTP layer over undici fetch: JSON envelope, timeouts, error mapping,
 * honest User-Agent. No DNS caching (default resolver), per Tesla best practices.
 * The fetch implementation is injectable so tests never touch the network.
 */
import { fetch as undiciFetch, type Dispatcher } from "undici";
import { mapFleetError } from "./errors.js";
import type { UsageCategory, UsageTracker } from "./usage.js";
import { USER_AGENT } from "./version.js";

/** Default AbortSignal timeout when a caller does not pass timeoutMs. */
export const HTTP_DEFAULT_TIMEOUT_MS = 15_000;

export type FetchLike = (url: string, init: Record<string, unknown>) => Promise<{
  status: number;
  headers: Headers;
  text(): Promise<string>;
  /** Raw bytes; used only for binary downloads (a PDF invoice). Test fakes may leave it out. */
  arrayBuffer?(): Promise<ArrayBuffer>;
}>;

export const defaultFetch: FetchLike = (url, init) =>
  undiciFetch(url, init as Parameters<typeof undiciFetch>[1]) as unknown as ReturnType<FetchLike>;

export type RequestOptions = {
  method: "GET" | "POST";
  url: string;
  token?: string;
  json?: unknown;
  form?: Record<string, string>;
  dispatcher?: Dispatcher;
  timeoutMs?: number;
  /** A public, non-Tesla endpoint (e.g. NHTSA): never sent a token, not counted as Fleet API usage. */
  external?: boolean;
  /**
   * Binary download (a PDF): on success the body is a BinaryBody instead of parsed JSON. Errors
   * (status >= 400) are still JSON and mapped as usual. Asks for application/pdf.
   */
  binary?: { maxBytes: number };
};

/** Body of a successful binary request. `bytes` is null when the download was over maxBytes. */
export type BinaryBody = { binary: true; contentType: string; size: number; bytes: Buffer | null };

export type HttpResponse = { status: number; body: unknown; headers: Headers };

/**
 * Errors raised by a "command" category request (the command itself, not token refresh or
 * pre-checks). Only these can mean "maybe sent"; see classifySendFailure.
 */
export const COMMAND_REQUEST_ERRORS = new WeakSet<object>();

export class Http {
  /** Count of responses < 500 from Fleet API / proxy endpoints (every category except auth) this session. */
  billable = 0;
  constructor(
    private readonly fetchImpl: FetchLike = defaultFetch,
    private readonly usage?: UsageTracker,
  ) {}

  /**
   * One HTTP request. `category` is the Tesla pricing category used by the
   * local usage counter (see usage.ts); every response is counted.
   */
  async request(opts: RequestOptions, category: UsageCategory): Promise<HttpResponse> {
    try {
      return await this.send(opts, category);
    } catch (e) {
      if (category === "command" && e && typeof e === "object") COMMAND_REQUEST_ERRORS.add(e);
      throw e;
    }
  }

  private async send(opts: RequestOptions, category: UsageCategory): Promise<HttpResponse> {
    const headers: Record<string, string> = { "User-Agent": USER_AGENT, Accept: opts.binary ? "application/pdf, application/json" : "application/json" };
    let body: string | undefined;
    if (opts.form) {
      headers["Content-Type"] = "application/x-www-form-urlencoded";
      body = new URLSearchParams(opts.form).toString();
    } else if (opts.json !== undefined) {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(opts.json);
    }
    if (opts.token && !opts.external) headers.Authorization = `Bearer ${opts.token}`;
    let res: Awaited<ReturnType<FetchLike>>;
    const timeoutMs = Math.floor(opts.timeoutMs ?? HTTP_DEFAULT_TIMEOUT_MS);
    try {
      res = await this.fetchImpl(opts.url, {
        method: opts.method,
        headers,
        body,
        dispatcher: opts.dispatcher,
        signal: AbortSignal.timeout(timeoutMs),
        timeoutMs, // so tests can honour the same cap as AbortSignal.timeout
      });
    } catch (e) {
      if (!opts.external) await this.usage?.record(category, undefined);
      throw e;
    }
    if (!opts.external) {
      await this.usage?.record(category, res.status);
      if (category !== "auth" && res.status < 500) this.billable++;
    }
    if (opts.binary && res.status < 400) {
      const contentType = (res.headers.get("content-type") ?? "").split(";")[0].trim().toLowerCase();
      const declared = Number(res.headers.get("content-length"));
      if (Number.isFinite(declared) && declared > opts.binary.maxBytes) {
        return { status: res.status, headers: res.headers, body: { binary: true, contentType, size: declared, bytes: null } satisfies BinaryBody };
      }
      const buf = res.arrayBuffer ? Buffer.from(await res.arrayBuffer()) : Buffer.from(await res.text(), "latin1");
      const bytes = buf.length > opts.binary.maxBytes ? null : buf;
      return { status: res.status, headers: res.headers, body: { binary: true, contentType, size: buf.length, bytes } satisfies BinaryBody };
    }
    const text = await res.text();
    let parsed: unknown = undefined;
    if (text) {
      try {
        parsed = JSON.parse(text);
      } catch {
        // Plain-text success bodies (e.g. GET /status -> "ok") stay text; errors get a structured shape.
        parsed = res.status < 400 ? text.slice(0, 200) : errorBodyFromText(text);
      }
    }
    if (res.status >= 400) throw mapFleetError(res.status, parsed, res.headers);
    return { status: res.status, body: parsed, headers: res.headers };
  }
}

/**
 * Error body that is not plain JSON. Some tesla-http-proxy builds write their own JSON error and
 * then append the forwarded upstream reply (often gzip bytes) to the same response, so the body is
 * "JSON + binary". Use a leading JSON object when there is one; otherwise keep printable text only.
 * Never returns raw binary.
 */
export function errorBodyFromText(text: string): Record<string, unknown> {
  const t = text.trimStart();
  if (t.startsWith("{")) {
    const limit = Math.min(t.length, 8192);
    for (let i = t.indexOf("}"); i !== -1 && i < limit; i = t.indexOf("}", i + 1)) {
      try {
        const v = JSON.parse(t.slice(0, i + 1));
        if (v && typeof v === "object" && !Array.isArray(v)) return { ...(v as Record<string, unknown>), trailingData: t.slice(i + 1).trim() !== "" };
      } catch { /* keep scanning */ }
    }
  }
  return { error: "non_json_response", error_description: printable(text).slice(0, 200) };
}

/** Printable ASCII only (binary and control bytes dropped, whitespace collapsed). */
export function printable(s: string): string {
  return s.replace(/[^\x20-\x7E]+/g, " ").replace(/\s+/g, " ").trim();
}

/** Unwrap the Fleet API `{ response: ... }` envelope. */
export function unwrap<T = unknown>(body: unknown): T {
  if (body && typeof body === "object" && "response" in (body as object)) {
    return (body as { response: T }).response;
  }
  return body as T;
}
