/**
 * Tests for PagePocketClient auth persistence.
 *
 * D11 / task 7.2 baseline: auth state persists in chrome.storage.session
 * (cleared when the browser closes) and never in chrome.storage.local.
 *
 * easier-auth D1/D3/D8: with keep-signed-in opted in, exactly the refresh
 * token + user record (plus the cloud binding) are mirrored to
 * chrome.storage.local; the access token and expiry NEVER touch disk.
 * Persisted copies are cleared on logout, refresh failure, and
 * keep-signed-in-OFF sign-ins. (google-only-auth: sign-ins go through
 * googleLogin — the password login/register endpoints were removed.)
 */

import {
  PagePocketAuthError,
  PagePocketClient,
  PagePocketTransientError,
} from "../../src/background/pagepocket-client";
import {
  PAGEPOCKET_AUTH_PERSISTED_KEY,
  PAGEPOCKET_AUTH_STORAGE_KEY,
  PAGEPOCKET_CLOUD_BINDING_KEY,
} from "../../src/types/authTypes";
import {
  __setTokenVaultKeyProviderForTests,
  decryptSecret,
  encryptSecret,
  isEncryptedSecret,
} from "../../src/background/token-vault";
import { messageActions } from "../../src/common/message";
import { messageWorker } from "../../src/background/message";

// ---------------------------------------------------------------------------
// background/message (for the PAGEPOCKET_GET_ACCESS_TOKEN handler tests) —
// its import graph pulls jobs → download.ts, which calls
// initializeDownloadListener() at module init and needs chrome.downloads
// (not in the setup.cjs mock). Keep that graph out — same pattern as
// message-handler.test.ts / pagepocket-store-init.test.ts.
// ---------------------------------------------------------------------------

vi.mock("../../src/background/jobs", () => ({
  scrollDownAndScrape: vi.fn(),
  startDownload: vi.fn(),
}));

vi.mock("../../src/background/download", () => ({
  downloadResourcesWithIncrementalAssembly: vi.fn(),
}));

vi.mock("../../src/background/merge-html", () => ({
  mergeHtmlIncremental: vi.fn(),
}));

vi.mock("../../src/background/scraper-state", () => ({
  pauseScraping: vi.fn(),
  resumeScraping: vi.fn(),
  stopScraping: vi.fn(),
}));

const AUTH_KEY = PAGEPOCKET_AUTH_STORAGE_KEY;
const PERSISTED_KEY = PAGEPOCKET_AUTH_PERSISTED_KEY;
const BINDING_KEY = PAGEPOCKET_CLOUD_BINDING_KEY;

// ---------------------------------------------------------------------------
// chrome.storage mocks (setup.cjs only provides storage.local get/set)
// ---------------------------------------------------------------------------

const sessionStore: Record<string, unknown> = {};

