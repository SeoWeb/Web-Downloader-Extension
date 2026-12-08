/**
 * policyFetch — the shared fetch security policy for resource URLs chosen by
 * an archived page (design D9, change `extension-auth-and-queue-reliability`).
 *
 * This module owns the policy primitives that used to live in RequestQueue.ts
 * (re-exported from there for backward compatibility) so that every caller —
 * the RequestQueue, the server-session resume loop, and the message handler's
 * checkpoint construction — enforces ONE policy without importing the queue
 * itself (the queue instantiates heavy singletons at module load).
 *
 * Resource URLs are chosen by the archived page. With <all_urls> host
 * permissions every response is readable by the extension, and the archive is
 * uploaded — so a hostile page could otherwise pull the user's logged-in
 * responses from other sites, or intranet/router pages, into its archive.
 *   (a) only http/https is ever fetched;
 *   (b) loopback / private / link-local / CGNAT / unique-local IP literals and
 *       localhost / *.local / *.internal / single-label hosts are refused
 *       unless the archived document is itself on such a host;
 *   (c) cookies are only sent to the archived document's own origin / site,
 *       and a response that was reached through a redirect off that site is
 *       never delivered credentialed (it is re-requested cookieless);
 *   (d) the initial URL is checked BEFORE it is requested, and the FINAL
 *       (post-redirect) URL is checked after the fact: a response that
 *       landed on a disallowed host is discarded unread.
 * When the request carries no `documentUrl` the safe behaviour applies
 * (credentials omitted, private hosts refused).
 * Limitation: a public hostname that DNS-resolves to a private address
 * cannot be detected from an extension (no resolver API).
 *
 * ---------------------------------------------------------------------------
 * Redirect handling — what an MV3 extension can and cannot enforce
 * ---------------------------------------------------------------------------
 * In a Chromium MV3 service worker a `redirect: "manual"` fetch ALWAYS
 * yields an `opaqueredirect` filtered response (status 0, no readable
 * `Location`), so per-hop inspection from `fetch()` is impossible. This
 * module therefore does NOT pretend to validate hops: it issues ONE request
 * with `redirect: "follow"` and the correct credential mode, then validates
 * `response.url` (the final URL) and discards the response if it is not
 * allowed. Consequences, stated honestly:
 *   - intermediate hops are contacted by the browser and are NOT checked;
 *     only the destination is. The extension never reads a body from a
 *     disallowed destination (the response is cancelled unread), but the
 *     browser may have issued a request to it (blind GET, no body exposed);
 *   - the hop limit is the browser's own (Chromium: 20); the extension
 *     cannot enforce a smaller one;
 *   - cookies on a followed chain follow the browser's per-hop cookie rules.
 *     If the final URL is outside the archived document's site, the
 *     credentialed response is dropped and the resource is re-requested
 *     cookieless (only for credentialed cross-site redirects; ordinary
 *     redirects cost a single request).
 * A cheap real per-hop mechanism (chrome.webRequest / declarativeNetRequest
 * redirect observation) would need extra permissions and was not adopted.
 */

import { RequestQueueError } from "../types/queue";

// ---------------------------------------------------------------------------
// Fetch security policy primitives (moved from RequestQueue.ts verbatim)
// ---------------------------------------------------------------------------

/** Hostname suffixes that only resolve inside a local network. */
const INTERNAL_HOST_SUFFIXES = [
  ".localhost",
  ".local",
  ".internal",
  ".intranet",
  ".lan",
  ".home.arpa",
] as const;

function parseIPv4(host: string): number[] | null {
  const match = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(host);
  if (!match) return null;
  const octets = match.slice(1).map(Number);
  return octets.every((o) => o <= 255) ? octets : null;
}

