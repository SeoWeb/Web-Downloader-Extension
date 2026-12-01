import "server-only";
import { isIP } from "node:net";

/**
 * Client-IP forwarding (client-identity-propagation / design D3).
 *
 * Topology: browser → Cloudflare → nginx → this Next server → gateway.
 * Every header the browser itself sends is attacker-controlled, including
 * the LEFT part of X-Forwarded-For — so the inbound chain must never be
 * forwarded verbatim. Instead exactly ONE trusted address is derived here
 * and forwarded as a single-entry `X-Forwarded-For` (the gateway, whose
 * peer — this server — is in TRUSTED_PROXIES, keys its limiter on it):
 *
 *  1. `CF-Connecting-IP` — set by the Cloudflare edge (overwriting any
 *     client-supplied value) and passed through by nginx. Trustworthy ONLY
 *     because nginx is reachable exclusively from Cloudflare.
 *  2. `X-Real-IP` — set by nginx to the address it observed
 *     (`$remote_addr`, real-ip-restored when configured).
 *  3. The LAST `X-Forwarded-For` hop — the entry the local nginx appended
 *     via `$proxy_add_x_forwarded_for` (everything left of it is
 *     client-supplied).
 *
 * Values that are not syntactically valid IP addresses are skipped, so a
 * garbage header can never become a rate-limit key. If nothing valid is
 * found, no forwarding header is sent (the gateway then keys on its peer).
 *
 * Server-side only: read from the inbound request headers (route handlers
 * / server components) — never derived from client-rendered code.
 */
function validIp(value: string | null | undefined): string | null {
  const candidate = value?.trim();
  if (!candidate) return null;
  return isIP(candidate) !== 0 ? candidate : null;
}

export function trustedClientIpFrom(inboundHeaders: Headers): string | null {
  const cf = validIp(inboundHeaders.get("cf-connecting-ip"));
  if (cf) return cf;
  const realIp = validIp(inboundHeaders.get("x-real-ip"));
  if (realIp) return realIp;
  const chain = inboundHeaders.get("x-forwarded-for");
  if (chain) {
    const hops = chain.split(",");
    return validIp(hops[hops.length - 1]);
  }
  return null;
}

export function forwardedClientIpHeadersFrom(
  inboundHeaders: Headers,
): Record<string, string> {
  const clientIp = trustedClientIpFrom(inboundHeaders);
  return clientIp ? { "X-Forwarded-For": clientIp } : {};
}
