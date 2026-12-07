/**
 * Tests for the upgrade cleanup (extension-upgrade-cloud-mode-ux D6 /
 * tasks 7.1–7.3 + 7.5).
 *
 * Verifies:
 * - On `reason === "update"`, `indexedDB.deleteDatabase` is called for
 *   EXACTLY the two legacy names (`WebsiteDownloaderDB`,
 *   `StreamingDownloadsDB`) — never for `pagepocket-token-vault`.
 * - On `reason === "install"`, nothing runs (the welcome tab still opens —
 *   that path is untouched).
 * - A failing or blocked deletion never throws; it is reported via
 *   `pendingDeletions` and retried on the next `onStartup` (retry flag).
 * - The stored `downloadLinks` flag is normalized to false, and
 *   `legacy_download_links_notice` is set only when the user had NOT
 *   already enabled full scraping.
 */

import { describe, it, expect, vi, beforeEach } from "vitest";

// ---------------------------------------------------------------------------
// Chrome + indexedDB mocks — must exist BEFORE background.js is imported.
// A tiny backing store powers chrome.storage.local so assertions can read
// what the helper wrote.
// ---------------------------------------------------------------------------

const registry = vi.hoisted(() => {
  const store: Record<string, unknown> = {};
  const mocks = {
    deleteDatabase: vi.fn(),
    storageLocalGet: vi.fn(),
    storageLocalSet: vi.fn(),
    storageLocalRemove: vi.fn(),
    tabsCreate: vi.fn(),
    runtimeOnInstalled: { addListener: vi.fn() },
    runtimeOnStartup: { addListener: vi.fn() },
    runtimeOnConnect: { addListener: vi.fn() },
    actionOnClicked: { addListener: vi.fn() },
  };

  const readKeys = (keys: string | string[]) => {
    const keyArr = Array.isArray(keys) ? keys : [keys];
    const result: Record<string, unknown> = {};
    for (const k of keyArr) {
      if (store[k] !== undefined) {
        result[k] = store[k];
      }
    }
    return result;
  };

  // Implementations survive vi.clearAllMocks (only call history is cleared),
  // so they can be installed once here.
  mocks.storageLocalGet.mockImplementation(async (keys: string | string[]) =>
    readKeys(keys),
  );
  mocks.storageLocalSet.mockImplementation(
    async (items: Record<string, unknown>) => {
      Object.assign(store, items);
    },
  );
  mocks.storageLocalRemove.mockImplementation(
    async (keys: string | string[]) => {
      const keyArr = Array.isArray(keys) ? keys : [keys];
      for (const k of keyArr) {
        delete store[k];
      }
    },
  );

  const g = globalThis as Record<string, any>;
  g.indexedDB = { deleteDatabase: mocks.deleteDatabase };
  g.chrome = {
    storage: {
      local: {
        get: mocks.storageLocalGet,
        set: mocks.storageLocalSet,
        remove: mocks.storageLocalRemove,
      },
    },
    runtime: {
      id: "test-extension-id",
      getURL: (path: string) => `chrome-extension://test-extension-id/${path}`,
      onInstalled: mocks.runtimeOnInstalled,
      onStartup: mocks.runtimeOnStartup,
      onConnect: mocks.runtimeOnConnect,
    },
    action: { onClicked: mocks.actionOnClicked },
    tabs: { create: mocks.tabsCreate },
    sidePanel: { setOptions: vi.fn(), open: vi.fn() },
  };

  return { ...mocks, store };
});
// ---------------------------------------------------------------------------
// Module mocks — background.js pulls in the whole message graph; keep it
// out (stable instances across vi.resetModules, like cleanup-warm-restart).
// ---------------------------------------------------------------------------

vi.mock("../../src/common/chrome", () => ({
  listenMessage: vi.fn(),
}));

vi.mock("../../src/i18n/config-background", () => ({}));

vi.mock("../../src/background/message", () => ({
  messageWorker: vi.fn(),
  sendMessageToPanel: vi.fn(),
}));

