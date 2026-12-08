/**
 * PagePocketClient — extension-side API client for the PagePocket cloud backend.
 *
 * Encapsulates JWT auth (register, login, refresh, logout), authenticated
 * fetch with automatic token refresh on 401, page ingestion via multipart
 * upload, and health checks.
 */

import type {
  PagePocketAuthState,
  PagePocketPersistedAuth,
  PagePocketUser,
} from "../types/authTypes";
import {
  PAGEPOCKET_AUTH_PERSISTED_KEY,
  PAGEPOCKET_AUTH_STORAGE_KEY,
  PAGEPOCKET_CLOUD_BINDING_KEY,
} from "../types/authTypes";
import { PAGEPOCKET_URL } from "../common/pagepocket-mode";
import { assertSecureBaseUrl } from "./server-client";
import {
  decryptSecret,
  encryptSecret,
  isEncryptedSecret,
  type EncryptedSecret,
} from "./token-vault";

/**
 * On-disk shape of the keep-signed-in slice in chrome.storage.local.
 * storage.local is readable from content-script contexts (Chrome supports
 * `setAccessLevel` only on storage.session), so the refresh token is stored
 * encrypted (`refreshTokenEnc`, see token-vault.ts). `refreshToken` is the
 * legacy plaintext field written by earlier versions: still accepted on
 * read (migrate-on-read) and replaced by ciphertext on the next persist —
 * which the restore flow's mandatory refresh rotation performs immediately.
 */
interface PersistedAuthRecord {
  refreshTokenEnc?: EncryptedSecret;
  /** @deprecated legacy plaintext — read-only, never written. */
  refreshToken?: string;
  user: PagePocketUser;
}

// ---------------------------------------------------------------------------
// Error classes (3.1)
// ---------------------------------------------------------------------------

export class PagePocketAuthError extends Error {
  /** HTTP status the auth failure came from, when one exists. */
  public readonly statusCode?: number;

  constructor(message: string, statusCode?: number) {
    super(message);
    this.name = "PagePocketAuthError";
    this.statusCode = statusCode;
  }
}

export class PagePocketUploadError extends Error {
  public readonly statusCode?: number;

  constructor(message: string, statusCode?: number) {
    super(message);
    this.name = "PagePocketUploadError";
    this.statusCode = statusCode;
  }
}

/**
 * (extension-auth-and-queue-reliability D3 / task 2.1) Refresh failure that
 * does NOT say anything about the grant state: network error, timeout,
 * HTTP 429 or any 5xx. The session and the persisted keep-signed-in slice
 * MUST stay untouched — only HTTP 400/401 from /auth/refresh are definitive
 * (403 is policy, not grant state). `retryAfterMs` carries the parsed
 * `Retry-After` header so the retry loop can honor the server's hint.
 */
export class PagePocketTransientError extends Error {
  /** HTTP status the transient failure came from, when one exists. */
  public readonly statusCode?: number;
  /** Parsed `Retry-After` hint in milliseconds, when the response had one. */
  public readonly retryAfterMs?: number;

  constructor(message: string, statusCode?: number, retryAfterMs?: number) {
    super(message);
    this.name = "PagePocketTransientError";
    this.statusCode = statusCode;
    this.retryAfterMs = retryAfterMs;
  }
}

export class PagePocketQuotaError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "PagePocketQuotaError";
  }
}

/**
 * Transient-versus-definitive classification for auth-init failures
 * (extension-upgrade-cloud-mode-ux D1 / task 1.2).
 *
 * transient  → network errors, timeouts, HTTP 429 and 5xx: the store may
 *              set `authUnreachable` and keep the download form usable.
 * definitive → 400, 401 and anything else: the answer is final and must
 *              NOT be presented as "unreachable".
 *
 * Matches by instanceof when the real classes are shared, and falls back to
 * `name` duck-typing so classification also works across module instances
 * (test doubles) — `statusCode` is part of both classes' shape.
 */
export function isTransientAuthError(err: unknown): boolean {
  if (typeof DOMException !== "undefined" && err instanceof DOMException) {
    // AbortSignal.timeout aborts with TimeoutError; explicit aborts with
    // AbortError. Both mean "the call never got an answer".
    return err.name === "TimeoutError" || err.name === "AbortError";
  }
  const errName = (err as { name?: unknown } | null)?.name;
  const statusCode = (err as { statusCode?: unknown } | null)?.statusCode;
  const transientStatus =
    typeof statusCode === "number" && (statusCode === 429 || statusCode >= 500);

  if (
    err instanceof PagePocketTransientError ||
    errName === "PagePocketTransientError"
  ) {
    // (extension-auth-and-queue-reliability D3) The refresh path's own
    // transient classification — transient by construction.
    return true;
  }
  if (
    err instanceof PagePocketUploadError ||
    errName === "PagePocketUploadError"
  ) {
    // No status → the fetch layer's network-error/timeout wrapper; a
    // status → an HTTP reply (429/5xx transient, the rest definitive).
    return typeof statusCode === "number" ? transientStatus : true;
  }
  if (err instanceof PagePocketAuthError || errName === "PagePocketAuthError") {
    // Without a status these are definitive client-side outcomes ("No
    // refresh token available", "Authentication failed after token
    // refresh") — never "unreachable".
    return typeof statusCode === "number" ? transientStatus : false;
  }
  if (typeof TypeError !== "undefined" && err instanceof TypeError) {
    // Raw fetch network failure ("Failed to fetch" / "NetworkError when…").
    return true;
  }
  return false;
}

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

