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
 *   (c) cookies are only sent to the archived document's own origin / site —
 *       re-decided per redirect hop, so a cross-site hop is always cookieless;
 *   (d) redirect hops are validated with the same policy BEFORE they are
 *       requested, and a chain is bounded by `MAX_REDIRECT_HOPS`.
 * When the request carries no `documentUrl` the safe behaviour applies
 * (credentials omitted, private hosts refused).
 * Limitation: a public hostname that DNS-resolves to a private address
 * cannot be detected from an extension (no resolver API).
 *
 * ---------------------------------------------------------------------------
 * Redirect handling — verified manual-redirect semantics (design D9, task 6.2)
 * ---------------------------------------------------------------------------
 * `policyFetch` issues the initial request with `redirect: "manual"` and then
 * follows redirects itself, validating every `Location` hop before requesting
 * it — IF the Location is readable. Chromium's MV3 service worker returns an
 * `opaqueredirect` filtered response for manual-redirect fetches (status 0,
 * empty header list — no readable `Location`), even with host permissions:
 * host permissions grant CORS-pass and body readability, but the
 * manual-redirect filter is applied regardless (this is the standardized
 * "opaqueredirect" response). The codebase already models this: the
 * credentialed path in RequestQueue.executeRequest branches on
 * `response.type === "opaqueredirect"` after issuing a `redirect: "manual"`
 * request, and its tests stub exactly that shape.
 *
 * ACTIVE PRODUCTION PATH (MV3 SW): the manual probe comes back as
 * `opaqueredirect`, so `policyFetch` takes the documented D9 fallback — ONE
 * re-request of the (already policy-checked) initial URL with
 * `redirect: "follow"`, ALWAYS cookieless (credentials must never ride an
 * automatically-followed chain: the browser applies its own, broader
 * same-site cookie rules per hop), followed by the final-URL policy
 * assertion, which refuses a chain that landed on a disallowed host. The
 * residual risk — the browser itself contacts intermediate hops the extension
 * cannot inspect — is inherent to follow mode and accepted by design D9; the
 * extension never issues a request TO the disallowed final host itself (the
 * response is refused unread and surfaces as a `blocked` error).
 *
 * Where a readable `Location` IS available (contexts that return real
 * redirect responses for `manual` — modelled directly in the unit tests),
 * `policyFetch` follows hops itself: every hop is validated BEFORE it is
 * requested, cookies are re-decided per hop, and the chain is bounded.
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
// policyFetch — policy-enforcing fetch with per-hop redirect validation
// ---------------------------------------------------------------------------

/** Maximum number of redirects followed after the initial request (design D9). */
export const MAX_REDIRECT_HOPS = 5;

/** HTTP redirect statuses whose `Location` a fetch may follow. */
const REDIRECT_STATUSES: ReadonlySet<number> = new Set([
  301, 302, 303, 307, 308,
]);