function isPrivateIPv4([a, b]: number[]): boolean {
  return (
    a === 0 || // "this network"
    a === 10 || // RFC 1918
    a === 127 || // loopback
    (a === 100 && b >= 64 && b <= 127) || // CGNAT (RFC 6598)
    (a === 169 && b === 254) || // link-local
    (a === 172 && b >= 16 && b <= 31) || // RFC 1918
    (a === 192 && b === 168) || // RFC 1918
    (a === 192 && b === 0) || // IETF protocol assignments (192.0.0/24 + 192.0.2/24)
    (a === 198 && (b === 18 || b === 19)) || // benchmarking
    a >= 224 // multicast + reserved + broadcast
  );
}

/** Expand an IPv6 literal (no brackets) into 8 hextets, or null. */
function parseIPv6(host: string): number[] | null {
  let text = host;
  const tail: number[] = [];
  const v4 = /(\d{1,3}(?:\.\d{1,3}){3})$/.exec(text);
  if (v4) {
    const octets = parseIPv4(v4[1]);
    if (!octets) return null;
    tail.push((octets[0] << 8) | octets[1], (octets[2] << 8) | octets[3]);
    text = text.slice(0, -v4[1].length);
    if (text.endsWith(":") && !text.endsWith("::")) text = text.slice(0, -1);
  }
  const halves = text.split("::");
  if (halves.length > 2) return null;
  const toHextets = (part: string): number[] | null => {
    if (!part) return [];
    const out: number[] = [];
    for (const piece of part.split(":")) {
      if (!/^[0-9a-f]{1,4}$/i.test(piece)) return null;
      out.push(parseInt(piece, 16));
    }
    return out;
  };
  const head = toHextets(halves[0]);
  const rest = halves.length === 2 ? toHextets(halves[1]) : [];
  if (!head || !rest) return null;
  const explicit = head.length + rest.length + tail.length;
  if (halves.length === 1) {
    return explicit === 8 ? [...head, ...tail] : null;
  }
  if (explicit > 7) return null;
  return [...head, ...new Array(8 - explicit).fill(0), ...rest, ...tail];
}

function isPrivateIPv6(h: number[]): boolean {
  const allZeroPrefix = (n: number) => h.slice(0, n).every((x) => x === 0);
  if (allZeroPrefix(8)) return true; // ::
  if (allZeroPrefix(7) && h[7] === 1) return true; // ::1
  if ((h[0] & 0xfe00) === 0xfc00) return true; // fc00::/7 unique-local
  if ((h[0] & 0xffc0) === 0xfe80) return true; // fe80::/10 link-local
  if ((h[0] & 0xffc0) === 0xfec0) return true; // fec0::/10 site-local
  if ((h[0] & 0xff00) === 0xff00) return true; // multicast
  const embedded = [h[6] >> 8, h[6] & 0xff, h[7] >> 8, h[7] & 0xff];
  // IPv4-mapped (::ffff:a.b.c.d), IPv4-compatible (::a.b.c.d), NAT64 (64:ff9b::/96)
  if (allZeroPrefix(5) && (h[5] === 0xffff || h[5] === 0)) {
    return isPrivateIPv4(embedded);
  }
  if (h[0] === 0x64 && h[1] === 0xff9b && h.slice(2, 6).every((x) => x === 0)) {
    return isPrivateIPv4(embedded);
  }
  return false;
}

/** Whether a host is an IP literal (as normalized by the URL parser). */
function isIpLiteral(hostname: string): boolean {
  return hostname.startsWith("[") || parseIPv4(hostname) !== null;
}

/**
 * Whether a URL hostname (as normalized by `new URL()`: lower-case, IPv4
 * shorthand/hex canonicalized, IPv6 bracketed) is loopback, private,
 * link-local, CGNAT, unique-local, or an intranet-only name.
 */
