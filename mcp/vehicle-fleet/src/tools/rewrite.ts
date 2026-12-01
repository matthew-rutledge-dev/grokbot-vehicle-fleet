import { FleetApiError } from "../errors.js";

/**
 * Rethrow a FleetApiError with a clearer code and message for one HTTP status (the request was sent
 * and billed, so this stays a FleetApiError, never a LocalRefusal). Any other error is rethrown as is.
 */
export function rewrite(e: unknown, rules: Record<number, { code: string; message: string; hint?: string }>): never {
  if (e instanceof FleetApiError) {
    const r = rules[e.info.status];
    if (r) throw new FleetApiError({ ...e.info, code: r.code, message: r.message, hint: r.hint ?? e.info.hint });
  }
  throw e;
}