export interface PolicyFetchOptions {
  /**
   * The archived document's URL — the document the fetch policy judges every
   * URL (and every redirect hop) against. Omit for "no document known"
   * (safe behaviour: cookieless, private hosts refused).
   */
  documentUrl?: string;
  /** Cancellation/timeout signal; applies to the whole request incl. hops. */
  signal?: AbortSignal;
  /**
   * "auto" (default) chooses credentials via `shouldSendCredentials` for the
   * initial URL (and re-decides per redirect hop). An explicit
   * RequestCredentials forces that mode for the initial request (hops still
   * re-decide per policy — a cross-site hop is never sent cookies).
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

/** True for an `opaqueredirect` (manual-redirect) response — no Location. */
function isOpaqueRedirect(response: Response): boolean {
  return response.type === "opaqueredirect";
}

/** True for a redirect status a fetch may follow. */
function isRedirectStatus(status: number | undefined): boolean {
  return typeof status === "number" && REDIRECT_STATUSES.has(status);
}

interface FetchHopOptions {
  headers?: Record<string, string>;
  signal?: AbortSignal;
}

/** Issue one GET for a hop with the given credentials decision. */
async function fetchHop(
  url: string,
  credentials: RequestCredentials,
  { headers, signal }: FetchHopOptions,
): Promise<Response> {
  return await fetch(url, {
    method: "GET",
    headers,
    mode: "cors",
    // Manual mode: this function decides per hop whether the next URL may be
    // requested (design D9). Non-redirect responses come back unchanged.
    redirect: "manual",
    credentials,
    signal,
  });
}

/**
 * Fetch `url` under the archive fetch policy (design D9).
 *
 * - Refuses the initial URL — non-http(s) schemes, private/intranet hosts for
 *   public pages — BEFORE any request is issued ("blocked" RequestQueueError).
 * - Follows redirects with per-hop `Location` validation (a violating hop
 *   fails with a `blocked` error without contacting the hop's host), at most
 *   `MAX_REDIRECT_HOPS` hops, and cookies re-decided per hop (never sent to a
 *   hop outside the archived document's site).
 * - When the platform returns `opaqueredirect` (MV3 service worker), takes
 *   the documented D9 fallback: a single cookieless `redirect: "follow"`
 *   re-request of the already-validated initial URL, refused via the
 *   final-URL policy assertion if the followed chain ends on a disallowed
 *   host (see the module doc for the verified semantics and residual risk).
 *
 * Abort rejections (caller `signal`) propagate unchanged so callers can
 * distinguish user cancellation/timeouts from policy refusals.
 */
export async function policyFetch(
  url: string,
  options: PolicyFetchOptions = {},
): Promise<PolicyFetchResult> {
  const { documentUrl, signal } = options;
  const hopOptions: FetchHopOptions = { headers: options.headers, signal };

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

  let hopUrl = url;
  let usedCredentials = credentialed;
  let response = await fetchHop(
    hopUrl,
    usedCredentials ? "include" : "omit",
    hopOptions,
  );

  for (let hops = 0; hops <= MAX_REDIRECT_HOPS; hops++) {
    // `headers` is optional-chained because callers in tests stub fetch with
    // minimal Response-like objects ({ ok, blob }); a response without a
    // readable header list simply has no followable Location.
    const location = response.headers?.get("location") ?? null;

    // D9 FALLBACK — manual mode gave no readable Location (MV3 service
    // worker `opaqueredirect`, or a redirect status with an unreadable
    // header list). Re-request the already policy-checked initial URL once
    // with follow mode, ALWAYS cookieless, and rely on the final-URL policy
    // assertion below (see module doc for why this is safe and what the
    // residual risk is). Cost: a redirecting resource is requested twice;
    // non-redirected resources keep the single manual request.
    if (
      isOpaqueRedirect(response) ||
      (isRedirectStatus(response.status) && location === null)
    ) {
      const followed = await fetch(hopUrl, {
        method: "GET",
        headers: options.headers,
        mode: "cors",
        redirect: "follow",
        credentials: "omit",
        signal,
      });
      const finalUrl = followed.url;
      if (finalUrl && finalUrl !== hopUrl) {
        const finalViolation = getFetchPolicyViolation(finalUrl, documentUrl);
        if (finalViolation) {
          throw new RequestQueueError(
            `Blocked redirect ${hopUrl} -> ${finalUrl}: ${finalViolation}`,
            "blocked",
          );
        }
      }
      // The followed chain was cookieless by construction.
      return { response: followed, usedCredentials: false };
    }

    // Not a redirect (or a redirect we cannot follow): this is the response.
    if (!isRedirectStatus(response.status) || location === null) {
      return { response, usedCredentials };
    }

    // Bounded chain: after MAX_REDIRECT_HOPS followed redirects, refuse to
    // request another hop (redirect loops end here without further requests).
    if (hops === MAX_REDIRECT_HOPS) {
      throw new RequestQueueError(
        `Blocked redirect chain from ${url}: exceeded the ${MAX_REDIRECT_HOPS}-hop limit`,
        "blocked",
      );
    }

    // Validate the NEXT hop BEFORE requesting it — a violating hop fails the
    // request with a "blocked" error without contacting the hop's host.
    let nextUrl: string;
    try {
      nextUrl = new URL(location, hopUrl).href; // Location may be relative
    } catch {
      throw new RequestQueueError(
        `Blocked redirect from ${hopUrl}: unparseable Location header`,
        "network",
      );
    }
    const hopViolation = getFetchPolicyViolation(nextUrl, documentUrl);
    if (hopViolation) {
      throw new RequestQueueError(
        `Blocked redirect ${hopUrl} -> ${nextUrl}: ${hopViolation}`,
        "blocked",
      );
    }

    // (c) Cookies never sent to a hop outside the archived document's site —
    // re-decided per hop, so after a cross-site hop every following request
    // stays cookieless (the credential decision never upgrades).
    usedCredentials =
      usedCredentials && shouldSendCredentials(nextUrl, documentUrl);

    hopUrl = nextUrl;
    response = await fetchHop(
      hopUrl,
      usedCredentials ? "include" : "omit",
      hopOptions,
    );
  }

  // Unreachable: the loop either returned a final response or threw.
  return { response, usedCredentials };
}
