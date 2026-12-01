/**
 * 0.9.1: invoice id path safety (reject "." / ".." and punctuation-only ids) and a streaming
 * 2 MB cap on binary downloads when Content-Length is missing or understated. Placeholders
 * only; every call goes to the in-process fake, so nothing reaches a network.
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { LocalRefusal } from "../src/errors.js";
import { INVOICE_MAX_BYTES, isInvoiceId } from "../src/fleet.js";
import { Http, type BinaryBody, type FetchLike } from "../src/http.js";
import { BASE, VIN, baseEnv, body, bytesStream, connect, setup } from "./helpers.js";
import type { Call } from "./helpers.js";

const SITE = "1234567890";
const invoice = (id: string) => `GET ${BASE}/api/1/dx/charging/invoice/${id}`;
const env = (extra: Record<string, string> = {}) =>
  baseEnv({ TESLA_DEFAULT_VIN: VIN, TESLA_DEFAULT_ENERGY_SITE_ID: SITE, ...extra });
const noWakeOrCommand = (calls: Call[]) =>
  !calls.some((c) => /wake_up|\/command\/|signed_command/.test(c.url) || (c.method !== "GET" && !c.url.includes("/oauth2/") && !c.url.endsWith("/fleet_status")));

test("isInvoiceId: requires a letter or digit and rejects . and ..", () => {
  for (const id of ["a", "A", "1", "a.", ".a", "a..b", "file.pdf", "id_1", "ok-1", `${"x".repeat(128)}`]) {
    assert.equal(isInvoiceId(id), true, id);
  }
  for (const id of ["", ".", "..", "...", "---", "._-", "a/b", "a b", "a?b", "../vehicles", `${"x".repeat(129)}`, "a\nb"]) {
    assert.equal(isInvoiceId(id), false, JSON.stringify(id));
  }
});

test("chargingInvoice and get_charging_invoice refuse . and .. before any request", async () => {
  const { ctx, calls } = setup(env());
  for (const id of [".", "..", "---", "..."]) {
    await assert.rejects(
      () => ctx.fleet.chargingInvoice(id),
      (e: unknown) => e instanceof LocalRefusal && e.code === "invalid_arguments",
      id,
    );
  }
  const c = await connect(ctx);
  for (const id of [".", "..", "---"]) {
    const b = body(await c.callTool({ name: "get_charging_invoice", arguments: { id } }));
    assert.equal(b.code, "invalid_arguments", id);
  }
  assert.equal(calls.length, 0);
});

test("get_charging_invoice: ids with a letter or digit and . _ - are accepted", async () => {
  const { ctx, calls } = setup(env(), {
    [invoice("file.pdf")]: () => ({ status: 200, bytes: new Uint8Array([1, 2, 3]), headers: { "content-type": "application/pdf" } }),
  });
  const c = await connect(ctx);
  const b = body(await c.callTool({ name: "get_charging_invoice", arguments: { id: "file.pdf" } }));
  assert.equal(b.ok, true);
  assert.equal(b.sizeBytes, 3);
  assert.ok(noWakeOrCommand(calls));
});

/** A body stream that counts how many bytes were pulled and whether it was cancelled. */
function countingStream(totalBytes: number, chunkSize: number, state: { read: number; cancelled: boolean }): ReadableStream<Uint8Array> {
  let remaining = totalBytes;
  return new ReadableStream({
    pull(controller) {
      if (remaining <= 0) {
        controller.close();
        return;
      }
      const n = Math.min(chunkSize, remaining);
      remaining -= n;
      state.read += n;
      controller.enqueue(new Uint8Array(n).fill(65));
    },
    cancel() {
      state.cancelled = true;
    },
  });
}

function httpWith(stream: ReadableStream<Uint8Array>, headers: Record<string, string> = {}): Http {
  const fetchImpl: FetchLike = async () => ({
    status: 200,
    headers: new Headers({ "content-type": "application/pdf", ...headers }),
    text: async () => {
      throw new Error("text() should not be used for a binary download");
    },
    body: stream,
  });
  return new Http(fetchImpl);
}

