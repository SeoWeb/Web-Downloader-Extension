/**
 * Store-level auth-initialization tests.
 *
 * Part 1 — single-flight initializeFromStorage (keep-signed-in
 * logout-on-restart, part a): SidePanel and PagePocketAnnouncement both
 * mount usePagePocket(), and every mount used to kick off its own
 * initializeFromStorage(). Two concurrent restores both reached
 * restorePersistedSession(), which (via the then-unmutexed refresh) sent
 * the SAME refresh token twice — the backend's reuse detection revoked the
 * whole token family and the second failure wiped the session. Concurrent
 * calls must share ONE in-flight init promise.
 *
 * Part 2 — extension-upgrade-cloud-mode-ux (D1 / tasks 1.2, 6.1–6.4):
 * - transient refresh/restore failures (network, timeout, 429, 5xx) set
 *   `authUnreachable` and keep `isAuthenticated` unknown; 400/401 do NOT;
 * - `retryAuthInit()` clears the flag and re-runs initialization;
 * - the in-flight init promise is exposed on the store (`authInitPromise`);
 * - the cloud toggle lives in chrome.storage.local (survives restarts),
 *   (no session→local migration: Chrome clears storage.session on update, so
 *   the default is derived from a persisted keep-signed-in record);
 * - logout must never clear the toggle (it is a preference, not auth).
 */

import { beforeEach, describe, expect, it, vi } from "vitest";

// ---------------------------------------------------------------------------
// Module mocks — HTTP contracts are covered in pagepocket-client.test.ts;
// here we control the outcomes directly (same pattern as the logout test).
// The REAL pagepocket-client module is partially kept: the genuine error
// classes and the genuine isTransientAuthError classifier must back the
// store, otherwise the transient/definitive tests below would only verify
// the mock's own copy of the classification.
// ---------------------------------------------------------------------------

const refreshTokenMock = vi.fn();
const logoutMock = vi.fn();

// (extension-auth-and-queue-reliability D1 / task 1.2) initializeFromStorage
// no longer calls the client's refresh/restore paths directly — it asks the
// service worker via the PAGEPOCKET_GET_ACCESS_TOKEN message. The client
// mocks above are kept ONLY to assert they are NOT called.
const sendMessageToBackgroundMock = vi.fn();

vi.mock("../../src/client/message", () => ({
  sendMessageToBackground: (...args: unknown[]) =>
    sendMessageToBackgroundMock(...args),
}));

// pagepocketStore now sends messages via client/message → common/chrome →
// background/message, which transitively loads background/jobs → download.ts;
// download.ts calls initializeDownloadListener() at module init, which needs
// chrome.downloads (not in the setup.cjs mock). Keep that graph out — same
// pattern as message-handler.test.ts.
vi.mock("../../src/background/jobs", () => ({
  scrollDownAndScrape: vi.fn(),
  startDownload: vi.fn(),
}));

vi.mock("../../src/background/pagepocket-client", async (importOriginal) => {
  const actual =
    await importOriginal<
      typeof import("../../src/background/pagepocket-client")
    >();
  return {
    // Real PagePocketAuthError / PagePocketUploadError / isTransientAuthError.
    ...actual,
    pagepocketClient: {
      refreshToken: (...args: unknown[]) => refreshTokenMock(...args),
      logout: (...args: unknown[]) => logoutMock(...args),
    },
  };
});

const clearCloudBindingMock = vi.fn();
const clearServerBindingMock = vi.fn();
const linkCloudAccountMock = vi.fn();
const restoreCloudBindingFromLocalMock = vi.fn();

vi.mock("../../src/background/cloud-binding", () => ({
  linkCloudAccount: (...args: unknown[]) => linkCloudAccountMock(...args),
  clearCloudBinding: (...args: unknown[]) => clearCloudBindingMock(...args),
  clearServerBinding: (...args: unknown[]) => clearServerBindingMock(...args),
  restoreCloudBindingFromLocal: (...args: unknown[]) =>
    restoreCloudBindingFromLocalMock(...args),
}));

// ---------------------------------------------------------------------------
// chrome.storage mock — setup.cjs provides storage.local (with an exposed
// _store); pagepocketStore also reads chrome.storage.session and registers
// an onChanged listener at module load.
// ---------------------------------------------------------------------------