export function isPrivateOrInternalHost(rawHostname: string): boolean {
  const hostname = rawHostname.toLowerCase().replace(/\.+$/, "");
  if (!hostname) return true;
  if (hostname.startsWith("[")) {
    const hextets = parseIPv6(hostname.slice(1, -1));
    return hextets === null ? true : isPrivateIPv6(hextets);
  }
  const ipv4 = parseIPv4(hostname);
  if (ipv4) return isPrivateIPv4(ipv4);
  if (hostname === "localhost") return true;
  if (INTERNAL_HOST_SUFFIXES.some((suffix) => hostname.endsWith(suffix))) {
    return true;
  }
  // Single-label names ("router", "intranet") resolve via local search domains.
  return !hostname.includes(".");
}

function parseHttpUrl(url: string | undefined): URL | null {
  if (!url) return null;
  try {
    const parsed = new URL(url);
    return parsed.protocol === "http:" || parsed.protocol === "https:"
      ? parsed
      : null;
  } catch {
    return null;
  }
}

/**
 * Policy check for a resource URL chosen by an archived page. Returns a
 * human-readable refusal reason, or null when the fetch is allowed.
 */
export function getFetchPolicyViolation(
  resourceUrl: string,
  documentUrl?: string,
): string | null {
  const resource = parseHttpUrl(resourceUrl);
  if (!resource) {
    return "only http(s) resource URLs may be fetched";
  }
  if (!isPrivateOrInternalHost(resource.hostname)) return null;
  const document = parseHttpUrl(documentUrl);
  if (
    document &&
    (document.hostname === resource.hostname ||
      isPrivateOrInternalHost(document.hostname))
  ) {
    // The user is deliberately archiving a page on this local network.
    return null;
  }
  return `private/intranet host ${resource.hostname} is not fetched for a public page`;
}

/**
 * Whether cookies may be sent with a resource fetch: only when the resource
 * is same-origin with the archived document, or same-site in the narrow
 * sense of being the document's host (minus a leading `www.`) or one of its
 * subdomains — never to a third-party origin chosen by the page, and never
 * downgraded from https to http. Without a document URL: never.
 */
export function shouldSendCredentials(
  resourceUrl: string,
  documentUrl?: string,
): boolean {
  const resource = parseHttpUrl(resourceUrl);
  const document = parseHttpUrl(documentUrl);
  if (!resource || !document) return false;
  if (resource.origin === document.origin) return true;
  if (document.protocol === "https:" && resource.protocol !== "https:") {
    return false;
  }
  if (isIpLiteral(resource.hostname) || isIpLiteral(document.hostname)) {
    return false; // IP literals: exact origin match only
  }
  const docHost = document.hostname.replace(/\.$/, "");
  const resHost = resource.hostname.replace(/\.$/, "");
  const base = docHost.startsWith("www.") ? docHost.slice(4) : docHost;
  if (!base.includes(".")) return false;
  return resHost === base || resHost.endsWith("." + base);
}

// ---------------------------------------------------------------------------
// policyFetch — policy-enforcing fetch (initial URL before, final URL after)
// ---------------------------------------------------------------------------

export interface PolicyFetchOptions {
  /**
   * The archived document's URL — the document the fetch policy judges every
   * URL (initial and final) against. Omit for "no document known" (safe
   * behaviour: cookieless, private hosts refused).
   */
  documentUrl?: string;
  /** Cancellation/timeout signal; applies to the whole request. */
  signal?: AbortSignal;
  /**
   * "auto" (default) chooses credentials via `shouldSendCredentials` for the
   * initial URL. An explicit RequestCredentials forces that mode for the
   * request (a credentialed response that ended off-site is still dropped
   * and re-requested cookieless).
   */
  credentials?: RequestCredentials | "auto";
  /** Request headers (User-Agent, Accept, Referer, caller hints, ...). */
  headers?: Record<string, string>;
  /** Informational — names the resource in logs/refusal messages. */
  resourceType?: string;
}

export interface PolicyFetchResult {
  response: Response;
  /** Whether the returned response was fetched WITH cookies. */
  usedCredentials: boolean;
}

interface FetchOptions {
  headers?: Record<string, string>;
  signal?: AbortSignal;
}

