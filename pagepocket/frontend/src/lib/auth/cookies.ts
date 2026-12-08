/**
 * Session cookie names. The `__Host-` prefix makes the BROWSER enforce
 * host-only delivery (no Domain attribute, Path=/, Secure): a regression that
 * re-adds `Domain=` or drops `Secure` makes the browser reject the cookie
 * (a visible login failure) instead of silently leaking sessions to every
 * subdomain. Every reader/writer imports these constants.
 * (scripts/marketing-captures.mjs cannot import TS — keep its literal in sync.)
 */
export const PP_ACCESS_COOKIE = "__Host-pp_access";
export const PP_REFRESH_COOKIE = "__Host-pp_refresh";

// Pre-`__Host-` names. Never read; only cleared (see clearAuthCookies).
const LEGACY_ACCESS_COOKIE = "pp_access";
const LEGACY_REFRESH_COOKIE = "pp_refresh";
const LEGACY_COOKIE_DOMAIN = "pagepocket.app";

type CookieOptions = {
  httpOnly?: boolean;
  secure?: boolean;
  sameSite?: "lax" | "strict" | "none";
  path?: string;
  /** Only for clearing legacy Domain-scoped cookies; never set on new cookies. */
  domain?: string;
  expires?: Date;
  maxAge?: number;
};

type CookieSetter = {
  set: (name: string, value: string, opts: CookieOptions) => void;
};

type AuthTokenPayload = {
  access: string;
  /** Omitted/empty when the gateway did not rotate the refresh token. */
  refresh?: string;
};

// Cookie lifetime is transport only (design D10): the browser must not delete
// pp_access when the 1 h access-token value expires — the gateway enforces
// the value TTL on every use, and the /api/pp refresh primitive rotates it.
const THIRTY_DAYS_MS = 30 * 24 * 60 * 60 * 1000;

const COOKIE_OPTS: CookieOptions = {
  httpOnly: true,
  // Unconditional: required by the __Host- prefix. Browsers treat
  // http://localhost as secure, so local dev keeps working.
  secure: true,
  sameSite: "lax",
  path: "/",
};

export function setAuthCookies(
  response: CookieSetter,
  tokens: AuthTokenPayload,
) {
  response.set(PP_ACCESS_COOKIE, tokens.access, {
    ...COOKIE_OPTS,
    expires: new Date(Date.now() + THIRTY_DAYS_MS),
  });
  // Never write an empty pp_refresh cookie — an empty value would look like a
  // live refresh token to the proxy guard and the refresh primitive.
  if (tokens.refresh) {
    response.set(PP_REFRESH_COOKIE, tokens.refresh, {
      ...COOKIE_OPTS,
      expires: new Date(Date.now() + THIRTY_DAYS_MS),
    });
  }
}

export function clearAuthCookies(response: CookieSetter) {
  response.set(PP_ACCESS_COOKIE, "", { ...COOKIE_OPTS, maxAge: 0 });
  response.set(PP_REFRESH_COOKIE, "", { ...COOKIE_OPTS, maxAge: 0 });
  // A host-only delete does NOT remove a Domain-scoped cookie: also clear the
  // legacy names with the OLD attributes so stale credentials do not linger
  // for their remaining 30 days.
  for (const name of [LEGACY_ACCESS_COOKIE, LEGACY_REFRESH_COOKIE]) {
    response.set(name, "", {
      path: "/",
      domain: LEGACY_COOKIE_DOMAIN,
      maxAge: 0,
    });
  }
}