const sessionStore: Record<string, unknown> = {};

function localStore(): Record<string, unknown> {
  return (globalThis.chrome?.storage?.local?._store ?? {}) as Record<
    string,
    unknown
  >;
}

if (typeof globalThis.chrome?.storage === "object") {
  (globalThis.chrome.storage as Record<string, unknown>).session = {
    get: async (keys: string | string[]) => {
      const keyArr = Array.isArray(keys) ? keys : [keys];
      const result: Record<string, unknown> = {};
      for (const k of keyArr) {
        if (sessionStore[k] !== undefined) result[k] = sessionStore[k];
      }
      return result;
    },
    set: async (items: Record<string, unknown>) => {
      Object.assign(sessionStore, items);
    },
    remove: async (keys: string | string[]) => {
      const keyArr = Array.isArray(keys) ? keys : [keys];
      for (const k of keyArr) delete sessionStore[k];
    },
  };
  (globalThis.chrome.storage as Record<string, unknown>).onChanged = {
    addListener: vi.fn(),
    removeListener: vi.fn(),
  };
}

const { usePagePocketStore } = await import("../../src/stores/pagepocketStore");

const { PagePocketUploadError, PagePocketAuthError, isTransientAuthError } =
  await import("../../src/background/pagepocket-client");

import { messageActions } from "../../src/common/message";
import {
  PAGEPOCKET_AUTH_PERSISTED_KEY,
  PAGEPOCKET_AUTH_STORAGE_KEY,
  PAGEPOCKET_CLOUD_ENABLED_KEY,
} from "../../src/types/authTypes";

/** A successful PAGEPOCKET_GET_ACCESS_TOKEN reply (worker → panel). */
function tokenReply(user: Record<string, unknown>) {
  return {
    accessToken: "fresh-access",
    expiresAt: Math.floor(Date.now() / 1000) + 3600,
    user,
  };
}

/** Reset store + both storage areas between scenarios. */
function resetStoreAndStorage(): void {
  usePagePocketStore.setState({
    cloudStorageEnabled: false,
    isAuthenticated: undefined,
    authUser: null,
    isAuthLoading: false,
    authUnreachable: false,
    authInitPromise: null,
  });
  Object.keys(sessionStore).forEach((k) => delete sessionStore[k]);
  const local = localStore();
  Object.keys(local).forEach((k) => delete local[k]);
}

describe("pagepocketStore.initializeFromStorage (single-flight)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetStoreAndStorage();
    restoreCloudBindingFromLocalMock.mockResolvedValue(undefined);
    clearCloudBindingMock.mockResolvedValue(undefined);
  });

  it("concurrent calls share one init promise — the restore effect runs once", async () => {
    // Hold the worker token request in flight so the second caller
    // arrives while the first is still pending.
    let releaseRestore: ((value: unknown) => void) | undefined;
    const restoreGate = new Promise((resolve) => {
      releaseRestore = resolve;
    });
    sendMessageToBackgroundMock.mockImplementation(() => restoreGate);

    const store = usePagePocketStore.getState();
    const p1 = store.initializeFromStorage();
    const p2 = store.initializeFromStorage();

    // Same shared promise — the second caller must not start a second
    // restore (that was the double-refresh race).
    expect(p2).toBe(p1);

    releaseRestore!(tokenReply({ id: "user-1", email: "user@example.com" }));
    await p1;

    expect(sendMessageToBackgroundMock).toHaveBeenCalledTimes(1);
    expect(usePagePocketStore.getState().isAuthenticated).toBe(true);
    expect(usePagePocketStore.getState().authUser).toMatchObject({
      id: "user-1",
    });
  });

  it("clears the guard on completion — a later mount initializes afresh", async () => {
    sendMessageToBackgroundMock.mockResolvedValue(
      tokenReply({ id: "user-2", email: "user2@example.com" }),
    );

    const first = usePagePocketStore.getState().initializeFromStorage();
    await first;

    const second = usePagePocketStore.getState().initializeFromStorage();
    expect(second).not.toBe(first);
    await second;

    expect(sendMessageToBackgroundMock).toHaveBeenCalledTimes(2);
  });

  it("the shared promise surfaces the restored user to both callers", async () => {
    let releaseRestore: ((value: unknown) => void) | undefined;
    const restoreGate = new Promise((resolve) => {
      releaseRestore = resolve;
    });
    sendMessageToBackgroundMock.mockImplementation(() => restoreGate);

    const p1 = usePagePocketStore.getState().initializeFromStorage();
    const p2 = usePagePocketStore.getState().initializeFromStorage();

    releaseRestore!(tokenReply({ id: "user-3", email: "user3@example.com" }));
    await Promise.all([p1, p2]);

    expect(sendMessageToBackgroundMock).toHaveBeenCalledTimes(1);
    expect(usePagePocketStore.getState().authUser).toMatchObject({
      id: "user-3",
    });
  });
});