interface AuthResponse {
  access_token: string;
  refresh_token: string;
  expires_at: number;
  user: PagePocketUser;
}

interface RefreshResponse {
  access_token: string;
  refresh_token: string;
  expires_at: number;
}

interface IngestResponse {
  success: boolean;
  page_id: string;
  message: string;
  api_version: string;
}

/**
 * Gateway `GET /api/v1/archive/storage` snapshot (archive router
 * get_storage_usage). Every field is optional-by-contract: a missing field
 * means "unknown" and never blocks a download (fail-open).
 */
export interface PagePocketStorageUsage {
  usedBytes: number | null;
  storageLimitBytes: number | null;
  pagesThisMonth: number | null;
  pageLimitMonthly: number | null;
  plan: string | null;
}

export interface IngestPageParams {
  url: string;
  title?: string;
  htmlContent: Blob;
  extensionJobId?: string;
  plan?: string;
  assets?: Array<{
    filename: string;
    contentType: string;
    data: Blob;
  }>;
  onUploadProgress?: (loaded: number, total: number) => void;
  signal?: AbortSignal;
}

interface HealthResponse {
  status: string;
  version?: string;
  description?: string;
}

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

const CONTROL_CALL_TIMEOUT_MS = 60_000;
const UPLOAD_TIMEOUT_MS = 5 * 60 * 1000;

// ---------------------------------------------------------------------------
// (extension-auth-and-queue-reliability D3 / task 2.2) Refresh retry backoff
// ---------------------------------------------------------------------------

/** Delays before retry 1/2/3 of a transient refresh failure. */
const REFRESH_RETRY_DELAYS_MS = [1_000, 2_000, 4_000] as const;
/** Upper bound for an honored `Retry-After` hint. */
const REFRESH_RETRY_AFTER_CAP_MS = 30_000;

/**
 * Parse a `Retry-After` header into milliseconds. Delta-seconds are used
 * as-is; an HTTP-date is converted against the current clock. Anything
 * unparseable yields undefined (caller falls back to the base delay).
 */