test("binary cap: an oversize Content-Length cancels the stream and does not read it", async () => {
  const state = { read: 0, cancelled: false };
  const stream = countingStream(8_000_000, 64_000, state);
  const http = httpWith(stream, { "content-length": String(8_000_000) });
  const res = await http.request({ method: "GET", url: "https://fleet-api.example.test/invoice", binary: { maxBytes: 2048 }, external: true }, "data");
  const body = res.body as BinaryBody;
  assert.equal(body.bytes, null);
  assert.equal(body.size, 8_000_000);
  assert.equal(state.cancelled, true);
  // A default highWaterMark may prefetch one chunk at construction; Http must not pull the rest.
  assert.ok(state.read <= 64_000, `prefetched ${state.read} bytes`);
  assert.ok(state.read < 8_000_000, "must not read the oversized body");
});

test("binary cap: a missing Content-Length aborts the reader once the cap is passed", async () => {
  const state = { read: 0, cancelled: false };
  const cap = 2048;
  const chunk = 1024;
  const stream = countingStream(100_000, chunk, state);
  const http = httpWith(stream); // no Content-Length
  const res = await http.request({ method: "GET", url: "https://fleet-api.example.test/invoice", binary: { maxBytes: cap }, external: true }, "data");
  const body = res.body as BinaryBody;
  assert.equal(body.bytes, null);
  assert.ok(body.size > cap);
  assert.equal(state.cancelled, true);
  // The cap may be crossed by one queued chunk, and the queue may prefetch one more.
  assert.ok(state.read <= cap + 2 * chunk, `read ${state.read} bytes, cap ${cap}`);
  assert.ok(state.read < 100_000, "must not buffer the whole oversized body");
});

test("binary cap: an understated Content-Length still aborts once the cap is passed", async () => {
  const state = { read: 0, cancelled: false };
  const cap = 2048;
  const chunk = 1024;
  const stream = countingStream(50_000, chunk, state);
  const http = httpWith(stream, { "content-length": "100" }); // lies: body is much larger
  const res = await http.request({ method: "GET", url: "https://fleet-api.example.test/invoice", binary: { maxBytes: cap }, external: true }, "data");
  const body = res.body as BinaryBody;
  assert.equal(body.bytes, null);
  assert.ok(body.size > cap);
  assert.equal(state.cancelled, true);
  assert.ok(state.read <= cap + 2 * chunk, `read ${state.read} bytes, cap ${cap}`);
});

test("binary cap: a body at the cap is kept", async () => {
  const state = { read: 0, cancelled: false };
  const cap = 2048;
  const stream = countingStream(cap, 512, state);
  const http = httpWith(stream);
  const res = await http.request({ method: "GET", url: "https://fleet-api.example.test/invoice", binary: { maxBytes: cap }, external: true }, "data");
  const body = res.body as BinaryBody;
  assert.ok(body.bytes);
  assert.equal(body.size, cap);
  assert.equal(body.bytes.length, cap);
  assert.equal(state.cancelled, false);
  assert.equal(state.read, cap);
});

test("get_charging_invoice: a missing Content-Length over 2 MB is not downloaded", async () => {
  const state = { read: 0, cancelled: false };
  const stream = countingStream(INVOICE_MAX_BYTES + 50_000, 16_384, state);
  const { ctx, calls } = setup(env(), {
    [invoice("oversize-1")]: () => ({
      status: 200,
      headers: { "content-type": "application/pdf" },
      stream,
    }),
  });
  const c = await connect(ctx);
  const b = body(await c.callTool({ name: "get_charging_invoice", arguments: { id: "oversize-1", include_pdf: true } }));
  assert.equal(b.ok, true);
  assert.equal(b.pdfBase64, undefined);
  assert.equal(b.sha256, undefined);
  assert.match(String(b.note), /not downloaded/);
  assert.equal(state.cancelled, true);
  assert.ok(state.read < INVOICE_MAX_BYTES + 50_000, "must not pull the whole oversized body");
  assert.ok(noWakeOrCommand(calls));
});

test("bytesStream helper still serves a small PDF through the cap path", async () => {
  let cancelled = false;
  const pdf = new Uint8Array(Buffer.from("%PDF-1.4\nok\n%%EOF\n"));
  const http = httpWith(bytesStream(pdf, () => { cancelled = true; }, 4));
  const res = await http.request({ method: "GET", url: "https://fleet-api.example.test/invoice", binary: { maxBytes: 1024 }, external: true }, "data");
  const body = res.body as BinaryBody;
  assert.ok(body.bytes);
  assert.equal(body.size, pdf.byteLength);
  assert.equal(cancelled, false);
});