// ---------------------------------------------------------------------------
// (extension-upgrade-cloud-mode-ux D1 / task 1.2) Transient classification,
// authUnreachable, retryAuthInit and the exposed init promise.
// ---------------------------------------------------------------------------

describe("pagepocketStore.initializeFromStorage (authUnreachable, D1)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetStoreAndStorage();
    restoreCloudBindingFromLocalMock.mockResolvedValue(undefined);
    clearCloudBindingMock.mockResolvedValue(undefined);
  });

  it("isTransientAuthError classifies network/timeout/429/5xx as transient and 400/401 as definitive", () => {
    // Client wrappers
    expect(
      isTransientAuthError(new PagePocketUploadError("Network error: offline")),
    ).toBe(true);
    expect(
      isTransientAuthError(new PagePocketUploadError("HTTP 500", 500)),
    ).toBe(true);
    expect(isTransientAuthError(new PagePocketUploadError("x", 429))).toBe(
      true,
    );
    expect(isTransientAuthError(new PagePocketUploadError("x", 503))).toBe(
      true,
    );
    // Definitive HTTP answers
    expect(isTransientAuthError(new PagePocketUploadError("x", 400))).toBe(
      false,
    );
    expect(isTransientAuthError(new PagePocketAuthError("x", 401))).toBe(false);
    expect(isTransientAuthError(new PagePocketAuthError("x", 400))).toBe(false);
    // Auth errors WITHOUT a status are definitive client-side outcomes
    expect(
      isTransientAuthError(new PagePocketAuthError("No refresh token")),
    ).toBe(false);
    // Timeouts / raw network failures
    expect(
      isTransientAuthError(new DOMException("timed out", "TimeoutError")),
    ).toBe(true);
    expect(isTransientAuthError(new TypeError("Failed to fetch"))).toBe(true);
    // Anything else is definitive — never presented as "unreachable"
    expect(isTransientAuthError(new Error("boom"))).toBe(false);
  });

  it("8.10a: an expired access token is refreshed via the message path — never a direct client refresh", async () => {
    // Session auth exists but the access token is expired → message path.
    sessionStore[PAGEPOCKET_AUTH_STORAGE_KEY] = {
      user: { id: "user-1", email: "u@x.io" },
      expiresAt: Math.floor(Date.now() / 1000) - 120, // expired
    };
    sendMessageToBackgroundMock.mockResolvedValue(
      tokenReply({ id: "user-1", email: "u@x.io" }),
    );

    await usePagePocketStore.getState().initializeFromStorage();

    const state = usePagePocketStore.getState();
    expect(sendMessageToBackgroundMock).toHaveBeenCalledWith(
      messageActions.PAGEPOCKET_GET_ACCESS_TOKEN,
      { forceRefresh: true },
    );
    // The panel NEVER drives the client's refresh/restore paths itself.
    expect(refreshTokenMock).not.toHaveBeenCalled();
    expect(state.isAuthenticated).toBe(true);
    expect(state.authUser).toMatchObject({ id: "user-1" });
    expect(state.authUnreachable).toBe(false);
  });

  it("a transient token error keeps the user out of the login form (authUnreachable, no sign-out)", async () => {
    sessionStore[PAGEPOCKET_AUTH_STORAGE_KEY] = {
      user: { id: "user-1", email: "u@x.io" },
      expiresAt: Math.floor(Date.now() / 1000) - 120, // expired
    };
    // The worker classified the refresh failure (network / 429 / 5xx) as
    // transient — the store keeps the state unknown + unreachable.
    sendMessageToBackgroundMock.mockResolvedValue({
      error: "transient",
      message: "offline",
    });

    await usePagePocketStore.getState().initializeFromStorage();

    const state = usePagePocketStore.getState();
    expect(state.authUnreachable).toBe(true);
    expect(state.isAuthenticated).toBeUndefined();
    expect(state.authInitPromise).toBeNull();
  });

  it("a 429-classified transient reply also sets authUnreachable", async () => {
    sessionStore[PAGEPOCKET_AUTH_STORAGE_KEY] = {
      user: { id: "user-1", email: "u@x.io" },
      expiresAt: Math.floor(Date.now() / 1000) - 120,
    };
    sendMessageToBackgroundMock.mockResolvedValue({
      error: "transient",
      message: "rate limited",
    });

    await usePagePocketStore.getState().initializeFromStorage();

    expect(usePagePocketStore.getState().authUnreachable).toBe(true);
    expect(usePagePocketStore.getState().isAuthenticated).toBeUndefined();
  });

  it("an auth-classified reply is definitive — no authUnreachable, plain sign-out", async () => {
    sessionStore[PAGEPOCKET_AUTH_STORAGE_KEY] = {
      user: { id: "user-1", email: "u@x.io" },
      expiresAt: Math.floor(Date.now() / 1000) - 120,
    };
    // 400/401 from /auth/refresh: the worker already cleared both storage
    // areas and reports the definitive verdict.
    sendMessageToBackgroundMock.mockResolvedValue({
      error: "auth",
      message: "Token refresh failed",
    });

    await usePagePocketStore.getState().initializeFromStorage();

    const state = usePagePocketStore.getState();
    expect(state.authUnreachable).toBe(false);
    expect(state.isAuthenticated).toBe(false);
    expect(state.authInitPromise).toBeNull();
  });

  it("a transient restore reply sets authUnreachable and keeps the persisted binding", async () => {
    // No session auth → keep-signed-in restore branch. The worker reports
    // a transient failure — the keep-signed-in slice stays on disk for
    // Retry, and the binding must NOT be dropped on a network blip.
    sendMessageToBackgroundMock.mockResolvedValue({
      error: "transient",
      message: "offline",
    });

    await usePagePocketStore.getState().initializeFromStorage();

    const state = usePagePocketStore.getState();
    expect(state.authUnreachable).toBe(true);
    expect(state.isAuthenticated).toBeUndefined();
    expect(clearCloudBindingMock).not.toHaveBeenCalled();
  });

  it("an auth-classified restore reply resolves to signed-out and drops the stale binding", async () => {
    sendMessageToBackgroundMock.mockResolvedValue({
      error: "auth",
      message: "No refresh token available",
    });

    await usePagePocketStore.getState().initializeFromStorage();

    const state = usePagePocketStore.getState();
    expect(state.authUnreachable).toBe(false);
    expect(state.isAuthenticated).toBe(false);
    // Definitive "nothing to restore" → the stale binding is dropped.
    expect(clearCloudBindingMock).toHaveBeenCalled();
  });

  it("a forbidden sender-guard reply is NOT a sign-out: unreachable, binding kept", async () => {
    sendMessageToBackgroundMock.mockResolvedValue({
      success: false,
      error: "forbidden",
    });

    await usePagePocketStore.getState().initializeFromStorage();

    const state = usePagePocketStore.getState();
    expect(state.authUnreachable).toBe(true);
    expect(state.isAuthenticated).toBeUndefined();
    expect(clearCloudBindingMock).not.toHaveBeenCalled();
  });

  it("8.10b: a rejected message call is treated as transient — the session is never destroyed by a channel hiccup", async () => {
    sendMessageToBackgroundMock.mockRejectedValue(
      new Error("Could not establish connection"),
    );

    await usePagePocketStore.getState().initializeFromStorage();

    const state = usePagePocketStore.getState();
    expect(state.authUnreachable).toBe(true);
    expect(state.isAuthenticated).toBeUndefined();
    expect(state.isAuthenticated).not.toBe(false);
  });

  it("retryAuthInit clears the flag and re-runs initialization", async () => {
    sendMessageToBackgroundMock.mockResolvedValue({
      error: "transient",
      message: "offline",
    });
    await usePagePocketStore.getState().initializeFromStorage();
    expect(usePagePocketStore.getState().authUnreachable).toBe(true);

    // The network came back — Retry restores the session.
    sendMessageToBackgroundMock.mockResolvedValue(
      tokenReply({ id: "user-9", email: "back@x.io" }),
    );
    await usePagePocketStore.getState().retryAuthInit();

    const state = usePagePocketStore.getState();
    expect(state.authUnreachable).toBe(false);
    expect(state.isAuthenticated).toBe(true);
    expect(state.authUser).toMatchObject({ id: "user-9" });
    expect(sendMessageToBackgroundMock).toHaveBeenCalledTimes(2);
  });

  it("exposes the in-flight init promise on the store and clears it when settled", async () => {
    let releaseRestore: ((value: unknown) => void) | undefined;
    const restoreGate = new Promise((resolve) => {
      releaseRestore = resolve;
    });
    sendMessageToBackgroundMock.mockImplementation(() => restoreGate);

    const p1 = usePagePocketStore.getState().initializeFromStorage();
    expect(usePagePocketStore.getState().authInitPromise).toBe(p1);

    releaseRestore!(tokenReply({ id: "user-4", email: "u4@x.io" }));
    await p1;

    expect(usePagePocketStore.getState().authInitPromise).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// (§6.1–§6.4) Cloud toggle persistence in chrome.storage.local
// ---------------------------------------------------------------------------

describe("pagepocketStore cloud toggle persistence (D5)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetStoreAndStorage();
    restoreCloudBindingFromLocalMock.mockResolvedValue(undefined);
    clearCloudBindingMock.mockResolvedValue(undefined);
  });

  it("6.4a: setCloudStorageEnabled(true) writes chrome.storage.local, not session", async () => {
    usePagePocketStore.getState().setCloudStorageEnabled(true);
    await Promise.resolve(); // let the fire-and-forget write settle

    expect(localStore()[PAGEPOCKET_CLOUD_ENABLED_KEY]).toBe(true);
    expect(sessionStore[PAGEPOCKET_CLOUD_ENABLED_KEY]).toBeUndefined();
    expect(usePagePocketStore.getState().cloudStorageEnabled).toBe(true);
  });

  it("6.4b: a browser restart (session cleared, local kept) restores toggle ON + authenticated", async () => {
    // Before the restart: toggle ON persisted on disk.
    localStore()[PAGEPOCKET_CLOUD_ENABLED_KEY] = true;
    // Browser restart: chrome.storage.session is wiped…
    Object.keys(sessionStore).forEach((k) => delete sessionStore[k]);
    // …but the keep-signed-in slice survives and restores successfully
    // (worker reports a fresh token via the message reply).
    sendMessageToBackgroundMock.mockResolvedValue(
      tokenReply({ id: "user-5", email: "keep@x.io" }),
    );

    await usePagePocketStore.getState().initializeFromStorage();

    const state = usePagePocketStore.getState();
    expect(state.cloudStorageEnabled).toBe(true);
    expect(state.isAuthenticated).toBe(true);
    // Cloud saving silently stopping after a restart was the bug (D5).
    expect(localStore()[PAGEPOCKET_CLOUD_ENABLED_KEY]).toBe(true);
  });

  it("6.4c: no stored preference + persisted keep-signed-in record defaults cloud ON and persists it", async () => {
    // Extension update: storage.session was wiped, the toggle key never
    // existed, but the user had chosen to stay signed in.
    localStore()[PAGEPOCKET_AUTH_PERSISTED_KEY] = {
      user: { id: "u1", email: "k@x.io" },
    };
    sendMessageToBackgroundMock.mockResolvedValue({
      error: "auth",
      message: "No refresh token available",
    });

    await usePagePocketStore.getState().initializeFromStorage();

    expect(usePagePocketStore.getState().cloudStorageEnabled).toBe(true);
    expect(localStore()[PAGEPOCKET_CLOUD_ENABLED_KEY]).toBe(true);
  });

  it("no stored preference and no keep-signed-in record defaults cloud OFF", async () => {
    sendMessageToBackgroundMock.mockResolvedValue({
      error: "auth",
      message: "No refresh token available",
    });

    await usePagePocketStore.getState().initializeFromStorage();

    expect(usePagePocketStore.getState().cloudStorageEnabled).toBe(false);
    expect(localStore()[PAGEPOCKET_CLOUD_ENABLED_KEY]).toBeUndefined();
  });

  it("an explicit stored OFF wins over a persisted keep-signed-in record", async () => {
    localStore()[PAGEPOCKET_CLOUD_ENABLED_KEY] = false;
    localStore()[PAGEPOCKET_AUTH_PERSISTED_KEY] = {
      user: { id: "u1", email: "k@x.io" },
    };
    sendMessageToBackgroundMock.mockResolvedValue({
      error: "auth",
      message: "No refresh token available",
    });

    await usePagePocketStore.getState().initializeFromStorage();

    expect(usePagePocketStore.getState().cloudStorageEnabled).toBe(false);
    expect(localStore()[PAGEPOCKET_CLOUD_ENABLED_KEY]).toBe(false);
  });

  it("6.3: logout does not clear the toggle (a preference, not auth state)", async () => {
    localStore()[PAGEPOCKET_CLOUD_ENABLED_KEY] = true;
    usePagePocketStore.setState({
      cloudStorageEnabled: true,
      isAuthenticated: true,
      authUser: { id: "user-6", email: "out@x.io" } as never,
    });
    logoutMock.mockResolvedValue(undefined);
    clearCloudBindingMock.mockResolvedValue(undefined);
    clearServerBindingMock.mockResolvedValue(undefined);

    await usePagePocketStore.getState().logout();

    expect(localStore()[PAGEPOCKET_CLOUD_ENABLED_KEY]).toBe(true);
    expect(usePagePocketStore.getState().cloudStorageEnabled).toBe(true);
    expect(usePagePocketStore.getState().isAuthenticated).toBe(false);
  });
});