vi.mock("../../src/background/download-checkpoint", () => ({
  readCheckpoint: vi.fn().mockResolvedValue(null),
}));

vi.mock("../../src/common/message", () => ({
  messageActions: { DOWNLOAD_INTERRUPTED: "download-interrupted" },
}));

// ---------------------------------------------------------------------------

import {
  cleanupLegacyLocalData,
  runLegacyUpdateCleanup,
  retryLegacyCleanupIfPending,
  LEGACY_CLEANUP_RETRY_KEY,
  LEGACY_DOWNLOAD_LINKS_NOTICE_KEY,
} from "../../src/background/legacy-cleanup";
import { FILTER_OPTIONS_STORAGE_KEY } from "../../src/types/filterTypes";

type RequestOutcome = "success" | "error" | "blocked";

/**
 * Build an IDBOpenDBRequest-like object whose events fire asynchronously,
 * mirroring a real browser: `blocked` may still reach `onsuccess` later.
 */
function fakeDeleteRequest(outcome: RequestOutcome) {
  const request: Record<string, any> = {};
  queueMicrotask(() => {
    if (outcome === "success") {
      request.onsuccess?.();
    } else if (outcome === "error") {
      request.error = new Error("IDB wipe failed");
      request.onerror?.();
    } else {
      request.onblocked?.();
      // Like a real browser, the delete may still complete once the
      // blocking connections close.
      setTimeout(() => request.onsuccess?.(), 0);
    }
  });
  return request;
}

function setDeleteOutcome(name: string, outcome: RequestOutcome) {
  registry.deleteDatabase.mockImplementation((dbName: string) => {
    if (dbName === name) return fakeDeleteRequest(outcome);
    return fakeDeleteRequest("success");
  });
}

/** Let fire-and-forget work settle before negative assertions. */
async function settle(): Promise<void> {
  await new Promise((resolve) => setTimeout(resolve, 25));
}

/** Simulate a NEW service-worker instance loading background.js. */
async function freshBackground(): Promise<void> {
  vi.resetModules();
  await import("../../background.js");
}

function installedListeners(): Array<(details: { reason: string }) => void> {
  const calls = registry.runtimeOnInstalled.addListener.mock.calls;
  return calls.map(([listener]) => listener);
}

function startupListeners(): Array<() => void> {
  const calls = registry.runtimeOnStartup.addListener.mock.calls;
  return calls.map(([listener]) => listener);
}

async function dispatchInstalled(reason: string): Promise<void> {
  for (const listener of installedListeners()) {
    await listener({ reason });
  }
}

