/**
 * Post-login redirect sanitizer (open-redirect defense). Returns the given
 * value only when it is unambiguously a same-origin, root-relative path;
 * anything else collapses to the safe default "/app".
 *
 * Layered checks — any failure rejects:
 *  1. No ASCII control characters (\x00-\x1f, \x7f) or raw whitespace:
 *     URL parsers strip tab/newline/CR anywhere in the input, so
 *     "/\t/evil.com" would otherwise normalize to "//evil.com".
 *  2. No backslashes: WHATWG parsers treat "\" as "/" for special schemes
 *     ("/\evil.com" → "//evil.com").
 *  3. Exactly one leading "/" (never "//", protocol-relative).
 *  4. The same rules hold for the once-percent-decoded form, so encoded
 *     variants ("/%2F%2Fevil", "/%5Cevil", "/%09/evil") are rejected even if
 *     a later hop decodes them.
 *  5. Resolving the value against a fixed sentinel origin must stay on that
 *     origin (catches "https:evil", "/\\evil" variants and anything else a
 *     real URL parser would send off-site).
 */
const DEFAULT_REDIRECT = "/app";
const SENTINEL_ORIGIN = "https://pagepocket.app";
const FORBIDDEN_RAW = /[\x00-\x20\x7f\\]/;
// The decoded form may legitimately contain spaces (e.g. "?q=a%20b"), but
// never control characters or backslashes.
const FORBIDDEN_DECODED = /[\x00-\x1f\x7f\\]/;

function isSafeRelativePath(value: string, forbidden: RegExp): boolean {
  if (forbidden.test(value)) return false;
  if (!value.startsWith("/")) return false;
  if (value.startsWith("//")) return false;
  return true;
}

export function validateRedirect(redirect: string | null): string {
  if (!redirect) return DEFAULT_REDIRECT;
  if (!isSafeRelativePath(redirect, FORBIDDEN_RAW)) return DEFAULT_REDIRECT;

  let decoded: string;
  try {
    decoded = decodeURIComponent(redirect);
  } catch {
    return DEFAULT_REDIRECT; // malformed percent-encoding
  }
  if (!isSafeRelativePath(decoded, FORBIDDEN_DECODED)) return DEFAULT_REDIRECT;

  try {
    if (new URL(redirect, SENTINEL_ORIGIN).origin !== SENTINEL_ORIGIN) {
      return DEFAULT_REDIRECT;
    }
    if (new URL(decoded, SENTINEL_ORIGIN).origin !== SENTINEL_ORIGIN) {
      return DEFAULT_REDIRECT;
    }
  } catch {
    return DEFAULT_REDIRECT;
  }
  return redirect;
}