if (typeof globalThis.chrome?.storage === "object") {
  (globalThis.chrome.storage as Record<string, unknown>).session = {
    _store: sessionStore, // Exposed for test cleanup/assertions
    get: async (keys: string | string[]) => {
      const keyArr = Array.isArray(keys) ? keys : [keys];
      const result: Record<string, unknown> = {};
      for (const k of keyArr) {
        if (sessionStore[k] !== undefined) {
          result[k] = sessionStore[k];
        }
      }
      return result;
    },
    set: async (items: Record<string, unknown>) => {
      Object.assign(sessionStore, items);
    },
    remove: async (keys: string | string[]) => {
      const keyArr = Array.isArray(keys) ? keys : [keys];
      for (const k of keyArr) {
        delete sessionStore[k];
      }
    },
  };

  const localArea = globalThis.chrome.storage.local as Record<
    string,
    unknown
  > & { _store: Record<string, unknown> };
  if (typeof localArea.remove !== "function") {
    localArea.remove = async (keys: string | string[]) => {
      const keyArr = Array.isArray(keys) ? keys : [keys];
      for (const k of keyArr) {
        delete localArea._store[k];
      }
    };
  }
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function mockResponse(status: number, body: unknown = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function authPayload(overrides: Record<string, unknown> = {}) {
  return {
    access_token: "access-1",
    refresh_token: "refresh-1",
    expires_at: Math.floor(Date.now() / 1000) + 3600,
    user: { id: "user-1", email: "user@example.com" },
    ...overrides,
  };
}

/**
 * PKCE-bound code params the panel sends for the Google exchange
 * (google-only-auth: googleLogin is the only sign-in entry point).
 */
const GOOGLE_CODE = {
  code: "google-auth-code-1",
  code_verifier: "verifier-1",
  redirect_uri: "https://abcdefghijklmnop123456.chromiumapp.org/",
};

// Token vault: node has WebCrypto but no IndexedDB — use an in-memory
// non-extractable key (the production provider keeps it in IndexedDB).
const vaultKeyPromise = crypto.subtle.generateKey(
  { name: "AES-GCM", length: 256 },
  false,
  ["encrypt", "decrypt"],
);
__setTokenVaultKeyProviderForTests(() => vaultKeyPromise);

/** Decrypt the refresh token persisted in chrome.storage.local. */
async function persistedRefreshToken(): Promise<string | null> {
  const record = localStore()[PERSISTED_KEY] as
    | { refreshTokenEnc?: unknown }
    | undefined;
  if (!record || !isEncryptedSecret(record.refreshTokenEnc)) return null;
  return decryptSecret(record.refreshTokenEnc);
}

function localStore(): Record<string, unknown> {
  return (globalThis.chrome?.storage?.local?._store ?? {}) as Record<
    string,
    unknown
  >;
}

/**
 * Keep-signed-in restore through the production entry point
 * (getAccessToken → refreshWithMutex with disk restore): the persisted
 * auth state on success, null on a definitive failure, rethrow on a
 * transient one.
 */
async function restoreSession(client: PagePocketClient) {
  try {
    await client.getAccessToken();
  } catch (err) {
    if (err instanceof PagePocketTransientError) throw err;
    return null;
  }
  return (client as unknown as { authState: any }).authState;
}

describe("PagePocketClient auth persistence", () => {
  let fetchSpy: vi.SpiedFunction<typeof globalThis.fetch>;

  beforeEach(() => {
    fetchSpy = vi.spyOn(globalThis, "fetch");
    vi.clearAllMocks();
    Object.keys(sessionStore).forEach((k) => delete sessionStore[k]);
    const store = globalThis.chrome?.storage?.local?._store as
      | Record<string, unknown>
      | undefined;
    if (store) {
      Object.keys(store).forEach((k) => delete store[k]);
    }
  });

  afterEach(() => {
    fetchSpy.mockRestore();
  });

  it("googleLogin persists auth state to chrome.storage.session, not local", async () => {
    fetchSpy.mockImplementation(async (url: string | URL | Request) => {
      const urlStr = typeof url === "string" ? url : url.toString();
      if (urlStr.includes("/auth/google")) {
        return mockResponse(200, authPayload());
      }
      return mockResponse(404, {});
    });

    const client = new PagePocketClient();
    const state = await client.googleLogin(GOOGLE_CODE);

    expect(state.accessToken).toBe("access-1");
    expect(sessionStore[AUTH_KEY]).toMatchObject({
      accessToken: "access-1",
      refreshToken: "refresh-1",
      user: { id: "user-1" },
    });
    // Nothing may land in the on-disk local area
    expect(localStore()[AUTH_KEY]).toBeUndefined();
  });

  it("(google-only-auth) password login/register methods are removed", async () => {
    const client = new PagePocketClient();
    const methods = client as unknown as Record<string, unknown>;
    expect(methods.login).toBeUndefined();
    expect(methods.register).toBeUndefined();
    expect(typeof methods.googleLogin).toBe("function");
  });

  it("logout removes the auth state from session storage", async () => {
    fetchSpy.mockImplementation(async (url: string | URL | Request) => {
      const urlStr = typeof url === "string" ? url : url.toString();
      if (urlStr.includes("/auth/google")) {
        return mockResponse(200, authPayload());
      }
      if (urlStr.includes("/auth/logout")) {
        return new Response(null, { status: 204 });
      }
      return mockResponse(404, {});
    });

    const client = new PagePocketClient();
    await client.googleLogin(GOOGLE_CODE);
    expect(sessionStore[AUTH_KEY]).toBeDefined();

    await client.logout();
    expect(sessionStore[AUTH_KEY]).toBeUndefined();
  });

  it("picks up persisted auth from session storage for authenticated calls", async () => {
    // Simulate a login from earlier in this browser session (new client
    // instance → empty in-memory state, auth must come from storage).
    sessionStore[AUTH_KEY] = {
      accessToken: "stored-access",
      refreshToken: "stored-refresh",
      expiresAt: Math.floor(Date.now() / 1000) + 3600,
      user: { id: "user-1", email: "user@example.com" },
    };

    fetchSpy.mockImplementation(
      async (url: string | URL | Request, init?: RequestInit) => {
        const urlStr = typeof url === "string" ? url : url.toString();
        if (urlStr.includes("/archive/pages/ingest")) {
          const h = init?.headers as Headers;
          expect(h?.get?.("Authorization")).toBe("Bearer stored-access");
          return mockResponse(200, {
            success: true,
            page_id: "p1",
            message: "ok",
            api_version: "v1",
          });
        }
        return mockResponse(404, {});
      },
    );

    const client = new PagePocketClient();
    const result = await client.ingestPage({
      url: "https://example.com",
      htmlContent: new Blob(["<html></html>"]),
    });

    expect(result.page_id).toBe("p1");
  });

  it("refreshes an expired session token and updates session storage", async () => {
    sessionStore[AUTH_KEY] = {
      accessToken: "expired-access",
      refreshToken: "stored-refresh",
      expiresAt: Math.floor(Date.now() / 1000) - 60, // expired
      user: { id: "user-1", email: "user@example.com" },
    };

    fetchSpy.mockImplementation(
      async (url: string | URL | Request, init?: RequestInit) => {
        const urlStr = typeof url === "string" ? url : url.toString();
        if (urlStr.includes("/auth/refresh")) {
          expect(JSON.parse(init?.body as string).refresh_token).toBe(
            "stored-refresh",
          );
          return mockResponse(200, {
            access_token: "fresh-access",
            refresh_token: "fresh-refresh",
            expires_at: Math.floor(Date.now() / 1000) + 3600,
          });
        }
        if (urlStr.includes("/archive/pages/ingest")) {
          const h = init?.headers as Headers;
          expect(h?.get?.("Authorization")).toBe("Bearer fresh-access");
          return mockResponse(200, {
            success: true,
            page_id: "p2",
            message: "ok",
            api_version: "v1",
          });
        }
        return mockResponse(404, {});
      },
    );

    const client = new PagePocketClient();
    await client.ingestPage({
      url: "https://example.com",
      htmlContent: new Blob(["<html></html>"]),
    });

    expect(sessionStore[AUTH_KEY]).toMatchObject({
      accessToken: "fresh-access",
      refreshToken: "fresh-refresh",
    });
  });

  it("scrubs legacy auth state from chrome.storage.local on load", async () => {
    localStore()[AUTH_KEY] = {
      accessToken: "legacy-access",
      refreshToken: "legacy-refresh",
      expiresAt: Math.floor(Date.now() / 1000) + 3600,
      user: { id: "user-legacy" },
    };

    fetchSpy.mockImplementation(
      async (url: string | URL | Request, init?: RequestInit) => {
        const urlStr = typeof url === "string" ? url : url.toString();
        if (urlStr.includes("/archive/pages/ingest")) {
          // Session storage was empty → not authenticated; the call must not
          // fall back to the legacy on-disk token.
          const h = init?.headers as Headers;
          expect(h?.get?.("Authorization")).toBe("Bearer stored-access");
          return mockResponse(200, {
            success: true,
            page_id: "p3",
            message: "ok",
            api_version: "v1",
          });
        }
        return mockResponse(404, {});
      },
    );

    sessionStore[AUTH_KEY] = {
      accessToken: "stored-access",
      refreshToken: "stored-refresh",
      expiresAt: Math.floor(Date.now() / 1000) + 3600,
      user: { id: "user-1", email: "user@example.com" },
    };

    const client = new PagePocketClient();
    await client.ingestPage({
      url: "https://example.com",
      htmlContent: new Blob(["<html></html>"]),
    });

    expect(localStore()[AUTH_KEY]).toBeUndefined();
  });
});

// ---------------------------------------------------------------------------
// easier-auth D1/D3/D8 — keep-me-signed-in persistence
// ---------------------------------------------------------------------------

describe("PagePocketClient keep-signed-in persistence", () => {
  let fetchSpy: vi.SpiedFunction<typeof globalThis.fetch>;

  beforeEach(() => {
    fetchSpy = vi.spyOn(globalThis, "fetch");
    vi.clearAllMocks();
    Object.keys(sessionStore).forEach((k) => delete sessionStore[k]);
    const store = globalThis.chrome?.storage?.local?._store as
      | Record<string, unknown>
      | undefined;
    if (store) {
      Object.keys(store).forEach((k) => delete store[k]);
    }
  });

  afterEach(() => {
    fetchSpy.mockRestore();
  });

  it("googleLogin with keepSignedIn persists only the refresh token + user to local", async () => {
    fetchSpy.mockImplementation(async (url: string | URL | Request) => {
      const urlStr = typeof url === "string" ? url.toString() : String(url);
      if (urlStr.includes("/auth/google")) {
        return mockResponse(200, authPayload());
      }
      return mockResponse(404, {});
    });

    const client = new PagePocketClient();
    await client.googleLogin(GOOGLE_CODE, true);

    // Full state lives in session storage
    expect(sessionStore[AUTH_KEY]).toMatchObject({
      accessToken: "access-1",
      refreshToken: "refresh-1",
    });
    // Only the refresh token + user land on disk — never the access token
    const persisted = localStore()[PERSISTED_KEY] as Record<string, unknown>;
    expect(persisted).toEqual({
      refreshTokenEnc: expect.objectContaining({ v: 1 }),
      user: { id: "user-1", email: "user@example.com" },
    });
    // The refresh token is on disk only as ciphertext (content scripts can
    // read storage.local) — never in plaintext.
    expect(JSON.stringify(localStore())).not.toContain("refresh-1");
    expect(await persistedRefreshToken()).toBe("refresh-1");
    expect(JSON.stringify(localStore())).not.toContain("access-1");
    expect(localStore()[AUTH_KEY]).toBeUndefined();
  });

  it("googleLogin with keepSignedIn off removes stale persisted copies from local", async () => {
    localStore()[PERSISTED_KEY] = {
      refreshToken: "stale-refresh",
      user: { id: "user-stale" },
    };

    fetchSpy.mockImplementation(async (url: string | URL | Request) => {
      const urlStr = typeof url === "string" ? url.toString() : String(url);
      if (urlStr.includes("/auth/google")) {
        return mockResponse(200, authPayload());
      }
      return mockResponse(404, {});
    });

    const client = new PagePocketClient();
    await client.googleLogin(GOOGLE_CODE, false);

    expect(localStore()[PERSISTED_KEY]).toBeUndefined();
    expect(sessionStore[AUTH_KEY]).toBeDefined();
  });

  it("refresh rotation updates the persisted refresh token in session and local", async () => {
    fetchSpy.mockImplementation(async (url: string | URL | Request) => {
      const urlStr = typeof url === "string" ? url.toString() : String(url);
      if (urlStr.includes("/auth/google")) {
        return mockResponse(200, authPayload());
      }
      if (urlStr.includes("/auth/refresh")) {
        return mockResponse(200, {
          access_token: "access-2",
          refresh_token: "refresh-2",
          expires_at: Math.floor(Date.now() / 1000) + 3600,
        });
      }
      return mockResponse(404, {});
    });

    const client = new PagePocketClient();
    await client.googleLogin(GOOGLE_CODE, true);
    await client.getAccessToken({ forceRefresh: true });

    expect(sessionStore[AUTH_KEY]).toMatchObject({
      accessToken: "access-2",
      refreshToken: "refresh-2",
    });
    expect(await persistedRefreshToken()).toBe("refresh-2");
    expect(JSON.stringify(localStore())).not.toContain("access-2");
  });

  it("refresh rotation does not write local when keep-signed-in is inactive", async () => {
    fetchSpy.mockImplementation(async (url: string | URL | Request) => {
      const urlStr = typeof url === "string" ? url.toString() : String(url);
      if (urlStr.includes("/auth/google")) {
        return mockResponse(200, authPayload());
      }
      if (urlStr.includes("/auth/refresh")) {
        return mockResponse(200, {
          access_token: "access-2",
          refresh_token: "refresh-2",
          expires_at: Math.floor(Date.now() / 1000) + 3600,
        });
      }
      return mockResponse(404, {});
    });

    const client = new PagePocketClient();
    await client.googleLogin(GOOGLE_CODE, false);
    await client.getAccessToken({ forceRefresh: true });

    expect(sessionStore[AUTH_KEY]).toMatchObject({ refreshToken: "refresh-2" });
    expect(localStore()[PERSISTED_KEY]).toBeUndefined();
  });

  it("logout wipes the persisted session and mirrored binding from local", async () => {
    fetchSpy.mockImplementation(async (url: string | URL | Request) => {
      const urlStr = typeof url === "string" ? url.toString() : String(url);
      if (urlStr.includes("/auth/google")) {
        return mockResponse(200, authPayload());
      }
      if (urlStr.includes("/auth/logout")) {
        return new Response(null, { status: 204 });
      }
      return mockResponse(404, {});
    });

    const client = new PagePocketClient();
    await client.googleLogin(GOOGLE_CODE, true);
    localStore()[BINDING_KEY] = { status: "bound", pagepocketUserId: "u1" };
    sessionStore[BINDING_KEY] = { status: "bound", pagepocketUserId: "u1" };
    expect(localStore()[PERSISTED_KEY]).toBeDefined();

    await client.logout();

    expect(sessionStore[AUTH_KEY]).toBeUndefined();
    expect(sessionStore[BINDING_KEY]).toBeUndefined();
    expect(localStore()[PERSISTED_KEY]).toBeUndefined();
    expect(localStore()[BINDING_KEY]).toBeUndefined();
  });

  it("keep-signed-in restore mints an access token from the persisted refresh token", async () => {
    localStore()[PERSISTED_KEY] = {
      refreshToken: "persisted-refresh",
      user: { id: "user-1", email: "user@example.com" },
    };

    fetchSpy.mockImplementation(
      async (url: string | URL | Request, init?: RequestInit) => {
        const urlStr = typeof url === "string" ? url.toString() : String(url);
        if (urlStr.includes("/auth/refresh")) {
          expect(JSON.parse(init?.body as string).refresh_token).toBe(
            "persisted-refresh",
          );
          return mockResponse(200, {
            access_token: "restored-access",
            refresh_token: "rotated-refresh",
            expires_at: Math.floor(Date.now() / 1000) + 3600,
          });
        }
        return mockResponse(404, {});
      },
    );

    const client = new PagePocketClient();
    const state = await restoreSession(client);

    expect(state).not.toBeNull();
    expect(state!.accessToken).toBe("restored-access");
    expect(state!.user).toEqual({ id: "user-1", email: "user@example.com" });
    // Rotation re-persists the new refresh token on disk
    expect(await persistedRefreshToken()).toBe("rotated-refresh");
    expect(sessionStore[AUTH_KEY]).toMatchObject({
      accessToken: "restored-access",
    });
  });

  it("keep-signed-in restore clears both storage areas when the refresh fails", async () => {
    localStore()[PERSISTED_KEY] = {
      refreshToken: "revoked-refresh",
      user: { id: "user-1", email: "user@example.com" },
    };
    localStore()[BINDING_KEY] = { status: "bound", pagepocketUserId: "u1" };

    fetchSpy.mockImplementation(async (url: string | URL | Request) => {
      const urlStr = typeof url === "string" ? url.toString() : String(url);
      if (urlStr.includes("/auth/refresh")) {
        // Reuse detection revoked the token server-side
        return mockResponse(401, { detail: "Token reused or revoked" });
      }
      return mockResponse(404, {});
    });

    const client = new PagePocketClient();
    const state = await restoreSession(client);

    expect(state).toBeNull();
    expect(localStore()[PERSISTED_KEY]).toBeUndefined();
    expect(localStore()[BINDING_KEY]).toBeUndefined();
    expect(sessionStore[AUTH_KEY]).toBeUndefined();
  });

  it("keep-signed-in restore returns null without network calls when nothing is persisted", async () => {
    fetchSpy.mockImplementation(async () => {
      throw new Error("must not be called");
    });

    const client = new PagePocketClient();
    const state = await restoreSession(client);

    expect(state).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// keep-signed-in logout-on-restart — refresh race + rotation persistence
//
// (a) Two mounted components both fired initializeFromStorage →
//     restorePersistedSession, and the direct refreshToken() call bypassed
//     the mutex: two concurrent refreshes with the SAME refresh token trip
//     backend reuse detection, which revokes the whole token family → the
//     second refresh fails → clearAuth() → logged out on every restart.
// (b) In the MV3 service-worker context authState is null after a restart,
//     so refreshToken() dropped the rotated token ("if (this.authState)"
//     persist gate) while storage kept the now-revoked one.
// ---------------------------------------------------------------------------

describe("PagePocketClient refresh race + rotation persistence", () => {
  let fetchSpy: vi.SpiedFunction<typeof globalThis.fetch>;

  beforeEach(() => {
    fetchSpy = vi.spyOn(globalThis, "fetch");
    vi.clearAllMocks();
    Object.keys(sessionStore).forEach((k) => delete sessionStore[k]);
    const store = globalThis.chrome?.storage?.local?._store as
      | Record<string, unknown>
      | undefined;
    if (store) {
      Object.keys(store).forEach((k) => delete store[k]);
    }
  });

  afterEach(() => {
    fetchSpy.mockRestore();
  });

  it("serializes concurrent keep-signed-in restore calls — never the same refresh token twice", async () => {
    localStore()[PERSISTED_KEY] = {
      refreshToken: "persisted-refresh",
      user: { id: "user-1", email: "user@example.com" },
    };

    const refreshTokens: string[] = [];
    let refreshCallCount = 0;
    let releaseFirst: ((res: Response) => void) | undefined;
    const firstRefresh = new Promise<Response>((resolve) => {
      releaseFirst = resolve;
    });

    fetchSpy.mockImplementation(
      async (url: string | URL | Request, init?: RequestInit) => {
        const urlStr = typeof url === "string" ? url.toString() : String(url);
        if (urlStr.includes("/auth/refresh")) {
          refreshCallCount++;
          refreshTokens.push(JSON.parse(init?.body as string).refresh_token);
          if (refreshCallCount === 1) {
            // Hold the first refresh in flight so the second caller must
            // contend with the mutex while it is pending.
            return firstRefresh;
          }
          return mockResponse(200, {
            access_token: `access-${refreshCallCount}`,
            refresh_token: `rotated-${refreshCallCount}`,
            expires_at: Math.floor(Date.now() / 1000) + 3600,
          });
        }
        return mockResponse(404, {});
      },
    );

    const client = new PagePocketClient();
    const both = Promise.all([restoreSession(client), restoreSession(client)]);

    // Wait until the first refresh is on the wire, then release it with a
    // rotated token pair.
    await vi.waitFor(() =>
      expect(refreshTokens).toEqual(["persisted-refresh"]),
    );
    releaseFirst!(
      mockResponse(200, {
        access_token: "access-1",
        refresh_token: "rotated-1",
        expires_at: Math.floor(Date.now() / 1000) + 3600,
      }),
    );

    const [a, b] = await both;

    // Exactly ONE refresh hit the wire while both callers were pending —
    // the mutex promise is shared, so the second caller joined the first
    // instead of re-sending the same (now spent) token.
    expect(refreshTokens).toEqual(["persisted-refresh"]);
    expect(a).not.toBeNull();
    expect(b).not.toBeNull();
    expect(a!.accessToken).toBe("access-1");
    expect(b!.accessToken).toBe("access-1");
    expect(await persistedRefreshToken()).toBe("rotated-1");

    // A LATER restore hits the in-lock re-read (D2 / task 1.7): the stored
    // access token is still valid, so it is adopted WITHOUT a network
    // call — no second refresh, no chance of presenting a spent token.
    const c = await restoreSession(client);
    expect(refreshTokens).toEqual(["persisted-refresh"]);
    expect(c!.accessToken).toBe("access-1");
    expect(await persistedRefreshToken()).toBe("rotated-1");
  });

  it("getAccessToken with authState null hydrates from the persisted slice and persists the rotation", async () => {
    // MV3 restart: fresh client instance, nothing in memory, only the
    // keep-signed-in slice on disk.
    localStore()[PERSISTED_KEY] = {
      refreshToken: "persisted-refresh",
      user: { id: "user-1", email: "user@example.com" },
    };

    fetchSpy.mockImplementation(
      async (url: string | URL | Request, init?: RequestInit) => {
        const urlStr = typeof url === "string" ? url.toString() : String(url);
        if (urlStr.includes("/auth/refresh")) {
          expect(JSON.parse(init?.body as string).refresh_token).toBe(
            "persisted-refresh",
          );
          return mockResponse(200, {
            access_token: "access-9",
            refresh_token: "rotated-9",
            expires_at: Math.floor(Date.now() / 1000) + 3600,
          });
        }
        return mockResponse(404, {});
      },
    );

    const client = new PagePocketClient();
    const access = await client.getAccessToken();

    expect(access.accessToken).toBe("access-9");
    // The rotated pair replaces the old copy in BOTH areas — dropping it
    // here kept the revoked token on disk and wiped the session on the
    // next restart.
    expect(sessionStore[AUTH_KEY]).toMatchObject({
      accessToken: "access-9",
      refreshToken: "rotated-9",
    });
    expect(await persistedRefreshToken()).toBe("rotated-9");
    // The access token still never touches disk
    expect(JSON.stringify(localStore())).not.toContain("access-9");
  });

  it("getAccessToken with authState null hydrates from session storage without writing to disk", async () => {
    // Session-only auth (keep-signed-in off): expired copy in session
    // storage, nothing on disk.
    sessionStore[AUTH_KEY] = {
      accessToken: "expired-access",
      refreshToken: "session-refresh",
      expiresAt: Math.floor(Date.now() / 1000) - 60,
      user: { id: "user-1", email: "user@example.com" },
    };

    fetchSpy.mockImplementation(async (url: string | URL | Request) => {
      const urlStr = typeof url === "string" ? url.toString() : String(url);
      if (urlStr.includes("/auth/refresh")) {
        return mockResponse(200, {
          access_token: "access-8",
          refresh_token: "rotated-8",
          expires_at: Math.floor(Date.now() / 1000) + 3600,
        });
      }
      return mockResponse(404, {});
    });

    const client = new PagePocketClient();
    await client.getAccessToken();

    expect(sessionStore[AUTH_KEY]).toMatchObject({
      accessToken: "access-8",
      refreshToken: "rotated-8",
    });
    // No keep-signed-in slice existed → no disk write may appear
    expect(localStore()[PERSISTED_KEY]).toBeUndefined();
  });

  it("getAccessToken with authState null and nothing in storage throws instead of fabricating state", async () => {
    fetchSpy.mockImplementation(async () => {
      throw new Error("must not be called");
    });

    const client = new PagePocketClient();
    await expect(client.getAccessToken()).rejects.toBeInstanceOf(
      PagePocketAuthError,
    );
    expect(sessionStore[AUTH_KEY]).toBeUndefined();
    expect(localStore()[PERSISTED_KEY]).toBeUndefined();
  });
});

// ---------------------------------------------------------------------------
// extension-auth-and-queue-reliability — single refresh owner across
// contexts (D1/D2, tasks 1.6/1.7), restore racing an in-flight refresh
// (D2 / task 1.8), and refresh failure classification (D3, tasks 2.1–2.3).
// ---------------------------------------------------------------------------

/** Response with arbitrary headers (for Retry-After tests). */
function mockResponseWithHeaders(
  status: number,
  headers: Record<string, string>,
  body: unknown = {},
): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
}

describe("PagePocketClient cross-context refresh (single refresh owner)", () => {
  let fetchSpy: vi.SpiedFunction<typeof globalThis.fetch>;
  /** chrome.storage.onChanged listeners captured from client instances. */
  let sessionListeners: Array<
    (
      changes: Record<string, { newValue?: unknown; oldValue?: unknown }>,
      area: string,
    ) => void
  >;
  let restoreSessionMock: (() => void) | undefined;

  /**
   * Patch the file-level session mock so every set/remove dispatches
   * chrome.storage.onChanged to registered listeners — simulating Chrome's
   * cross-context notification (task 1.6), which the mock normally omits.
   */
  function installStorageSyncDispatch(): void {
    const area = globalThis.chrome!.storage!.session as unknown as {
      set: (items: Record<string, unknown>) => Promise<void>;
      remove: (keys: string | string[]) => Promise<void>;
    };
    const originalSet = area.set;
    const originalRemove = area.remove;
    sessionListeners = [];
    area.set = async (items: Record<string, unknown>) => {
      await originalSet(items);
      const changes: Record<string, { newValue: unknown }> = {};
      for (const [k, v] of Object.entries(items)) changes[k] = { newValue: v };
      for (const listener of sessionListeners) listener(changes, "session");
    };
    area.remove = async (keys: string | string[]) => {
      await originalRemove(keys);
      const keyArr = Array.isArray(keys) ? keys : [keys];
      const changes: Record<string, { oldValue: unknown }> = {};
      for (const k of keyArr) changes[k] = { oldValue: sessionStore[k] };
      for (const listener of sessionListeners) listener(changes, "session");
    };
    (
      globalThis.chrome!.storage as unknown as Record<string, unknown>
    ).onChanged = {
      addListener: (fn: (typeof sessionListeners)[number]) =>
        sessionListeners.push(fn),
      removeListener: vi.fn(),
    };
    restoreSessionMock = () => {
      area.set = originalSet;
      area.remove = originalRemove;
      delete (globalThis.chrome!.storage as unknown as Record<string, unknown>)
        .onChanged;
    };
  }

  beforeEach(() => {
    fetchSpy = vi.spyOn(globalThis, "fetch");
    vi.clearAllMocks();
    Object.keys(sessionStore).forEach((k) => delete sessionStore[k]);
    const store = globalThis.chrome?.storage?.local?._store as
      | Record<string, unknown>
      | undefined;
    if (store) {
      Object.keys(store).forEach((k) => delete store[k]);
    }
    installStorageSyncDispatch();
  });

  afterEach(() => {
    fetchSpy.mockRestore();
    restoreSessionMock?.();
  });

  it("8.7: concurrent token requests (two panels via the message handler + a worker-internal call) produce exactly ONE refresh — no family reuse, no logout", async () => {
    // Both requests start from the same expired session copy. The PANEL
    // requests go through the message handler (task 1.1) — i.e. they are
    // served by the service worker's single pagepocketClient instance,
    // whose mutex makes them single-flight. The third caller simulates a
    // worker-internal token need (e.g. cloud-binding) on the same owner.
    sessionStore[AUTH_KEY] = {
      accessToken: "expired-access",
      refreshToken: "family-refresh-1",
      expiresAt: Math.floor(Date.now() / 1000) - 60,
      user: { id: "user-1", email: "user@example.com" },
    };

    const refreshBodies: string[] = [];
    fetchSpy.mockImplementation(
      async (url: string | URL | Request, init?: RequestInit) => {
        const urlStr = typeof url === "string" ? url.toString() : String(url);
        if (urlStr.includes("/auth/refresh")) {
          const presented = JSON.parse(init?.body as string).refresh_token;
          refreshBodies.push(presented);
          if (presented === "family-refresh-1" && refreshBodies.length > 1) {
            // Backend reuse detection: presenting a spent token revokes
            // the whole token family.
            return mockResponse(401, { detail: "Token reused or revoked" });
          }
          return mockResponse(200, {
            access_token: "rotated-access",
            refresh_token: "family-refresh-2",
            expires_at: Math.floor(Date.now() / 1000) + 3600,
          });
        }
        return mockResponse(404, {});
      },
    );

    const { pagepocketClient } =
      await import("../../src/background/pagepocket-client");
    const addMessage = vi.fn();
    const [panelReply1, panelReply2, workerToken] = await Promise.all([
      messageWorker(
        messageActions.PAGEPOCKET_GET_ACCESS_TOKEN,
        { forceRefresh: true },
        addMessage,
      ),
      messageWorker(messageActions.PAGEPOCKET_GET_ACCESS_TOKEN, {}, addMessage),
      pagepocketClient.getValidAccessToken(),
    ]);

    // Exactly ONE refresh hit the wire; the spent token was never
    // presented twice (reuse detection never fired).
    expect(refreshBodies).toEqual(["family-refresh-1"]);

    // Every caller received the SAME new token.
    expect(panelReply1).toMatchObject({
      accessToken: "rotated-access",
      user: { id: "user-1" },
    });
    expect(panelReply2).toMatchObject({ accessToken: "rotated-access" });
    expect(workerToken).toBe("rotated-access");

    // Session storage holds the rotated pair — nobody was logged out.
    expect(sessionStore[AUTH_KEY]).toMatchObject({
      accessToken: "rotated-access",
      refreshToken: "family-refresh-2",
    });

    // A SECOND PagePocketClient instance in the same storage realm (the
    // "what another context sees" witness) adopts the rotation purely via
    // its onChanged subscription / in-lock re-read: it serves the token
    // with ZERO additional refresh requests.
    const secondContext = new PagePocketClient();
    expect((await secondContext.getAccessToken()).accessToken).toBe(
      "rotated-access",
    );
    expect(refreshBodies).toEqual(["family-refresh-1"]);
  });

  it("8.7b: an instance adopts a rotation from another context purely via storage.onChanged (task 1.6)", async () => {
    // Valid session in storage; instance subscribes, then ANOTHER context
    // rotates the family. The subscriber must present the new token on
    // its next getAccessToken without any refresh of its own.
    sessionStore[AUTH_KEY] = {
      accessToken: "old-access",
      refreshToken: "old-refresh",
      expiresAt: Math.floor(Date.now() / 1000) + 3600,
      user: { id: "user-1", email: "user@example.com" },
    };

    fetchSpy.mockImplementation(async () => {
      throw new Error("must not be called — a valid token needs no refresh");
    });

    const subscriber = new PagePocketClient();
    // Prime the in-memory cache with the pre-rotation state.
    expect((await subscriber.getAccessToken()).accessToken).toBe("old-access");

    // Another context rotates and writes session storage (dispatch fires).
    const rotated = {
      accessToken: "new-access",
      refreshToken: "new-refresh",
      expiresAt: Math.floor(Date.now() / 1000) + 3600,
      user: { id: "user-1", email: "user@example.com" },
    };
    await globalThis.chrome!.storage!.session!.set({
      [AUTH_KEY]: rotated,
    });

    // No network call — the onChanged listener replaced the cached state.
    expect((await subscriber.getAccessToken()).accessToken).toBe("new-access");

    // Removal clears the subscriber's state too.
    await globalThis.chrome!.storage!.session!.remove(AUTH_KEY);
    await expect(subscriber.getAccessToken()).rejects.toBeInstanceOf(
      PagePocketAuthError,
    );
  });
});

describe("PagePocketClient restore racing an in-flight refresh (task 1.8)", () => {
  let fetchSpy: vi.SpiedFunction<typeof globalThis.fetch>;

  beforeEach(() => {
    fetchSpy = vi.spyOn(globalThis, "fetch");
    vi.clearAllMocks();
    Object.keys(sessionStore).forEach((k) => delete sessionStore[k]);
    const store = globalThis.chrome?.storage?.local?._store as
      | Record<string, unknown>
      | undefined;
    if (store) {
      Object.keys(store).forEach((k) => delete store[k]);
    }
  });

  afterEach(() => {
    fetchSpy.mockRestore();
  });

  it("8.8: restore during an in-flight refresh joins the mutex — rotated token kept, stale persisted token presented zero times", async () => {
    // Session holds an expired token; disk holds a DIFFERENT (stale)
    // slice from before the restart.
    sessionStore[AUTH_KEY] = {
      accessToken: "expired-access",
      refreshToken: "session-refresh",
      expiresAt: Math.floor(Date.now() / 1000) - 60,
      user: { id: "user-1", email: "user@example.com" },
    };
    localStore()[PERSISTED_KEY] = {
      refreshToken: "stale-persisted-refresh",
      user: { id: "user-1", email: "user@example.com" },
    };

    const refreshBodies: string[] = [];
    let releaseRefresh!: (res: Response) => void;
    const refreshGate = new Promise<Response>((resolve) => {
      releaseRefresh = resolve;
    });

    fetchSpy.mockImplementation(
      async (url: string | URL | Request, init?: RequestInit) => {
        const urlStr = typeof url === "string" ? url.toString() : String(url);
        if (urlStr.includes("/auth/refresh")) {
          refreshBodies.push(JSON.parse(init?.body as string).refresh_token);
          return refreshGate;
        }
        return mockResponse(404, {});
      },
    );

    const client = new PagePocketClient();
    const inFlight = client.getAccessToken(); // refresh starts with "session-refresh"
    await vi.waitFor(() => expect(refreshBodies).toEqual(["session-refresh"]));

    // The restore lands while the refresh is on the wire: it must JOIN
    // the in-flight mutex, never hydrate the disk slice over it.
    const restorePromise = restoreSession(client);

    releaseRefresh!(
      mockResponse(200, {
        access_token: "rotated-access",
        refresh_token: "rotated-refresh",
        expires_at: Math.floor(Date.now() / 1000) + 3600,
      }),
    );

    const state = await restorePromise;
    const token = await inFlight;

    // The stale persisted token was presented ZERO times; the rotated
    // family survived.
    expect(refreshBodies).toEqual(["session-refresh"]);
    expect(state?.accessToken).toBe("rotated-access");
    expect(state?.refreshToken).toBe("rotated-refresh");
    expect(token.accessToken).toBe("rotated-access");
    expect(sessionStore[AUTH_KEY]).toMatchObject({
      accessToken: "rotated-access",
      refreshToken: "rotated-refresh",
    });
    // The racing restore never re-presented the disk slice — and the
    // rotation's easier-auth D8 persistence replaced it with the rotated
    // (current-family) token, as after any refresh.
    expect(await persistedRefreshToken()).toBe("rotated-refresh");
  });

  it("8.8b: restore after a completed refresh adopts the rotated token from the in-lock re-read", async () => {
    localStore()[PERSISTED_KEY] = {
      refreshToken: "persisted-refresh",
      user: { id: "user-1", email: "user@example.com" },
    };
    const refreshBodies: string[] = [];
    fetchSpy.mockImplementation(
      async (url: string | URL | Request, init?: RequestInit) => {
        const urlStr = typeof url === "string" ? url.toString() : String(url);
        if (urlStr.includes("/auth/refresh")) {
          refreshBodies.push(JSON.parse(init?.body as string).refresh_token);
          return mockResponse(200, {
            access_token: "rotated-access",
            refresh_token: "rotated-refresh",
            expires_at: Math.floor(Date.now() / 1000) + 3600,
          });
        }
        return mockResponse(404, {});
      },
    );

    const client = new PagePocketClient();
    // A concurrent restore pair (two mounted panels) — exactly one refresh.
    const [a, b] = await Promise.all([
      restoreSession(client),
      restoreSession(client),
    ]);
    expect(refreshBodies).toEqual(["persisted-refresh"]);
    expect(a?.accessToken).toBe("rotated-access");
    expect(b?.accessToken).toBe("rotated-access");
    expect(await persistedRefreshToken()).toBe("rotated-refresh");
  });
});

describe("PagePocketClient refresh failure classification (D3)", () => {
  let fetchSpy: vi.SpiedFunction<typeof globalThis.fetch>;

  /** Expired session copy + keep-signed-in slice, same refresh family. */
  async function seedExpiredSessionWithPersistedSlice(
    refreshToken: string,
  ): Promise<void> {
    sessionStore[AUTH_KEY] = {
      accessToken: "expired-access",
      refreshToken,
      expiresAt: Math.floor(Date.now() / 1000) - 60,
      user: { id: "user-1", email: "user@example.com" },
    };
    // Persisted copy — ciphertext only (the persistedRefreshToken() helper
    // decrypts it, mirroring the production record shape).
    localStore()[PERSISTED_KEY] = {
      refreshTokenEnc: await encryptSecret(refreshToken),
      user: { id: "user-1", email: "user@example.com" },
    };
  }

  beforeEach(() => {
    fetchSpy = vi.spyOn(globalThis, "fetch");
    vi.clearAllMocks();
    Object.keys(sessionStore).forEach((k) => delete sessionStore[k]);
    const store = globalThis.chrome?.storage?.local?._store as
      | Record<string, unknown>
      | undefined;
    if (store) {
      Object.keys(store).forEach((k) => delete store[k]);
    }
  });

  afterEach(() => {
    fetchSpy.mockRestore();
    vi.useRealTimers();
  });

  it("8.9a: a 503 keeps session + persisted storage, retries with backoff, and recovers", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    await seedExpiredSessionWithPersistedSlice("r1");
    let refreshCalls = 0;
    fetchSpy.mockImplementation(async (url: string | URL | Request) => {
      const urlStr = typeof url === "string" ? url.toString() : String(url);
      if (urlStr.includes("/auth/refresh")) {
        refreshCalls += 1;
        if (refreshCalls === 1) {
          return mockResponse(503, { detail: "Service Unavailable" });
        }
        return mockResponse(200, {
          access_token: "fresh-access",
          refresh_token: "r2",
          expires_at: Math.floor(Date.now() / 1000) + 3600,
        });
      }
      return mockResponse(404, {});
    });

    const client = new PagePocketClient();
    const promise = client.getAccessToken();

    // Flush the first (failing) attempt — scheduled at the 1 s backoff.
    await vi.advanceTimersByTimeAsync(0);
    expect(refreshCalls).toBe(1);
    // (D3) The transient failure left BOTH storage areas untouched.
    expect(sessionStore[AUTH_KEY]).toMatchObject({
      accessToken: "expired-access",
      refreshToken: "r1",
    });
    expect(await persistedRefreshToken()).toBe("r1");

    // The 1 s backoff elapses → retry succeeds.
    await vi.advanceTimersByTimeAsync(1_000);
    const result = await promise;
    expect(refreshCalls).toBe(2);
    expect(result.accessToken).toBe("fresh-access");
    expect(sessionStore[AUTH_KEY]).toMatchObject({
      accessToken: "fresh-access",
      refreshToken: "r2",
    });
    expect(await persistedRefreshToken()).toBe("r2");
  });

  it("8.9b: a 429 honors Retry-After instead of the base backoff", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    await seedExpiredSessionWithPersistedSlice("r1");
    let refreshCalls = 0;
    fetchSpy.mockImplementation(async (url: string | URL | Request) => {
      const urlStr = typeof url === "string" ? url.toString() : String(url);
      if (urlStr.includes("/auth/refresh")) {
        refreshCalls += 1;
        if (refreshCalls === 1) {
          return mockResponseWithHeaders(429, { "Retry-After": "2" }, {});
        }
        return mockResponse(200, {
          access_token: "fresh-access",
          refresh_token: "r2",
          expires_at: Math.floor(Date.now() / 1000) + 3600,
        });
      }
      return mockResponse(404, {});
    });

    const client = new PagePocketClient();
    const promise = client.getAccessToken();
    await vi.advanceTimersByTimeAsync(0);
    expect(refreshCalls).toBe(1);

    // At the 1 s base-backoff mark nothing happened yet — the server's
    // 2 s Retry-After wins over the client's 1 s default.
    await vi.advanceTimersByTimeAsync(1_000);
    expect(refreshCalls).toBe(1);

    await vi.advanceTimersByTimeAsync(1_000);
    const result = await promise;
    expect(refreshCalls).toBe(2);
    expect(result.accessToken).toBe("fresh-access");
    // Storage survived the 429.
    expect(sessionStore[AUTH_KEY]).toMatchObject({ refreshToken: "r2" });
  });

  it("8.9c: Retry-After is capped at 30 s", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    await seedExpiredSessionWithPersistedSlice("r1");
    let refreshCalls = 0;
    fetchSpy.mockImplementation(async (url: string | URL | Request) => {
      const urlStr = typeof url === "string" ? url.toString() : String(url);
      if (urlStr.includes("/auth/refresh")) {
        refreshCalls += 1;
        if (refreshCalls === 1) {
          return mockResponseWithHeaders(429, { "Retry-After": "120" }, {});
        }
        return mockResponse(200, {
          access_token: "fresh-access",
          refresh_token: "r2",
          expires_at: Math.floor(Date.now() / 1000) + 3600,
        });
      }
      return mockResponse(404, {});
    });

    const client = new PagePocketClient();
    const promise = client.getAccessToken();
    await vi.advanceTimersByTimeAsync(0);
    expect(refreshCalls).toBe(1);

    // 29 s in: still waiting (cap has not elapsed — and certainly not the
    // requested 120 s).
    await vi.advanceTimersByTimeAsync(29_000);
    expect(refreshCalls).toBe(1);

    await vi.advanceTimersByTimeAsync(1_000);
    await promise;
    expect(refreshCalls).toBe(2);
  });

  it("8.9d: a network error is transient — storage kept, retried, recovered", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    await seedExpiredSessionWithPersistedSlice("r1");
    let refreshCalls = 0;
    fetchSpy.mockImplementation(async (url: string | URL | Request) => {
      const urlStr = typeof url === "string" ? url.toString() : String(url);
      if (urlStr.includes("/auth/refresh")) {
        refreshCalls += 1;
        if (refreshCalls === 1) {
          throw new TypeError("Failed to fetch");
        }
        return mockResponse(200, {
          access_token: "fresh-access",
          refresh_token: "r2",
          expires_at: Math.floor(Date.now() / 1000) + 3600,
        });
      }
      return mockResponse(404, {});
    });

    const client = new PagePocketClient();
    const promise = client.getAccessToken();
    await vi.advanceTimersByTimeAsync(0);
    expect(refreshCalls).toBe(1);
    expect(sessionStore[AUTH_KEY]).toMatchObject({ refreshToken: "r1" });
    expect(await persistedRefreshToken()).toBe("r1");

    await vi.advanceTimersByTimeAsync(1_000);
    const result = await promise;
    expect(refreshCalls).toBe(2);
    expect(result.accessToken).toBe("fresh-access");
  });

  it("8.9e: exhausted transient retries reject with PagePocketTransientError and keep both storage areas", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    await seedExpiredSessionWithPersistedSlice("r1");
    let refreshCalls = 0;
    fetchSpy.mockImplementation(async (url: string | URL | Request) => {
      const urlStr = typeof url === "string" ? url.toString() : String(url);
      if (urlStr.includes("/auth/refresh")) {
        refreshCalls += 1;
        return mockResponse(503, { detail: "down" });
      }
      return mockResponse(404, {});
    });

    const client = new PagePocketClient();
    const promise = client.getAccessToken();
    // Mark the expected rejection as observed while the fake clock runs.
    promise.catch(() => {});
    // 1 s + 2 s + 4 s of backoff — initial attempt plus three retries.
    await vi.advanceTimersByTimeAsync(7_000);
    await expect(promise).rejects.toBeInstanceOf(PagePocketTransientError);
    expect(refreshCalls).toBe(4);
    // The user is NOT signed out: session + persisted slice intact.
    expect(sessionStore[AUTH_KEY]).toMatchObject({
      accessToken: "expired-access",
      refreshToken: "r1",
    });
    expect(await persistedRefreshToken()).toBe("r1");
  });

  it("8.9f: 400/401 are definitive — no retry, session + persisted storage cleared", async () => {
    for (const status of [400, 401]) {
      Object.keys(sessionStore).forEach((k) => delete sessionStore[k]);
      const store = globalThis.chrome?.storage?.local?._store as
        | Record<string, unknown>
        | undefined;
      if (store) Object.keys(store).forEach((k) => delete store[k]);
      await seedExpiredSessionWithPersistedSlice("r1");
      localStore()[BINDING_KEY] = { status: "bound", pagepocketUserId: "u1" };

      let refreshCalls = 0;
      fetchSpy.mockImplementation(async (url: string | URL | Request) => {
        const urlStr = typeof url === "string" ? url.toString() : String(url);
        if (urlStr.includes("/auth/refresh")) {
          refreshCalls += 1;
          return mockResponse(status, { detail: "invalid_grant" });
        }
        return mockResponse(404, {});
      });

      const client = new PagePocketClient();
      await expect(client.getAccessToken()).rejects.toBeInstanceOf(
        PagePocketAuthError,
      );
      // No backoff retry for a definitive grant verdict.
      expect(refreshCalls).toBe(1);
      // clearAuth wiped the session AND the persisted keep-signed-in
      // slice + mirrored binding.
      expect(sessionStore[AUTH_KEY]).toBeUndefined();
      expect(localStore()[PERSISTED_KEY]).toBeUndefined();
      expect(localStore()[BINDING_KEY]).toBeUndefined();
    }
  });

  it("8.9g: a transient failure out of authenticatedFetch propagates without clearing auth (task 2.3)", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    await seedExpiredSessionWithPersistedSlice("r1");
    let refreshCalls = 0;
    fetchSpy.mockImplementation(async (url: string | URL | Request) => {
      const urlStr = typeof url === "string" ? url.toString() : String(url);
      if (urlStr.includes("/auth/refresh")) {
        refreshCalls += 1;
        return mockResponse(503, { detail: "down" });
      }
      if (urlStr.includes("/archive/pages/ingest")) {
        return mockResponse(200, {
          success: true,
          page_id: "p1",
          message: "ok",
          api_version: "v1",
        });
      }
      return mockResponse(404, {});
    });

    const client = new PagePocketClient();
    // authenticatedFetch → ensureAccessToken → expired → mutex → the 503
    // exhausts the in-mutex backoff (initial + 3 retries, 1+2+4 s) and the
    // transient error must bubble up WITHOUT clearAuth.
    const promise = client.ingestPage({
      url: "https://example.com",
      htmlContent: new Blob(["<html></html>"]),
    });
    // Mark the expected rejection as observed while the fake clock runs.
    promise.catch(() => {});
    await vi.advanceTimersByTimeAsync(7_000);
    await expect(promise).rejects.toBeInstanceOf(PagePocketTransientError);

    expect(refreshCalls).toBe(4);
    // Tokens survive — the next authenticated call simply retries.
    expect(sessionStore[AUTH_KEY]).toMatchObject({ refreshToken: "r1" });
    expect(await persistedRefreshToken()).toBe("r1");
  });
});

