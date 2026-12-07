/**
 * Unit tests for the cloud binding orchestration (task 6.5 / design D4 —
 * harden-backend-security-and-ops).
 *
 * The HTTP contract of POST /api/v1/cloud/link is covered in
 * server-client.test.ts (linkCloudAccount); these tests cover the
 * orchestration: persistence of the binding state in chrome.storage.session,
 * the lazy ensure flow used by cloud-mode session creation, forced re-binding
 * after a 403 cloud_not_linked, and cleanup on logout / rejected tokens.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// ---------------------------------------------------------------------------
// Module mocks — the ServerClient HTTP contract is tested in
// server-client.test.ts; here we control its outcomes directly.
//
// (extension-auth-and-queue-reliability D1 / task 1.4) The REAL
// pagepocket-client module is used (no mock): linkCloudAccount's expired-
// token path must be proven to run through the client's single-flight
// refresh mutex, so the refresh network calls are observed via a fetch spy
// instead.
// ---------------------------------------------------------------------------

const linkCloudAccountMock = vi.fn();
const unbindCloudAccountMock = vi.fn();

vi.mock("../../src/background/server-client", () => ({
  serverClient: {
    linkCloudAccount: (...args: unknown[]) => linkCloudAccountMock(...args),
    unbindCloudAccount: (...args: unknown[]) => unbindCloudAccountMock(...args),
  },
  // pagepocket-client imports this at module load (the real server-client
  // module is replaced above).
  assertSecureBaseUrl: vi.fn(),
}));

// cloud-binding now imports client/message → common/chrome →
// background/message → jobs → download.ts, which calls
// initializeDownloadListener() at module init and needs chrome.downloads
// (not in the setup.cjs mock). Keep that graph out — same pattern as
// message-handler.test.ts / pagepocket-store-init.test.ts.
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

// ---------------------------------------------------------------------------
// chrome.storage.session mock (same pattern as server-client.test.ts —
// tests/setup.cjs only provides chrome.storage.local).
// ---------------------------------------------------------------------------

const sessionStore: Record<string, unknown> = {};

if (typeof globalThis.chrome?.storage === "object") {
  (globalThis.chrome.storage as Record<string, unknown>).session = {
    _store: sessionStore,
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
}

import {
  clearCloudBinding,
  clearServerBinding,
  ensureCloudBinding,
  getCloudBinding,
  linkCloudAccount,
} from "../../src/background/cloud-binding";
import { pagepocketClient } from "../../src/background/pagepocket-client";
import {
  PAGEPOCKET_AUTH_STORAGE_KEY,
  PAGEPOCKET_CLOUD_BINDING_KEY,
  type PagePocketAuthState,
} from "../../src/types/authTypes";

const AUTH_KEY = PAGEPOCKET_AUTH_STORAGE_KEY;
const BINDING_KEY = PAGEPOCKET_CLOUD_BINDING_KEY;

function mockResponse(status: number, body: unknown = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

/**
 * The link flow uses the pagepocketClient SINGLETON; its in-memory auth
 * state must be reset between tests (storage alone is not enough — a
 * previous test's rotation would otherwise be served from memory).
 */
function resetClientMemory(): void {
  (pagepocketClient as unknown as { authState: unknown }).authState = null;
}

function seedAuth(
  overrides: Partial<PagePocketAuthState> = {},
): PagePocketAuthState {
  const auth: PagePocketAuthState = {
    accessToken: "pp-access-token",
    refreshToken: "pp-refresh-token",
    expiresAt: Math.floor(Date.now() / 1000) + 3600,
    user: { id: "pp-user-1", email: "u@x.io", name: "U" },
    ...overrides,
  };
  sessionStore[AUTH_KEY] = auth;
  return auth;
}

