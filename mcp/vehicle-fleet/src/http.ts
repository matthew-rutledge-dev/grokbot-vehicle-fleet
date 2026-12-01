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
  /**
   * Optional body stream. When present, a binary download reads from it and cancels
   * once the size cap is exceeded, so a missing or understated Content-Length cannot
   * buffer an oversized body. Test fakes may leave it out.
   */
  body?: ReadableStream<Uint8Array> | null;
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
      const body = await readBinaryCapped(res, opts.binary.maxBytes);
      return { status: res.status, headers: res.headers, body: { binary: true, contentType, ...body } satisfies BinaryBody };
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
 * Read a binary body up to maxBytes. If Content-Length is already over the cap, the
 * stream is cancelled and nothing is buffered. Otherwise the body is read in chunks
 * and cancelled as soon as the cap is exceeded (covers a missing or understated
 * Content-Length). Returns bytes: null when the body is over the cap. A cancel or
 * abort from that path is swallowed so the caller gets this result, not a raw
 * AbortError.
 */
async function readBinaryCapped(
  res: Awaited<ReturnType<FetchLike>>,
  maxBytes: number,
): Promise<{ size: number; bytes: Buffer | null }> {
  const declared = Number(res.headers.get("content-length"));
  const declaredOver = Number.isFinite(declared) && declared > maxBytes;
  if (declaredOver) {
    await cancelBody(res.body);
    return { size: declared, bytes: null };
  }
  if (res.body && typeof res.body.getReader === "function") {
    const reader = res.body.getReader();
    const chunks: Uint8Array[] = [];
    let size = 0;
    try {
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        if (!value || value.byteLength === 0) continue;
        size += value.byteLength;
        if (size > maxBytes) {
          await cancelReader(reader);
          return { size, bytes: null };
        }
        chunks.push(value);
      }
    } catch (e) {
      if (size > maxBytes) return { size, bytes: null };
      throw e;
    }
    return { size, bytes: Buffer.concat(chunks, size) };
  }
  const buf = res.arrayBuffer ? Buffer.from(await res.arrayBuffer()) : Buffer.from(await res.text(), "latin1");
  return { size: buf.length, bytes: buf.length > maxBytes ? null : buf };
}

async function cancelBody(body: ReadableStream<Uint8Array> | null | undefined): Promise<void> {
  if (!body || typeof body.cancel !== "function") return;
  try {
    await body.cancel("payload_too_large");
  } catch {
    // already closed, or a test fake without cancel
  }
}

async function cancelReader(reader: ReadableStreamDefaultReader<Uint8Array>): Promise<void> {
  try {
    await reader.cancel("payload_too_large");
  } catch {
    // already closed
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