describe("cleanupLegacyLocalData (helper)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    for (const key of Object.keys(registry.store)) {
      delete registry.store[key];
    }
    registry.deleteDatabase.mockImplementation(() =>
      fakeDeleteRequest("success"),
    );
  });

  it("deletes exactly the two legacy databases (allowlist, never the token vault)", async () => {
    registry.store[FILTER_OPTIONS_STORAGE_KEY] = {
      downloadHTML: true,
      downloadLinks: true,
      downloadLinksFullScraping: false,
    };

    const result = await cleanupLegacyLocalData();

    expect(registry.deleteDatabase).toHaveBeenCalledTimes(2);
    expect(registry.deleteDatabase.mock.calls.map(([n]) => n).sort()).toEqual([
      "StreamingDownloadsDB",
      "WebsiteDownloaderDB",
    ]);
    expect(registry.deleteDatabase).not.toHaveBeenCalledWith(
      "pagepocket-token-vault",
    );
    expect(result.pendingDeletions).toEqual([]);
  });

  it("a failing delete does not throw — the other deletion still runs and the name is reported", async () => {
    setDeleteOutcome("WebsiteDownloaderDB", "error");

    const result = await cleanupLegacyLocalData();

    expect(result.pendingDeletions).toEqual(["WebsiteDownloaderDB"]);
    expect(registry.deleteDatabase).toHaveBeenCalledTimes(2);
    expect(registry.deleteDatabase).toHaveBeenCalledWith(
      "StreamingDownloadsDB",
    );
  });

  it("a blocked delete is logged and reported without throwing", async () => {
    setDeleteOutcome("StreamingDownloadsDB", "blocked");

    const result = await cleanupLegacyLocalData();

    expect(result.pendingDeletions).toEqual(["StreamingDownloadsDB"]);
    expect(registry.deleteDatabase).toHaveBeenCalledTimes(2);
  });

  it("normalizes downloadLinks to false and sets the notice when full scraping was off", async () => {
    registry.store[FILTER_OPTIONS_STORAGE_KEY] = {
      downloadHTML: true,
      downloadImages: true,
      downloadLinks: true,
      downloadAssets: true,
      downloadDocuments: false,
      singleFile: false,
      downloadLinksFullScraping: false,
      linkedPagesMaxCount: 100,
    };

    await cleanupLegacyLocalData();

    expect(registry.store[FILTER_OPTIONS_STORAGE_KEY]).toEqual({
      downloadHTML: true,
      downloadImages: true,
      downloadLinks: false,
      downloadAssets: true,
      downloadDocuments: false,
      singleFile: false,
      downloadLinksFullScraping: false,
      linkedPagesMaxCount: 100,
    });
    expect(registry.store[LEGACY_DOWNLOAD_LINKS_NOTICE_KEY]).toBe(true);
  });

  it("normalizes downloadLinks but sets NO notice when full scraping was already on", async () => {
    registry.store[FILTER_OPTIONS_STORAGE_KEY] = {
      downloadLinks: true,
      downloadLinksFullScraping: true,
    };

    await cleanupLegacyLocalData();

    expect(registry.store[FILTER_OPTIONS_STORAGE_KEY]).toEqual({
      downloadLinks: false,
      downloadLinksFullScraping: true,
    });
    expect(registry.store[LEGACY_DOWNLOAD_LINKS_NOTICE_KEY]).toBeUndefined();
  });

  it("writes nothing when downloadLinks is already false (idempotent)", async () => {
    registry.store[FILTER_OPTIONS_STORAGE_KEY] = {
      downloadLinks: false,
      downloadLinksFullScraping: false,
    };

    await cleanupLegacyLocalData();

    expect(registry.store[FILTER_OPTIONS_STORAGE_KEY]).toEqual({
      downloadLinks: false,
      downloadLinksFullScraping: false,
    });
    expect(registry.store[LEGACY_DOWNLOAD_LINKS_NOTICE_KEY]).toBeUndefined();
  });

  it("no stored filter options — no normalization write", async () => {
    await cleanupLegacyLocalData();

    expect(registry.store).toEqual({});
  });

  it("a storage failure during normalization never throws out of the pass", async () => {
    // Seed a normalization write so the once-rejection is actually consumed.
    registry.store[FILTER_OPTIONS_STORAGE_KEY] = { downloadLinks: true };
    registry.storageLocalSet.mockRejectedValueOnce(
      new Error("storage unavailable"),
    );

    await expect(cleanupLegacyLocalData()).resolves.toEqual({
      pendingDeletions: [],
    });
    // The failed write left the stale value untouched.
    expect(registry.store[FILTER_OPTIONS_STORAGE_KEY]).toEqual({
      downloadLinks: true,
    });
  });
});