describe("cloud binding (6.5 / D4)", () => {
  let fetchSpy: vi.SpiedFunction<typeof globalThis.fetch>;

  beforeEach(() => {
    fetchSpy = vi.spyOn(globalThis, "fetch");
    fetchSpy.mockImplementation(async () => mockResponse(404, {}));
    Object.keys(sessionStore).forEach((k) => delete sessionStore[k]);
    linkCloudAccountMock.mockReset();
    unbindCloudAccountMock.mockReset();
    resetClientMemory();
  });

  afterEach(() => {
    fetchSpy.mockRestore();
  });

  describe("linkCloudAccount", () => {
    it("links with the supplied token and persists the bound state", async () => {
      seedAuth();
      linkCloudAccountMock.mockResolvedValue({
        outcome: "bound",
        pagepocketUserId: "pp-user-1",
        plan: "pro",
      });

      const { outcome, binding } = await linkCloudAccount("fresh-token");

      expect(outcome).toBe("bound");
      expect(linkCloudAccountMock).toHaveBeenCalledWith("fresh-token");
      expect(binding).toEqual({
        status: "bound",
        pagepocketUserId: "pp-user-1",
        plan: "pro",
        linkedAt: expect.any(Number),
      });
      // Persisted for the cloud-mode credential resolution
      expect(sessionStore[BINDING_KEY]).toEqual(binding);
    });

    it("falls back to the stored auth token when none is supplied", async () => {
      seedAuth();
      linkCloudAccountMock.mockResolvedValue({
        outcome: "bound",
        pagepocketUserId: "pp-user-1",
        plan: null,
      });

      await linkCloudAccount();

      expect(linkCloudAccountMock).toHaveBeenCalledWith("pp-access-token");
    });

    it("1.4: refreshes an expired access token through the single-flight mutex before linking", async () => {
      seedAuth({ expiresAt: Math.floor(Date.now() / 1000) - 60 });
      const refreshBodies: string[] = [];
      fetchSpy.mockImplementation(
        async (url: string | URL | Request, init?: RequestInit) => {
          const urlStr = typeof url === "string" ? url.toString() : String(url);
          if (urlStr.includes("/auth/refresh")) {
            refreshBodies.push(JSON.parse(init?.body as string).refresh_token);
            return mockResponse(200, {
              access_token: "refreshed-token",
              refresh_token: "rotated-refresh",
              expires_at: Math.floor(Date.now() / 1000) + 3600,
            });
          }
          return mockResponse(404, {});
        },
      );
      linkCloudAccountMock.mockResolvedValue({
        outcome: "bound",
        pagepocketUserId: "pp-user-1",
        plan: "free",
      });

      const { outcome } = await linkCloudAccount();

      expect(outcome).toBe("bound");
      // The stored refresh token was presented exactly once — through the
      // client's single-flight mutex (never a bare refreshToken() call).
      expect(refreshBodies).toEqual(["pp-refresh-token"]);
      expect(linkCloudAccountMock).toHaveBeenCalledWith("refreshed-token");
    });

    it("8.11: concurrent link calls with an expired token share ONE refresh through the mutex", async () => {
      seedAuth({ expiresAt: Math.floor(Date.now() / 1000) - 60 });
      const refreshBodies: string[] = [];
      fetchSpy.mockImplementation(
        async (url: string | URL | Request, init?: RequestInit) => {
          const urlStr = typeof url === "string" ? url.toString() : String(url);
          if (urlStr.includes("/auth/refresh")) {
            refreshBodies.push(JSON.parse(init?.body as string).refresh_token);
            if (refreshBodies.length > 1) {
              // Reuse detection would revoke the whole family.
              return mockResponse(401, { detail: "Token reused or revoked" });
            }
            return mockResponse(200, {
              access_token: "refreshed-token",
              refresh_token: "rotated-refresh",
              expires_at: Math.floor(Date.now() / 1000) + 3600,
            });
          }
          return mockResponse(404, {});
        },
      );
      linkCloudAccountMock.mockResolvedValue({
        outcome: "bound",
        pagepocketUserId: "pp-user-1",
        plan: "free",
      });

      const [a, b] = await Promise.all([
        linkCloudAccount(),
        linkCloudAccount(),
      ]);

      // Both links succeeded with the SAME refreshed token, and exactly
      // ONE refresh request hit the wire — the second caller joined the
      // in-flight mutex (or adopted the rotated token via the in-lock
      // re-read) instead of presenting the spent token.
      expect(a.outcome).toBe("bound");
      expect(b.outcome).toBe("bound");
      expect(refreshBodies).toEqual(["pp-refresh-token"]);
      expect(linkCloudAccountMock).toHaveBeenCalledWith("refreshed-token");
    });

    it("1.4b: a failed refresh through the mutex reports invalid_token and clears the binding", async () => {
      seedAuth({ expiresAt: Math.floor(Date.now() / 1000) - 60 });
      sessionStore[BINDING_KEY] = {
        status: "bound",
        pagepocketUserId: "pp-old",
        plan: "free",
        linkedAt: 1,
      };
      fetchSpy.mockImplementation(async (url: string | URL | Request) => {
        const urlStr = typeof url === "string" ? url.toString() : String(url);
        if (urlStr.includes("/auth/refresh")) {
          return mockResponse(401, { detail: "Token reused or revoked" });
        }
        return mockResponse(404, {});
      });

      const { outcome, binding } = await linkCloudAccount();

      expect(outcome).toBe("invalid_token");
      expect(binding).toBeNull();
      expect(sessionStore[BINDING_KEY]).toBeUndefined();
    });

    it("persists the unsupported state for older servers (404/501/503)", async () => {
      seedAuth();
      linkCloudAccountMock.mockResolvedValue({ outcome: "unsupported" });

      const { outcome, binding } = await linkCloudAccount();

      expect(outcome).toBe("unsupported");
      expect(binding).toEqual({ status: "unsupported" });
      expect(sessionStore[BINDING_KEY]).toEqual({ status: "unsupported" });
    });

    it("clears a stale binding when the token is rejected", async () => {
      seedAuth();
      sessionStore[BINDING_KEY] = {
        status: "bound",
        pagepocketUserId: "pp-old",
        plan: "free",
        linkedAt: 1,
      };
      linkCloudAccountMock.mockResolvedValue({ outcome: "invalid_token" });

      const { outcome, binding } = await linkCloudAccount();

      expect(outcome).toBe("invalid_token");
      expect(binding).toBeNull();
      expect(sessionStore[BINDING_KEY]).toBeUndefined();
    });

    it("leaves existing state untouched on transient failure", async () => {
      seedAuth();
      const existing = {
        status: "bound",
        pagepocketUserId: "pp-user-1",
        plan: "pro",
        linkedAt: 42,
      };
      sessionStore[BINDING_KEY] = existing;
      linkCloudAccountMock.mockResolvedValue({ outcome: "failed" });

      const { outcome, binding } = await linkCloudAccount();

      expect(outcome).toBe("failed");
      expect(binding).toEqual(existing);
      expect(sessionStore[BINDING_KEY]).toEqual(existing);
    });

    it("returns failed without calling the client when no auth exists", async () => {
      const { outcome, binding } = await linkCloudAccount();

      expect(outcome).toBe("failed");
      expect(binding).toBeNull();
      expect(linkCloudAccountMock).not.toHaveBeenCalled();
    });
  });

  describe("ensureCloudBinding (lazy path for session creation)", () => {
    it("returns the existing binding without a server call", async () => {
      const bound = {
        status: "bound",
        pagepocketUserId: "pp-user-1",
        plan: "pro",
        linkedAt: 1,
      };
      sessionStore[BINDING_KEY] = bound;

      const result = await ensureCloudBinding();

      expect(result).toEqual(bound);
      expect(linkCloudAccountMock).not.toHaveBeenCalled();
    });

    it("attempts the link flow when no binding state exists yet", async () => {
      seedAuth();
      linkCloudAccountMock.mockResolvedValue({
        outcome: "bound",
        pagepocketUserId: "pp-user-1",
        plan: "pro",
      });

      const result = await ensureCloudBinding();

      expect(linkCloudAccountMock).toHaveBeenCalledTimes(1);
      expect(result).toEqual({
        status: "bound",
        pagepocketUserId: "pp-user-1",
        plan: "pro",
        linkedAt: expect.any(Number),
      });
    });

    it("short-circuits to null on unsupported servers (legacy raw-id fallback)", async () => {
      sessionStore[BINDING_KEY] = { status: "unsupported" };

      const result = await ensureCloudBinding();

      expect(result).toBeNull();
      expect(linkCloudAccountMock).not.toHaveBeenCalled();
    });

    it("returns null when the lazy link fails", async () => {
      seedAuth();
      linkCloudAccountMock.mockResolvedValue({ outcome: "failed" });

      const result = await ensureCloudBinding();

      expect(result).toBeNull();
    });

    it("force re-checks an unsupported server (403 cloud_not_linked retry)", async () => {
      seedAuth();
      sessionStore[BINDING_KEY] = { status: "unsupported" };
      linkCloudAccountMock.mockResolvedValue({
        outcome: "bound",
        pagepocketUserId: "pp-user-9",
        plan: "pro",
      });

      const result = await ensureCloudBinding({ force: true });

      expect(linkCloudAccountMock).toHaveBeenCalledTimes(1);
      expect(result).toEqual({
        status: "bound",
        pagepocketUserId: "pp-user-9",
        plan: "pro",
        linkedAt: expect.any(Number),
      });
    });

    it("force re-binds a bound-but-lost server-side identity (fresh registration)", async () => {
      seedAuth();
      sessionStore[BINDING_KEY] = {
        status: "bound",
        pagepocketUserId: "pp-user-1",
        plan: "pro",
        linkedAt: 1,
      };
      linkCloudAccountMock.mockResolvedValue({
        outcome: "bound",
        pagepocketUserId: "pp-user-1",
        plan: "pro",
      });

      const result = await ensureCloudBinding({ force: true });

      expect(linkCloudAccountMock).toHaveBeenCalledTimes(1);
      expect(result?.status).toBe("bound");
    });
  });

  describe("clearCloudBinding (logout)", () => {
    it("removes the persisted binding", async () => {
      sessionStore[BINDING_KEY] = {
        status: "bound",
        pagepocketUserId: "pp-user-1",
        plan: "pro",
        linkedAt: 1,
      };
      expect(await getCloudBinding()).not.toBeNull();

      await clearCloudBinding();

      expect(await getCloudBinding()).toBeNull();
      expect(sessionStore[BINDING_KEY]).toBeUndefined();
    });
  });

  // -----------------------------------------------------------------------
  // clearServerBinding (close-cloud-lifecycle-gaps D1 / task 3.1) —
  // server-side unbind on logout; failures are logged and swallowed.
  // -----------------------------------------------------------------------
  describe("clearServerBinding (server unbind on logout)", () => {
    function seedBoundBinding() {
      sessionStore[BINDING_KEY] = {
        status: "bound",
        pagepocketUserId: "pp-user-1",
        plan: "pro",
        linkedAt: 1,
      };
    }

    it("clears the stored binding state after a successful unbind", async () => {
      seedBoundBinding();
      unbindCloudAccountMock.mockResolvedValue(true);

      await clearServerBinding();

      expect(unbindCloudAccountMock).toHaveBeenCalledTimes(1);
      expect(sessionStore[BINDING_KEY]).toBeUndefined();
      expect(await getCloudBinding()).toBeNull();
    });

    it("keeps the binding state when the unbind failed (server down)", async () => {
      seedBoundBinding();
      unbindCloudAccountMock.mockResolvedValue(false);

      await expect(clearServerBinding()).resolves.toBeUndefined();

      expect(sessionStore[BINDING_KEY]).toEqual({
        status: "bound",
        pagepocketUserId: "pp-user-1",
        plan: "pro",
        linkedAt: 1,
      });
    });

    it("swallows client errors — the function never throws", async () => {
      seedBoundBinding();
      unbindCloudAccountMock.mockRejectedValue(new Error("Network down"));

      await expect(clearServerBinding()).resolves.toBeUndefined();

      // Nothing was cleared — removal happens only on success.
      expect(sessionStore[BINDING_KEY]).toBeDefined();
    });
  });
});
