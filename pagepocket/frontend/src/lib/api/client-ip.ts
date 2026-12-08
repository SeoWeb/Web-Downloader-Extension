import "server-only";
import { isIP } from "node:net";

/**
 * Client-IP forwarding (client-identity-propagation / design D3;
 * origin-access-control).
 *
 * Topology: browser → Cloudflare → nginx → this Next server → gateway.
 * Every header the browser itself sends is attacker-controlled, including
 * the LEFT part of X-Forwarded-For — so the inbound chain must never be
 * forwarded verbatim. Instead exactly ONE trusted address is derived here
 * and forwarded as a single-entry `X-Forwarded-For` (the gateway, whose
 * peer — this server — is in TRUSTED_PROXIES, keys its limiter on it):
 *
 *  1. `X-Real-IP` — set by nginx to `$remote_addr`. This is the
 *     authoritative value BECAUSE of the origin-access-control edge: the
 *     Cloudflare-only nginx allow-list plus `set_real_ip_from`
 *     real-IP restoration means nginx overwrites `X-Real-IP` with the
 *     verified client address, so a client-supplied value never survives
 *     the hop. While the edge is not yet enforced, an attacker hitting the
 *     origin directly can spoof this header — which is why the fallback
 *     below never accepts a raw Cloudflare header on its behalf.
 *  2. `CF-Connecting-IP` — accepted only in two cases:
 *       a. it EQUALS the `X-Real-IP` value (two independent views of the
 *          same address — with `X-Real-IP` checked first this changes
 *          nothing about the result, it only documents why agreement is
 *          harmless), or
 *       b. `X-Real-IP` carries no valid address AND the operator has set
 *          `TRUST_CF_CONNECTING_IP=true` — an explicit assertion that the
 *          origin is Cloudflare-only (origin-access-control deployed).
 *     A raw CF-Connecting-IP is otherwise ignored: until the edge is
 *     enforced, a direct-to-origin client can set it to anything.
 *  3. The LAST `X-Forwarded-For` hop — the entry the local nginx appended
 *     (everything left of it is client-supplied).
 *
 * Values that are not syntactically valid IP addresses are skipped, so a
 * garbage header can never become a rate-limit key, and a header whose
 * only value is invalid is treated like an absent one. If nothing valid
 * is found, no forwarding header is sent (the gateway then keys on its
 * peer). The derived address is forwarded as `X-Forwarded-For` ONLY —
 * `CF-Connecting-IP` itself is never re-forwarded to the gateway (see
 * forwardedClientIpHeadersFrom), so gateway-side CF handling can never be
 * fed with a client-controllable value.
 *
 * Server-side only: read from the inbound request headers (route handlers
 * / server components) — never derived from client-rendered code.
 */

/**
 * Explicit operator assertion that the origin is reachable ONLY through
 * Cloudflare (origin-access-control deployed), which makes a raw
 * `CF-Connecting-IP` safe to trust when nginx's `X-Real-IP` is absent.
 * Deliberately strict: only the literal string `true` (case-insensitive,
 * surrounding whitespace tolerated) enables it — `1`, `yes`, or a missing
 * variable all keep the raw CF header untrusted.
 */
function cfConnectingIpTrusted(): boolean {
  return process.env.TRUST_CF_CONNECTING_IP?.trim().toLowerCase() === "true";
}
function validIp(value: string | null | undefined): string | null {
  const candidate = value?.trim();
  if (!candidate) return null;
  return isIP(candidate) !== 0 ? candidate : null;
}

export function trustedClientIpFrom(inboundHeaders: Headers): string | null {
  const realIp = validIp(inboundHeaders.get("x-real-ip"));
  if (realIp) return realIp;
  // No valid X-Real-IP: the CF header is consulted only under the explicit
  // flag (equality with a valid X-Real-IP is already covered above — same
  // value either way). A spoofed CF header falls through to the XFF hop.
  const cf = validIp(inboundHeaders.get("cf-connecting-ip"));
  if (cf && cfConnectingIpTrusted()) return cf;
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