describe("retry-flag wiring (runLegacyUpdateCleanup / retryLegacyCleanupIfPending)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    for (const key of Object.keys(registry.store)) {
      delete registry.store[key];
    }
    registry.deleteDatabase.mockImplementation(() =>
      fakeDeleteRequest("success"),
    );
  });

  it("sets the retry flag when a deletion was blocked", async () => {
    setDeleteOutcome("WebsiteDownloaderDB", "blocked");

    await runLegacyUpdateCleanup();

    expect(registry.store[LEGACY_CLEANUP_RETRY_KEY]).toBe(true);
  });

  it("clears the retry flag when all deletions succeed", async () => {
    registry.store[LEGACY_CLEANUP_RETRY_KEY] = true;

    await runLegacyUpdateCleanup();

    expect(registry.store[LEGACY_CLEANUP_RETRY_KEY]).toBeUndefined();
  });

  it("does not run the cleanup on startup unless the retry flag is set", async () => {
    await retryLegacyCleanupIfPending();

    expect(registry.deleteDatabase).not.toHaveBeenCalled();
  });

  it("re-runs the cleanup on startup after a pending pass and clears the flag once done", async () => {
    registry.store[LEGACY_CLEANUP_RETRY_KEY] = true;

    await retryLegacyCleanupIfPending();

    expect(registry.deleteDatabase).toHaveBeenCalledTimes(2);
    expect(registry.store[LEGACY_CLEANUP_RETRY_KEY]).toBeUndefined();
  });
});

describe("background.js wiring", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    for (const key of Object.keys(registry.store)) {
      delete registry.store[key];
    }
    registry.deleteDatabase.mockImplementation(() =>
      fakeDeleteRequest("success"),
    );
  });

  it("on update: deletes exactly the two legacy databases, opens no tab", async () => {
    await freshBackground();
    expect(installedListeners().length).toBeGreaterThan(0);

    await dispatchInstalled("update");

    await vi.waitFor(() => {
      expect(registry.deleteDatabase).toHaveBeenCalledTimes(2);
    });
    // Let the fire-and-forget pass finish persisting its outcome.
    await settle();
    expect(registry.deleteDatabase.mock.calls.map(([n]) => n).sort()).toEqual([
      "StreamingDownloadsDB",
      "WebsiteDownloaderDB",
    ]);
    expect(registry.deleteDatabase).not.toHaveBeenCalledWith(
      "pagepocket-token-vault",
    );
    // No tab is opened on update (D4 / task 4.3).
    expect(registry.tabsCreate).not.toHaveBeenCalled();
    // All deletions succeeded → no retry flag.
    expect(registry.store[LEGACY_CLEANUP_RETRY_KEY]).toBeUndefined();
  });

  it("on install: nothing runs (welcome tab still opens)", async () => {
    await freshBackground();

    await dispatchInstalled("install");
    await settle();

    expect(registry.deleteDatabase).not.toHaveBeenCalled();
    expect(registry.store[LEGACY_DOWNLOAD_LINKS_NOTICE_KEY]).toBeUndefined();
    expect(registry.store[LEGACY_CLEANUP_RETRY_KEY]).toBeUndefined();
    // The pre-existing install behavior is untouched.
    expect(registry.tabsCreate).toHaveBeenCalledTimes(1);
    expect(registry.tabsCreate).toHaveBeenCalledWith(
      expect.objectContaining({
        url: expect.stringContaining("welcome.html"),
      }),
    );
  });

  it("on update with a blocked deletion: the retry flag is persisted", async () => {
    await freshBackground();
    setDeleteOutcome("WebsiteDownloaderDB", "blocked");

    await dispatchInstalled("update");

    await vi.waitFor(() => {
      expect(registry.store[LEGACY_CLEANUP_RETRY_KEY]).toBe(true);
    });
  });

  it("onStartup: a pending pass from the previous run is retried", async () => {
    await freshBackground();
    registry.store[LEGACY_CLEANUP_RETRY_KEY] = true;

    for (const listener of startupListeners()) {
      await listener();
    }

    await vi.waitFor(() => {
      // The pass finished and cleared the flag now that all deletions
      // succeeded.
      expect(registry.store[LEGACY_CLEANUP_RETRY_KEY]).toBeUndefined();
    });
    expect(registry.deleteDatabase).toHaveBeenCalledTimes(2);
  });

  it("onStartup: no retry flag — the cleanup does not run", async () => {
    await freshBackground();

    for (const listener of startupListeners()) {
      await listener();
    }
    await settle();

    expect(registry.deleteDatabase).not.toHaveBeenCalled();
  });
});