// ---------------------------------------------------------------------------
// (extension-auth-and-queue-reliability D4 / task 3.1 / test task 8.10c)
// Undecryptable keep-signed-in record. The store init itself only sees the
// worker's message reply; the cleanup happens in the worker's restore flow,
// so this exercises the REAL client (the same class the service worker
// singleton uses) against this file's chrome.storage mocks.
// ---------------------------------------------------------------------------

// Restore through the production entry point (getAccessToken).
async function restore(client: { getAccessToken(): Promise<unknown> }) {
  try {
    return await client.getAccessToken();
  } catch {
    return null;
  }
}

describe("undecryptable keep-signed-in record is cleaned up once (D4)", () => {
  it("8.10c: unreadable record is removed once with a single warning; the next restore attempts nothing", async () => {
    const fetchSpy = vi
      .spyOn(globalThis, "fetch")
      .mockImplementation(async () => {
        throw new Error("no network allowed in this test");
      });
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
    try {
      // A record whose user field survives but whose token is unusable
      // (decrypt failed / malformed → no usable refresh token).
      localStore()[PAGEPOCKET_AUTH_PERSISTED_KEY] = {
        user: { id: "user-x", email: "x@x.io" },
      };

      const { PagePocketClient } =
        await import("../../src/background/pagepocket-client");
      const client = new PagePocketClient();

      // First restore: record found but unreadable → removed once,
      // single warning, treated as signed out.
      expect(await restore(client)).toBeNull();
      expect(localStore()[PAGEPOCKET_AUTH_PERSISTED_KEY]).toBeUndefined();
      expect(warnSpy).toHaveBeenCalledTimes(1);

      // Next init/restore: nothing persisted → no restore attempt at all
      // (no network, no second warning).
      expect(await restore(client)).toBeNull();
      expect(warnSpy).toHaveBeenCalledTimes(1);
      expect(fetchSpy).not.toHaveBeenCalled();
    } finally {
      fetchSpy.mockRestore();
      warnSpy.mockRestore();
    }
  });
});