/** Issue one GET following redirects with the given credentials decision. */
async function fetchFollowing(
  url: string,
  credentials: RequestCredentials,
  { headers, signal }: FetchOptions,
): Promise<Response> {
  return await fetch(url, {
    method: "GET",
    headers,
    mode: "cors",
    redirect: "follow",
    credentials,
    signal,
  });
}

/** Cancel an unread body without surfacing errors. */
function discard(response: Response): void {
  try {
    void response.body?.cancel().catch(() => undefined);
  } catch {
    // Stubbed/locked bodies in tests or exotic environments — ignore.
  }
}

/**
 * Fetch `url` under the archive fetch policy (design D9).
 *
 * - Refuses the initial URL — non-http(s) schemes, private/intranet hosts for
 *   public pages — BEFORE any request is issued ("blocked" RequestQueueError).
 * - Issues ONE `redirect: "follow"` request (credentials only for the
 *   document's own site) and checks `response.url`: a final URL that violates
 *   the policy fails with a `blocked` error and the response is discarded
 *   unread. Intermediate hops cannot be inspected from an MV3 service worker
 *   (see the module doc) and are therefore not validated, nor is the hop
 *   count bounded by this module.
 * - A credentialed request that ends off-site, or fails at the network/CORS
 *   level, is re-requested once cookieless.
 *
 * Abort rejections (caller `signal`) propagate unchanged so callers can
 * distinguish user cancellation/timeouts from policy refusals.
 */
export async function policyFetch(
  url: string,
  options: PolicyFetchOptions = {},
): Promise<PolicyFetchResult> {
  const { documentUrl, signal } = options;
  const fetchOptions: FetchOptions = { headers: options.headers, signal };

  // (a)/(b) Refuse the initial URL before any request is issued.
  const initialViolation = getFetchPolicyViolation(url, documentUrl);
  if (initialViolation) {
    throw new RequestQueueError(
      `Blocked ${options.resourceType ? options.resourceType + " " : ""}${url}: ${initialViolation}`,
      "blocked",
    );
  }

  // (c) Cookies only for the archived document's own origin/site.
  const credentialed =
    options.credentials === undefined || options.credentials === "auto"
      ? shouldSendCredentials(url, documentUrl)
      : options.credentials === "include";

  /** Refuse a response whose final URL is disallowed; discard it unread. */
  const assertFinalUrlAllowed = (response: Response): void => {
    const finalUrl = response.url;
    if (!finalUrl || finalUrl === url) return;
    const violation = getFetchPolicyViolation(finalUrl, documentUrl);
    if (violation) {
      discard(response);
      throw new RequestQueueError(
        `Blocked redirect ${url} -> ${finalUrl}: ${violation}`,
        "blocked",
      );
    }
  };

  let usedCredentials = credentialed;
  let response: Response;
  try {
    response = await fetchFollowing(
      url,
      credentialed ? "include" : "omit",
      fetchOptions,
    );
  } catch (error) {
    // A credentialed CORS request can fail where a cookieless one succeeds
    // (e.g. a same-site asset redirecting to a wildcard-CORS CDN). Aborts
    // are never retried.
    if (!credentialed || signal?.aborted) throw error;
    if (error instanceof DOMException && error.name === "AbortError") {
      throw error;
    }
    usedCredentials = false;
    response = await fetchFollowing(url, "omit", fetchOptions);
  }
  assertFinalUrlAllowed(response);

  // The chain left the document's site while carrying cookies: never
  // deliver that response — re-request cookieless instead.
  if (
    usedCredentials &&
    response.url &&
    response.url !== url &&
    !shouldSendCredentials(response.url, documentUrl)
  ) {
    discard(response);
    usedCredentials = false;
    response = await fetchFollowing(url, "omit", fetchOptions);
    assertFinalUrlAllowed(response);
  }

  return { response, usedCredentials };
}
