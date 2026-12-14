import { NextRequest, NextResponse } from "next/server";
import { API_GATEWAY_URL } from "@/lib/env";
import { forwardedClientIpHeadersFrom } from "@/lib/api/client-ip";

/**
 * Proxy route for the gift-link redemption (pro-gift-links).
 *
 * The /pro page (unauthenticated by design — the gift activates Pro
 * instantly on click, no sign-in) POSTs the emailed raw token here. The
 * route lives OUTSIDE the /api/pp proxy on purpose: /api/pp forwards the
 * session cookies through its auth/refresh machinery and its upstream
 * allow-list covers only the archive/library/search/share/auth families —
 * widening that security-sensitive list for one public endpoint would drag
 * the whole /account surface behind the cookie session. Same pattern as the
 * /api/v1/auth proxy: an explicit per-route handler that returns the RAW
 * gateway JSON (success body and the constant 400 `detail` alike) so the
 * client maps the fixed contract strings to friendly copy.
 *
 * Redemption MUST be a JS POST (never a plain GET to the gateway): email
 * scanners that prefetch URLs do not run JS, so they can reach this route
 * but can never fire it — the link is only consumed by a genuine click.
 */

const API_BASE = API_GATEWAY_URL;

export async function POST(request: NextRequest) {
  // Forward the inbound client IP chain (rate-limit identity on the
  // gateway — see client-ip.ts) as a single trusted value. No cookies and
  // no Authorization: the endpoint is token-credentialed, not
  // session-credentialed — and a stale gift link must never ride (or
  // disturb) an unrelated session.
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...forwardedClientIpHeadersFrom(request.headers),
  };

  const body = await request.text();

  const gatewayResponse = await fetch(`${API_BASE}/account/pro/redeem`, {
    method: "POST",
    cache: "no-store",
    headers,
    ...(body ? { body } : {}),
  });

  // Return the raw gateway response — the client owns the mapping
  // (200 → success card; 400 → friendly invalid-link copy).
  const responseBody = await gatewayResponse.text();
  return new NextResponse(responseBody, {
    status: gatewayResponse.status,
    headers: { "Content-Type": "application/json" },
  });
}