function parseRetryAfterMs(header: string | null): number | undefined {
  if (!header) return undefined;
  const seconds = Number(header.trim());
  if (Number.isFinite(seconds) && seconds >= 0) {
    return seconds * 1000;
  }
  const at = Date.parse(header);
  if (!Number.isNaN(at)) {
    return Math.max(0, at - Date.now());
  }
  return undefined;
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function withTimeout(
  signal: AbortSignal | undefined,
  timeoutMs: number,
): AbortSignal {
  const timeoutSignal = AbortSignal.timeout(timeoutMs);
  if (signal) {
    if (typeof AbortSignal.any === "function") {
      return AbortSignal.any([signal, timeoutSignal]);
    }
    const controller = new AbortController();
    const onAbort = () => controller.abort();
    signal.addEventListener("abort", onAbort, { once: true });
    timeoutSignal.addEventListener("abort", onAbort, { once: true });
    return controller.signal;
  }
  return timeoutSignal;
}

// ---------------------------------------------------------------------------
// PagePocketClient
// ---------------------------------------------------------------------------

export class PagePocketClient {
  private readonly baseUrl: string;
  private authState: PagePocketAuthState | null = null;

  /** Promise-based mutex so concurrent 401s trigger at most one refresh */
  private refreshLock: Promise<string> | null = null;

  constructor() {
    this.baseUrl = PAGEPOCKET_URL?.replace(/\/+$/, "") ?? "";

    if (this.baseUrl) {
      // D11 (task 7.4): refuse insecure configuration instead of warning
      assertSecureBaseUrl(this.baseUrl, "PagePocket URL");
    }

    // (extension-auth-and-queue-reliability D2 / task 1.6) Cross-context
    // sync: whenever any context rewrites the session auth (rotation after
    // a refresh, login, logout), every PagePocketClient instance adopts the
    // new state immediately instead of holding a stale token in memory.
    // The mutex's re-read (see refreshWithMutex) remains the authoritative
    // check right before a refresh; this listener keeps the cache fresh
    // between calls.
    if (typeof chrome !== "undefined" && chrome.storage?.onChanged) {
      chrome.storage.onChanged.addListener(
        (
          changes: Record<string, chrome.storage.StorageChange | undefined>,
          areaName: string,
        ) => {
          if (areaName !== "session") return;
          const change = changes[PAGEPOCKET_AUTH_STORAGE_KEY];
          if (!change) return;
          this.authState =
            (change.newValue as PagePocketAuthState | null | undefined) ?? null;
        },
      );
    }
  }

  // -----------------------------------------------------------------------
  // Auth methods (3.2)
  // -----------------------------------------------------------------------

  async register(
    email: string,
    password: string,
    name: string,
    keepSignedIn = false,
  ): Promise<PagePocketAuthState> {
    const res = await this.unauthenticatedFetch("/api/v1/auth/register", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email, password, name }),
    });

    if (!res.ok) {
      await this.throwForStatus(res, "register");
    }

    const data = (await res.json()) as AuthResponse;
    return this.saveAuth(data, keepSignedIn);
  }

  async login(
    email: string,
    password: string,
    keepSignedIn = false,
  ): Promise<PagePocketAuthState> {
    const res = await this.unauthenticatedFetch("/api/v1/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email, password }),
    });

    if (!res.ok) {
      await this.throwForStatus(res, "login");
    }

    const data = (await res.json()) as AuthResponse;
    return this.saveAuth(data, keepSignedIn);
  }

  /**
   * easier-auth D4 (task 3.4): exchange a Google authorization code for the
   * platform's normal token pair. The extension sends the PKCE-bound
   * `{code, code_verifier, redirect_uri}`; the backend holds the client
   * secret and verifies the Google identity. Error handling and the
   * post-auth persistence path (saveAuth → session storage + opt-in local
   * mirror; the access token never touches disk) are identical to login().
   */
  async googleLogin(
    params: { code: string; code_verifier: string; redirect_uri: string },
    keepSignedIn = false,
  ): Promise<PagePocketAuthState> {
    const res = await this.unauthenticatedFetch("/api/v1/auth/google", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        code: params.code,
        code_verifier: params.code_verifier,
        redirect_uri: params.redirect_uri,
      }),
    });

    if (!res.ok) {
      await this.throwForStatus(res, "googleLogin");
    }

    const data = (await res.json()) as AuthResponse;
    return this.saveAuth(data, keepSignedIn);
  }

  /**
   * One network round-trip of the refresh flow — private by design
   * (extension-auth-and-queue-reliability D1 / task 1.5): every caller MUST
   * go through `refreshWithMutex()` so concurrent contexts share a single
   * in-flight refresh instead of presenting the same refresh token twice
   * (backend reuse detection revokes the whole token family on reuse).
   *
   * Hydration no longer happens here: the mutex body re-reads
   * chrome.storage.session (D2) and may hydrate the keep-signed-in slice
   * from disk (D2) before this method runs, so `this.authState` always
   * carries the refresh token to present — never a stale one.
   *
   * Failure classification (D3 / task 2.1): HTTP 400/401 are definitive
   * (invalid_grant / expired / revoked) → `clearAuth()` + PagePocketAuthError.
   * 429, any 5xx, network errors and timeouts are transient → the session
   * and the persisted keep-signed-in slice stay UNTOUCHED and a
   * PagePocketTransientError (with `retryAfterMs` when the response carried
   * a `Retry-After` header) is thrown. 403 is policy, not grant state, so
   * it is transient too.
   */
  private async performRefresh(): Promise<string> {
    const refreshToken = this.authState?.refreshToken;
    if (!refreshToken) {
      throw new PagePocketAuthError("No refresh token available");
    }

    let res: Response;
    try {
      res = await this.unauthenticatedFetch("/api/v1/auth/refresh", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ refresh_token: refreshToken }),
      });
    } catch (err) {
      // Network error / timeout — the call never got an answer, so the
      // grant state is unknown: keep every stored token and report the
      // failure as transient.
      if (err instanceof PagePocketTransientError) throw err;
      throw new PagePocketTransientError(
        `Token refresh unavailable: ${
          err instanceof Error ? err.message : String(err)
        }`,
      );
    }

    if (!res.ok) {
      const retryAfterMs = parseRetryAfterMs(res.headers.get("Retry-After"));
      if (res.status === 400 || res.status === 401) {
        // Definitive: the refresh token itself is invalid/expired/revoked.
        await this.clearAuth();
        throw new PagePocketAuthError("Token refresh failed", res.status);
      }
      // 429 / 5xx / anything else — server-side or policy trouble, not a
      // verdict on the grant. Leave session + persisted storage alone.
      throw new PagePocketTransientError(
        "Token refresh temporarily unavailable",
        res.status,
        retryAfterMs,
      );
    }

    const data = (await res.json()) as RefreshResponse;
    const access_token = data.access_token;

    if (this.authState) {
      this.authState = {
        ...this.authState,
        accessToken: access_token,
        refreshToken: data.refresh_token,
        expiresAt: data.expires_at,
      };
      await this.persistAuth();
      // easier-auth D1/D8 (task 1.6): when keep-signed-in is active (a
      // persisted copy exists on disk), the rotated refresh token replaces
      // the old copy in chrome.storage.local too. The access token still
      // never leaves session storage.
      if (await this.hasPersistedAuthLocal()) {
        await this.persistAuthLocal();
      }
    }

    return access_token;
  }

  /**
   * (D3 / task 2.2) Run `performRefresh` with bounded exponential backoff
   * over transient failures: up to three retries after the initial attempt,
   * waiting 1 s / 2 s / 4 s — or the `Retry-After` hint when the response
   * carried one (capped at 30 s). Definitive failures (PagePocketAuthError
   * after 400/401) are never retried. All joiners of the refresh mutex
   * share this same retried promise.
   */
  private async performRefreshWithBackoff(): Promise<string> {
    let attempt = 0;
    for (;;) {
      try {
        return await this.performRefresh();
      } catch (err) {
        if (!(err instanceof PagePocketTransientError)) throw err;
        if (attempt >= REFRESH_RETRY_DELAYS_MS.length) throw err;
        const base = REFRESH_RETRY_DELAYS_MS[attempt];
        const waitMs = Math.min(
          err.retryAfterMs ?? base,
          REFRESH_RETRY_AFTER_CAP_MS,
        );
        attempt += 1;
        await new Promise((resolve) => setTimeout(resolve, waitMs));
      }
    }
  }

  async logout(): Promise<void> {
    try {
      if (this.authState) {
        await this.unauthenticatedFetch("/api/v1/auth/logout", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            Authorization: `Bearer ${this.authState.accessToken}`,
          },
        });
      }
    } finally {
      await this.clearAuth();
    }
  }

  // -----------------------------------------------------------------------
  // Authenticated fetch (3.3)
  // -----------------------------------------------------------------------

  private async authenticatedFetch(
    path: string,
    init: RequestInit = {},
  ): Promise<Response> {
    const token = await this.ensureAccessToken();

    const headers = new Headers(init.headers);
    headers.set("Authorization", `Bearer ${token}`);

    const url = `${this.baseUrl}${path}`;
    const effectiveSignal =
      init.signal ?? AbortSignal.timeout(CONTROL_CALL_TIMEOUT_MS);
    let res = await fetch(url, { ...init, headers, signal: effectiveSignal });

    if (res.status === 401) {
      // A 401 means the server rejected this exact token: force a real
      // refresh (concurrent 401s still share one in-flight forced refresh).
      const newToken = await this.refreshWithMutex({
        force: true,
        rejectedToken: token,
      });
      const retryHeaders = new Headers(init.headers);
      retryHeaders.set("Authorization", `Bearer ${newToken}`);

      const retrySignal = init.signal
        ? withTimeout(undefined, UPLOAD_TIMEOUT_MS)
        : AbortSignal.timeout(CONTROL_CALL_TIMEOUT_MS);
      res = await fetch(url, {
        ...init,
        headers: retryHeaders,
        signal: retrySignal,
      });

      if (res.status === 401) {
        await this.clearAuth();
        throw new PagePocketAuthError(
          "Authentication failed after token refresh",
        );
      }
    }

    return res;
  }

  private async ensureAccessToken(): Promise<string> {
    if (this.authState) {
      if (Date.now() < this.authState.expiresAt * 1000) {
        return this.authState.accessToken;
      }
      return this.refreshWithMutex();
    }

    const stored = await this.loadAuthFromStorage();
    if (stored) {
      this.authState = stored;
      if (Date.now() < stored.expiresAt * 1000) {
        return stored.accessToken;
      }
      return this.refreshWithMutex();
    }

    throw new PagePocketAuthError("Not authenticated");
  }

  /**
   * (extension-auth-and-queue-reliability D1 / task 1.1) Token acquisition
   * for OTHER extension contexts (side panel, options page). Called by the
   * PAGEPOCKET_GET_ACCESS_TOKEN message handler in the service worker — the
   * single refresh owner — so a panel never holds or presents a refresh
   * token and never calls /api/v1/auth/refresh itself.
   *
   * Preference order, every network path inside the single-flight mutex:
   * 1. a still-valid access token from memory/session storage (fast path);
   * 2. a single-flight refresh of an expired token — the in-lock re-read
   *    (D2) may adopt a token another context just minted instead;
   * 3. a keep-signed-in restore from chrome.storage.local (MV3 restart),
   *    which runs hydrate+refresh inside the mutex (task 1.8).
   *
   * `forceRefresh` skips fast path 1 for this caller (e.g. after a 401);
   * the cross-context re-read still wins when another context holds a
   * fresher valid token — that is the point of D2.
   */
  async getAccessToken(params: { forceRefresh?: boolean } = {}): Promise<{
    accessToken: string;
    expiresAt: number;
    user: PagePocketUser;
  }> {
    // Hydrate the in-memory cache from session storage first — the MV3
    // service worker restarts with authState === null even though the
    // session store still holds a live session.
    if (!this.authState?.refreshToken) {
      const stored = await this.loadAuthFromStorage();
      if (stored?.refreshToken) {
        this.authState = stored;
      }
    }

    const needsRefresh =
      params.forceRefresh === true ||
      !this.authState?.refreshToken ||
      !this.authState.accessToken ||
      Date.now() >= this.authState.expiresAt * 1000;

    if (needsRefresh) {
      await this.refreshWithMutex({
        // Disk restore only engages when there is no refresh token in
        // memory or session storage; the mutex body re-checks it.
        allowDiskRestore: !this.authState?.refreshToken,
        force: params.forceRefresh === true,
      });
    }

    if (!this.authState?.accessToken) {
      throw new PagePocketAuthError("Not authenticated");
    }
    return {
      accessToken: this.authState.accessToken,
      expiresAt: this.authState.expiresAt,
      user: this.authState.user,
    };
  }

  /**
   * (task 1.4) Mutex-serialized token acquisition for background callers
   * (e.g. cloud-binding's link flow). A superset of `ensureAccessToken` —
   * cached token → refresh when expired → keep-signed-in restore from disk
   * after an MV3 restart — with every path inside `refreshWithMutex`, so no
   * caller reaches /api/v1/auth/refresh outside the single-flight mutex.
   */
  async getValidAccessToken(): Promise<string> {
    return (await this.getAccessToken()).accessToken;
  }

  private refreshWithMutex(
    options: {
      allowDiskRestore?: boolean;
      force?: boolean;
      /** Access token the server just rejected (401). */
      rejectedToken?: string;
    } = {},
  ): Promise<string> {
    if (this.refreshLock) {
      // Joiners share the in-flight refresh regardless of their own
      // options: the running refresh yields a valid token for everyone,
      // and re-running a second refresh with the SAME refresh token would
      // trip the backend's reuse detection (revoked token family).
      return this.refreshLock;
    }

    this.refreshLock = (async () => {
      try {
        // (D2 / task 1.7, cross-realm guard) Web Locks serialize the
        // critical section across ALL extension contexts of this origin,
        // so even a second PagePocketClient instance in another realm
        // (options page, a second panel) queues behind the owner's refresh
        // — its in-lock re-read below then adopts the rotated token
        // instead of presenting a spent one. No-op where navigator.locks
        // is unavailable (tests, older browsers).
        if (typeof navigator !== "undefined") {
          const locks = (
            navigator as unknown as {
              locks?: {
                request?: (
                  name: string,
                  callback: () => Promise<string>,
                ) => Promise<string>;
              };
            }
          ).locks;
          if (typeof locks?.request === "function") {
            return await locks.request("pagepocket-refresh", () =>
              this.runRefreshBody(options),
            );
          }
        }
        return await this.runRefreshBody(options);
      } finally {
        this.refreshLock = null;
      }
    })();

    return this.refreshLock;
  }

  /** The critical section run inside refreshWithMutex (and the Web Lock). */
  private async runRefreshBody(options: {
    allowDiskRestore?: boolean;
    force?: boolean;
    rejectedToken?: string;
  }): Promise<string> {
    // (D2 / task 1.7) Re-read chrome.storage.session INSIDE the mutex,
    // immediately before any refresh decision. Another context may
    // have just rotated the token family: when the stored refresh
    // token differs from the in-memory one, or the stored access token
    // is still valid, the stored state is authoritative and is adopted.
    const stored = await this.loadAuthFromStorage();
    if (stored?.refreshToken) {
      const differs = this.authState?.refreshToken !== stored.refreshToken;
      const storedAccessValid = Date.now() < stored.expiresAt * 1000;
      if (differs || storedAccessValid) {
        this.authState = stored;
      }
      // A forced refresh after a 401 still adopts a stored token that
      // differs from the rejected one (another context already rotated).
      const supersedesRejected =
        options.rejectedToken !== undefined &&
        stored.accessToken !== options.rejectedToken;
      if (storedAccessValid && (!options.force || supersedesRejected)) {
        // A valid token already exists — no refresh needed at all.
        return stored.accessToken;
      }
    }

    // (D2 / task 1.8) Disk hydration happens inside the mutex and only
    // when neither memory nor session storage holds a refresh token —
    // the assignment below can therefore never overwrite a token that
    // was rotated by an in-flight or completed refresh.
    if (options.allowDiskRestore && !this.authState?.refreshToken) {
      const hydrated = await this.hydratePersistedAuth();
      if (hydrated) {
        this.authState = hydrated;
      }
    }

    return await this.performRefreshWithBackoff();
  }

  // -----------------------------------------------------------------------
  // Ingest page (3.4)
  // -----------------------------------------------------------------------

  async ingestPage(params: IngestPageParams): Promise<IngestResponse> {
    const formData = new FormData();
    formData.append("url", params.url);
    if (params.title) {
      formData.append("title", params.title);
    }
    formData.append("html_content", params.htmlContent, "page.html");
    if (params.extensionJobId) {
      formData.append("extension_job_id", params.extensionJobId);
    }
    if (params.plan) {
      formData.append("plan", params.plan);
    }

    if (params.assets) {
      for (const asset of params.assets) {
        formData.append("assets", asset.data, asset.filename);
      }
    }

    if (params.onUploadProgress && typeof XMLHttpRequest !== "undefined") {
      const result = await this.xhrUpload(
        "/api/v1/archive/pages/ingest",
        formData,
        withTimeout(params.signal, UPLOAD_TIMEOUT_MS),
        params.onUploadProgress,
      );

      if (result.status === 402) {
        throw new PagePocketQuotaError("Storage quota exceeded");
      }
      if (result.status >= 400) {
        this.throwForErrorStatus(result.status, result.body, "ingestPage");
      }

      return JSON.parse(result.body) as IngestResponse;
    }

    // Service worker path: fetch + ReadableStream for progress (no XHR).
    // The duplex:"half" ReadableStream approach requires HTTP/2 which
    // uvicorn doesn't serve, so we report a one-shot 100% after completion
    // and fall through to the regular authenticatedFetch.
    if (params.onUploadProgress) {
      const res = await this.authenticatedFetch(
        "/api/v1/archive/pages/ingest",
        {
          method: "POST",
          body: formData,
          signal: withTimeout(params.signal, UPLOAD_TIMEOUT_MS),
        },
      );

      if (res.status === 402) {
        throw new PagePocketQuotaError("Storage quota exceeded");
      }
      if (!res.ok) {
        await this.throwForStatus(res, "ingestPage");
      }

      params.onUploadProgress(1, 1);
      return (await res.json()) as IngestResponse;
    }

    const res = await this.authenticatedFetch("/api/v1/archive/pages/ingest", {
      method: "POST",
      body: formData,
      signal: withTimeout(params.signal, UPLOAD_TIMEOUT_MS),
    });

    if (res.status === 402) {
      throw new PagePocketQuotaError("Storage quota exceeded");
    }
    if (!res.ok) {
      await this.throwForStatus(res, "ingestPage");
    }

    return (await res.json()) as IngestResponse;
  }

  // -----------------------------------------------------------------------
  // Storage usage (storage-full pre-flight)
  // -----------------------------------------------------------------------

  /**
   * Fetch the account's storage/page-quota snapshot through the
   * authenticated path (automatic single-flight token refresh on 401).
   * Throws on network/auth/HTTP failure — callers decide fail-open.
   */
  async getStorageUsage(): Promise<PagePocketStorageUsage> {
    const res = await this.authenticatedFetch("/api/v1/archive/storage", {
      method: "GET",
    });
    if (!res.ok) {
      await this.throwForStatus(res, "getStorageUsage");
    }
    const body = (await res.json()) as Record<string, unknown>;
    const num = (v: unknown): number | null =>
      typeof v === "number" && Number.isFinite(v) ? v : null;
    return {
      usedBytes: num(body.used_bytes),
      storageLimitBytes: num(body.storage_limit_bytes),
      pagesThisMonth: num(body.pages_this_month),
      pageLimitMonthly: num(body.page_limit_monthly),
      plan: typeof body.plan === "string" ? body.plan : null,
    };
  }

  // -----------------------------------------------------------------------
  // Health check (3.5)
  // -----------------------------------------------------------------------

  async checkHealth(): Promise<HealthResponse> {
    try {
      const res = await fetch(`${this.baseUrl}/api/v1/health`, {
        method: "GET",
      });

      if (!res.ok) {
        throw new PagePocketUploadError(
          `Health check returned ${res.status}`,
          res.status,
        );
      }

      return (await res.json()) as HealthResponse;
    } catch (err) {
      if (err instanceof PagePocketUploadError) throw err;
      throw new PagePocketUploadError(
        `Health check failed: ${err instanceof Error ? err.message : String(err)}`,
      );
    }
  }

  // -----------------------------------------------------------------------
  // Unauthenticated fetch helper
  // -----------------------------------------------------------------------

  private async unauthenticatedFetch(
    path: string,
    init: RequestInit = {},
  ): Promise<Response> {
    const url = `${this.baseUrl}${path}`;
    try {
      return await fetch(url, {
        ...init,
        signal: init.signal ?? AbortSignal.timeout(CONTROL_CALL_TIMEOUT_MS),
      });
    } catch (err) {
      if (err instanceof DOMException) throw err;
      throw new PagePocketUploadError(
        `Network error: ${err instanceof Error ? err.message : String(err)}`,
      );
    }
  }

  // -----------------------------------------------------------------------
  // XHR upload with progress tracking
  // -----------------------------------------------------------------------

  private async xhrUpload(
    path: string,
    formData: FormData,
    signal: AbortSignal | undefined,
    onProgress: (loaded: number, total: number) => void,
  ): Promise<{ status: number; body: string }> {
    const token = await this.ensureAccessToken();
    const url = `${this.baseUrl}${path}`;

    const attempt = async (
      accessToken: string,
    ): Promise<{ status: number; body: string }> =>
      new Promise((resolve, reject) => {
        const xhr = new XMLHttpRequest();
        xhr.open("POST", url);
        xhr.setRequestHeader("Authorization", `Bearer ${accessToken}`);

        xhr.upload.onprogress = (event) => {
          if (event.lengthComputable) {
            onProgress(event.loaded, event.total);
          }
        };

        const onAbort = () => xhr.abort();
        if (signal) {
          if (signal.aborted) xhr.abort();
          signal.addEventListener("abort", onAbort, { once: true });
        }

        xhr.onload = () => {
          if (signal) signal.removeEventListener("abort", onAbort);
          resolve({ status: xhr.status, body: xhr.responseText });
        };

        xhr.onerror = () => {
          if (signal) signal.removeEventListener("abort", onAbort);
          reject(new PagePocketUploadError("Network error during upload"));
        };

        xhr.onabort = () => {
          if (signal) signal.removeEventListener("abort", onAbort);
          reject(new DOMException("The user aborted a request.", "AbortError"));
        };

        xhr.ontimeout = () => {
          if (signal) signal.removeEventListener("abort", onAbort);
          reject(new PagePocketUploadError("Upload timed out"));
        };

        xhr.send(formData);
      });

    let result = await attempt(token);

    if (result.status === 401) {
      const newToken = await this.refreshWithMutex({
        force: true,
        rejectedToken: token,
      });
      result = await attempt(newToken);

      if (result.status === 401) {
        await this.clearAuth();
        throw new PagePocketAuthError(
          "Authentication failed after token refresh",
        );
      }
    }

    return result;
  }

  // -----------------------------------------------------------------------
  // Error helpers
  // -----------------------------------------------------------------------

  private throwForErrorStatus(
    status: number,
    bodyText: string,
    operation: string,
  ): never {
    let detail: string;
    try {
      const json = JSON.parse(bodyText);
      const d = json?.detail;
      detail =
        (typeof d === "string" ? d : (d?.message ?? d?.error ?? d?.detail)) ??
        json?.message ??
        JSON.stringify(json);
    } catch {
      detail = bodyText || `HTTP ${status}`;
    }

    if (status === 401) {
      throw new PagePocketAuthError(`${operation}: ${detail}`, status);
    }
    if (status === 402) {
      throw new PagePocketQuotaError(`${operation}: ${detail}`);
    }

    throw new PagePocketUploadError(
      `${operation}: ${status} — ${detail}`,
      status,
    );
  }

  private async throwForStatus(
    res: Response,
    operation: string,
  ): Promise<never> {
    const bodyText = await res.text().catch(() => "");
    this.throwForErrorStatus(res.status, bodyText, operation);
  }

  // -----------------------------------------------------------------------
  // Token persistence (chrome.storage.session + opt-in local mirror —
  // easier-auth D1, supersedes the D11 session-only decision)
  //
  // The access token and its expiry ALWAYS stay in chrome.storage.session
  // (memory-only, cleared when the browser closes). When the user opts in
  // via "Keep me signed in on this device", the refresh token + user record
  // are additionally mirrored to chrome.storage.local so the session
  // survives browser restarts. This layer is the single writer for auth
  // state; the password is never persisted anywhere.
  // -----------------------------------------------------------------------

  private async saveAuth(
    data: AuthResponse,
    keepSignedIn: boolean,
  ): Promise<PagePocketAuthState> {
    const state: PagePocketAuthState = {
      accessToken: data.access_token,
      refreshToken: data.refresh_token,
      expiresAt: data.expires_at,
      user: data.user,
    };
    this.authState = state;
    await this.persistAuth();
    if (keepSignedIn) {
      await this.persistAuthLocal();
    } else {
      // easier-auth D3: a keep-signed-in-OFF login must not leave a
      // persisted session behind — drop any stale on-disk copies.
      await this.clearPersistedAuthLocal();
    }
    return state;
  }

  private async persistAuth(): Promise<void> {
    try {
      if (!chrome?.storage?.session) return;
      await chrome.storage.session.set({
        [PAGEPOCKET_AUTH_STORAGE_KEY]: this.authState,
      });
    } catch {
      // Non-critical — cached in memory
    }
  }

  /**
   * Mirror the keep-signed-in slice (refresh token + user) to disk. The
   * refresh token is written ONLY as ciphertext; when the vault is
   * unavailable the slice is dropped instead (fail closed — never plaintext).
   */
  private async persistAuthLocal(): Promise<void> {
    if (!this.authState) return;
    try {
      if (!chrome?.storage?.local) return;
      const refreshTokenEnc = await encryptSecret(this.authState.refreshToken);
      if (!refreshTokenEnc) {
        console.warn(
          "[PagePocketClient] token vault unavailable — keep-signed-in " +
            "slice not persisted (refusing plaintext)",
        );
        await chrome.storage.local.remove(PAGEPOCKET_AUTH_PERSISTED_KEY);
        return;
      }
      const persisted: PersistedAuthRecord = {
        refreshTokenEnc,
        user: this.authState.user,
      };
      await chrome.storage.local.set({
        [PAGEPOCKET_AUTH_PERSISTED_KEY]: persisted,
      });
    } catch {
      // Non-critical — the session copy is unaffected
    }
  }

  /** Raw on-disk keep-signed-in record (null when absent). */
  private async loadPersistedAuthRecord(): Promise<PersistedAuthRecord | null> {
    try {
      if (!chrome?.storage?.local) return null;
      const result = await chrome.storage.local.get(
        PAGEPOCKET_AUTH_PERSISTED_KEY,
      );
      return (
        (result[PAGEPOCKET_AUTH_PERSISTED_KEY] as PersistedAuthRecord) ?? null
      );
    } catch {
      return null;
    }
  }

  /**
   * Read + decrypt the keep-signed-in slice (null when absent or not
   * decryptable). A legacy plaintext record is accepted (migrate-on-read):
   * the caller's refresh rotation re-persists it encrypted.
   */
  private async loadPersistedAuthLocal(): Promise<PagePocketPersistedAuth | null> {
    const record = await this.loadPersistedAuthRecord();
    if (!record?.user) return null;
    if (isEncryptedSecret(record.refreshTokenEnc)) {
      const refreshToken = await decryptSecret(record.refreshTokenEnc);
      return refreshToken ? { refreshToken, user: record.user } : null;
    }
    if (typeof record.refreshToken === "string" && record.refreshToken) {
      return { refreshToken: record.refreshToken, user: record.user };
    }
    return null;
  }

  /** Keep-signed-in is active iff a persisted slice exists on disk. */
  private async hasPersistedAuthLocal(): Promise<boolean> {
    return (await this.loadPersistedAuthRecord()) !== null;
  }

  /**
   * Remove the keep-signed-in slice and the mirrored cloud binding from
   * disk. Called on logout, refresh failure, and keep-signed-in-OFF logins
   * (easier-auth D3/D8) — never on a mere storage read.
   */
  private async clearPersistedAuthLocal(): Promise<void> {
    try {
      if (!chrome?.storage?.local) return;
      await chrome.storage.local.remove([
        PAGEPOCKET_AUTH_PERSISTED_KEY,
        PAGEPOCKET_CLOUD_BINDING_KEY,
      ]);
    } catch {
      // Non-critical
    }
  }

  private async clearAuth(): Promise<void> {
    this.authState = null;
    try {
      if (!chrome?.storage?.session) return;
      await chrome.storage.session.remove(PAGEPOCKET_AUTH_STORAGE_KEY);
      // easier-auth D8: the cloud binding follows the refresh token
      // lifecycle — drop it from session storage together with the auth.
      await chrome.storage.session.remove(PAGEPOCKET_CLOUD_BINDING_KEY);
    } catch {
      // Non-critical
    }
    // Logout / refresh failure must also wipe the persisted keep-signed-in
    // session and the mirrored binding from disk (task 1.5).
    await this.clearPersistedAuthLocal();
  }

  private async loadAuthFromStorage(): Promise<PagePocketAuthState | null> {
    await this.scrubLegacyLocalAuth();
    try {
      if (!chrome?.storage?.session) return null;
      const result = await chrome.storage.session.get(
        PAGEPOCKET_AUTH_STORAGE_KEY,
      );
      return (
        (result[PAGEPOCKET_AUTH_STORAGE_KEY] as PagePocketAuthState) ?? null
      );
    } catch {
      return null;
    }
  }

  /**
   * (D4 / task 3.1) Read the keep-signed-in slice from chrome.storage.local
   * for hydration inside the refresh mutex. When the raw record exists but
   * cannot be turned into a usable refresh token (decrypt failed, vault key
   * gone, malformed record), the record is removed ONCE — together with its
   * mirrored cloud binding — with a single warning: the user is treated as
   * signed out and the next start attempts no restore. Returns the hydrated
   * auth state (empty access token — the caller's refresh mints a real
   * one), or null when there is nothing usable on disk.
   */
  private async hydratePersistedAuth(): Promise<PagePocketAuthState | null> {
    const record = await this.loadPersistedAuthRecord();
    if (!record) return null;
    const persisted = await this.loadPersistedAuthLocal();
    if (!persisted) {
      console.warn(
        "[PagePocketClient] keep-signed-in record unreadable " +
          "(undecryptable or malformed) — removing it",
      );
      await this.clearPersistedAuthLocal();
      return null;
    }
    return {
      accessToken: "",
      refreshToken: persisted.refreshToken,
      expiresAt: 0,
      user: persisted.user,
    };
  }

  /**
   * Remove the auth state persisted by pre-D11 versions in
   * chrome.storage.local (on disk). That legacy `pagepocket_auth` record
   * contains an ACCESS TOKEN, which must never live on disk — the migration
   * wipe stays. It targets only the legacy key: the opt-in keep-signed-in
   * slice uses a dedicated key (pagepocket_auth_persisted) that holds no
   * access token and is cleared solely on logout / refresh failure /
   * keep-signed-in-OFF login (D3), never here.
   */
  private async scrubLegacyLocalAuth(): Promise<void> {
    try {
      if (!chrome?.storage?.local) return;
      await chrome.storage.local.remove(PAGEPOCKET_AUTH_STORAGE_KEY);
    } catch {
      // Non-critical
    }
  }
}

/** Singleton instance for use throughout the extension background context. */
export const pagepocketClient = new PagePocketClient();