describe("PagePocketClient 401 forces a real token refresh", () => {
  let fetchSpy: vi.SpiedFunction<typeof globalThis.fetch>;
  let refreshCalls: string[];
  let ingestAuth: string[];

  function seedValidSession() {
    sessionStore[AUTH_KEY] = {
      accessToken: "stale-access",
      refreshToken: "refresh-1",
      expiresAt: Math.floor(Date.now() / 1000) + 3600,
      user: { id: "user-1", email: "user@example.com" },
    };
  }

  function ingest(client: PagePocketClient) {
    return client.ingestPage({
      url: "https://example.com/",
      htmlContent: new Blob(["<html></html>"]),
    });
  }

  beforeEach(() => {
    fetchSpy = vi.spyOn(globalThis, "fetch");
    vi.clearAllMocks();
    Object.keys(sessionStore).forEach((k) => delete sessionStore[k]);
    Object.keys(localStore()).forEach((k) => delete localStore()[k]);
    refreshCalls = [];
    ingestAuth = [];
  });

  afterEach(() => {
    fetchSpy.mockRestore();
  });

  function mockServer(opts: { alwaysReject?: boolean } = {}) {
    fetchSpy.mockImplementation(
      async (url: string | URL | Request, init?: RequestInit) => {
        const urlStr = typeof url === "string" ? url : String(url);
        if (urlStr.includes("/auth/refresh")) {
          refreshCalls.push(JSON.parse(init?.body as string).refresh_token);
          return mockResponse(200, {
            access_token: "fresh-access",
            refresh_token: "refresh-2",
            expires_at: Math.floor(Date.now() / 1000) + 3600,
          });
        }
        if (urlStr.includes("/pages/ingest")) {
          const auth = new Headers(init?.headers).get("Authorization") ?? "";
          ingestAuth.push(auth);
          if (opts.alwaysReject || auth === "Bearer stale-access") {
            return mockResponse(401, { detail: "rejected" });
          }
          return mockResponse(200, { ok: true });
        }
        return mockResponse(404, {});
      },
    );
  }

  it("a 401 on a still-unexpired token refreshes for real and retries with the new token", async () => {
    seedValidSession();
    mockServer();
    const client = new PagePocketClient();

    await ingest(client);

    expect(refreshCalls).toEqual(["refresh-1"]);
    expect(ingestAuth).toEqual(["Bearer stale-access", "Bearer fresh-access"]);
    expect(sessionStore[AUTH_KEY]).toMatchObject({
      accessToken: "fresh-access",
    });
  });

  it("concurrent 401s share one forced refresh", async () => {
    seedValidSession();
    mockServer();
    const client = new PagePocketClient();

    await Promise.all([ingest(client), ingest(client), ingest(client)]);

    expect(refreshCalls).toEqual(["refresh-1"]);
    expect(ingestAuth.filter((a) => a === "Bearer fresh-access")).toHaveLength(
      3,
    );
  });

  it("a 401 whose token another context already replaced adopts it without a second refresh", async () => {
    seedValidSession();
    mockServer();
    const client = new PagePocketClient();
    // Warm the in-memory cache with the stale token...
    await client.getAccessToken();
    // ...then another context rotates the session behind our back.
    sessionStore[AUTH_KEY] = {
      accessToken: "other-context-access",
      refreshToken: "refresh-other",
      expiresAt: Math.floor(Date.now() / 1000) + 3600,
      user: { id: "user-1", email: "user@example.com" },
    };

    await ingest(client);

    expect(refreshCalls).toEqual([]);
    expect(ingestAuth.at(-1)).toBe("Bearer other-context-access");
  });

  it("a second 401 after the forced refresh clears auth and throws", async () => {
    seedValidSession();
    mockServer({ alwaysReject: true });
    const client = new PagePocketClient();

    await expect(ingest(client)).rejects.toBeInstanceOf(PagePocketAuthError);
    expect(refreshCalls).toEqual(["refresh-1"]);
    expect(sessionStore[AUTH_KEY]).toBeUndefined();
  });
});
