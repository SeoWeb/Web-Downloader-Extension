import "server-only";

/**
 * CSRF defense for cookie-authenticated, state-changing route handlers
 * (/api/pp/* unsafe methods, /api/session logout + the password BFF routes).
 * SameSite=Lax alone is not enough (same-site subdomains, older browsers,
 * top-level POST edge cases), so unsafe requests must PROVE they come from
 * this app's own origin:
 *
 *  1. `Origin` present → its host must equal the request's public host
 *     (the `Host` header nginx forwards — a cross-site attacker cannot set
 *     it, and the browser always sends the target host). `Origin: null`
 *     (sandboxed/opaque contexts) is rejected.
 *  2. `Origin` absent → `Sec-Fetch-Site: same-origin` is accepted; any
 *     other Sec-Fetch-Site value is rejected.
 *  3. Neither → the `Referer` origin's host must equal the request host.
 *  4. Otherwise → 403.
 *
 * Safe methods (GET/HEAD/OPTIONS) are never checked, so the Google OAuth
 * GET callback/start and archived-file GETs are unaffected.
 */
const SAFE_METHODS = new Set(["GET", "HEAD", "OPTIONS"]);

type RequestLike = {
  method: string;
  url: string;
  headers: Headers;
};

/** Host the browser actually addressed (Host header; request.url fallback). */
function requestHost(request: RequestLike): string {
  const host = request.headers.get("host")?.trim().toLowerCase();
  if (host) return host;
  return new URL(request.url).host.toLowerCase();
}

function hostOf(value: string): string | null {
  try {
    const url = new URL(value);
    if (url.protocol !== "https:" && url.protocol !== "http:") return null;
    return url.host.toLowerCase();
  } catch {
    return null;
  }
}

/** True when an unsafe request demonstrably originates from this app. */
export function isSameOriginRequest(request: RequestLike): boolean {
  if (SAFE_METHODS.has(request.method.toUpperCase())) return true;
  const expectedHost = requestHost(request);

  const origin = request.headers.get("origin");
  if (origin !== null) {
    return hostOf(origin) === expectedHost;
  }

  const fetchSite = request.headers.get("sec-fetch-site");
  if (fetchSite !== null) {
    return fetchSite.trim().toLowerCase() === "same-origin";
  }

  const referer = request.headers.get("referer");
  if (referer) {
    return hostOf(referer) === expectedHost;
  }
  return false;
}

/**
 * Returns a 403 Response for a cross-site unsafe request, or null when the
 * request may proceed. Call first thing in every cookie-authenticated
 * state-changing handler.
 */
export function rejectCrossSiteRequest(request: RequestLike): Response | null {
  if (isSameOriginRequest(request)) return null;
  return new Response(
    JSON.stringify({ error: "Cross-site request rejected" }),
    {
      status: 403,
      headers: { "Content-Type": "application/json" },
    },
  );
}
