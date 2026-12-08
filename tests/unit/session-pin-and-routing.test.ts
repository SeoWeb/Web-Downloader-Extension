/**
 * Session pinning: one server session per download, and the panel follows
 * the session the background actually uses (false "service restarted" fix).
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// ---------------------------------------------------------------------------
// Controllable assembly poll — downloadWithFallback hangs until released
// (simulating a long silent merge with NO phase-change callbacks).
// ---------------------------------------------------------------------------

const registry = vi.hoisted(() => {
  const pending: Array<(value: any) => void> = [];
  return {
    pending,
    releaseAssembly: (value: any) => {
      for (const resolve of pending.splice(0)) resolve(value);
    },
  };
});

// ---------------------------------------------------------------------------
// Chrome additions — storage.session fake + keepalive port stub (setup.cjs
// provides storage.local only).
// ---------------------------------------------------------------------------

let sessionStore: Record<string, unknown>;

function installSessionStorage(): void {
  sessionStore = {};
  const session = {
    get: async (keys?: string | string[] | null) => {
      if (keys === null || keys === undefined) return { ...sessionStore };
      const wanted = typeof keys === "string" ? [keys] : keys;
      const out: Record<string, unknown> = {};
      for (const k of wanted) {
        if (k in sessionStore) out[k] = sessionStore[k];
      }
      return out;
    },
    set: async (objs: Record<string, unknown>) => {
      Object.assign(sessionStore, objs);
    },
    remove: async (keys: string | string[]) => {
      for (const k of typeof keys === "string" ? [keys] : keys) {
        delete sessionStore[k];
      }
    },
  };
  (globalThis as any).chrome = {
    ...((globalThis as any).chrome ?? {}),
    storage: { ...((globalThis as any).chrome?.storage ?? {}), session },
    runtime: {
      ...((globalThis as any).chrome?.runtime ?? {}),
      connect: () => ({
        onMessage: { addListener: () => {} },
        onDisconnect: { addListener: () => {} },
        postMessage: () => {},
        disconnect: () => {},
      }),
    },
  };
}

// ---------------------------------------------------------------------------
// Module mocks (mirrors download-liveness.test.ts's harness)
// ---------------------------------------------------------------------------

vi.mock("../../src/background/server-client", () => {
  const mocks: Record<string, vi.Mock> = {};
  for (const m of [
    "createSession",
    "uploadHtmlChunk",
    "scrapeComplete",
    "uploadResource",
    "uploadContent",
    "uploadPageContent",
    "uploadFilenameMap",
    "finalizeSession",
    "getSessionStatus",
    "checkHealth",
    "deleteSession",
  ]) {
    mocks[m] = vi.fn();
  }
  return {
    __esModule: true,
    serverClient: mocks,
    assertSecureBaseUrl: vi.fn(),
    ServerUnavailableError: class extends Error {
      constructor(msg: string) {
        super(msg);
        this.name = "ServerUnavailableError";
      }
    },
    AuthenticationError: class extends Error {
      constructor(msg: string) {
        super(msg);
        this.name = "AuthenticationError";
      }
    },
    AssemblyTimeoutError: class extends Error {
      constructor(msg: string) {
        super(msg);
        this.name = "AssemblyTimeoutError";
      }
    },
    HttpError: class extends Error {
      statusCode: number;
      constructor(message: string, statusCode: number) {
        super(message);
        this.name = "HttpError";
        this.statusCode = statusCode;
      }
    },
    upgradeInsecureServerUrl: vi.fn((url: string) => url),
  };
});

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
  setCurrentScraper: vi.fn(),
}));

vi.mock("../../src/background/download-core", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("../../src/background/download-core")>();
  return {
    ...actual,
    resumeServerDownload: vi.fn(),
  };
});

vi.mock("../../src/background/cleanupHandlers", () => ({
  cleanupAfterDownload: vi.fn(async () => {}),
}));
vi.mock("../../src/background/download-utils", () => ({
  performInitialCleanup: vi.fn(async () => {}),
}));
vi.mock("../../src/background/resources", () => ({
  getResources: vi.fn(() => ({
    images: [],
    css: [],
    js: [],
    links: [],
    documents: [],
    text: "",
  })),
}));
vi.mock("../../src/background/download-processors", () => ({
  processImages: vi.fn(async () => new Map()),
  processAssets: vi.fn(async () => new Map()),
  processDocuments: vi.fn(async () => new Map()),
  mergeFilenameMaps: vi.fn(
    (...maps: Array<Map<string, string> | undefined>) => {
      const merged = new Map<string, string>();
      for (const map of maps) {
        if (!map) continue;
        for (const [key, value] of map) merged.set(key, value);
      }
      return merged;
    },
  ),
}));
vi.mock("../../src/background/storage/server-storage-adapter", () => ({
  ServerStorageAdapter: class {
    setSessionId() {}
    getUploadQueue() {
      return {
        onProgress: null,
        onSessionFull: null,
        cancel: () => {},
        getResourceUrls: () => [],
        getResourceCount: () => 0,
        getProgress: () => ({
          totalCount: 0,
          completedCount: 0,
          failedCount: 0,
          bytesUploaded: 0,
          totalBytes: 0,
        }),
        waitForAll: async () => {},
        isSessionFull: () => false,
      };
    }
  },
}));
vi.mock("../../src/background/upload-queue", () => ({
  UploadQueue: class {},
}));

vi.mock("../../src/background/server-download", () => ({
  getServerDownloadHandler: vi.fn(() => ({
    downloadWithFallback: vi.fn(
      (
        _sessionId: string,
        _tabUrl: string,
        _singleFile: boolean,
        _fallback: unknown,
        _onStatus: unknown,
        _tabId: number | undefined,
        _saveAs: boolean,
        _signal: AbortSignal | undefined,
      ) =>
        new Promise<any>((resolve) => {
          // Hangs until the test releases it — a silent merge with zero
          // phase-change callbacks. (Plain resolve capture, no timers.)
          registry.pending.push(resolve);
        }),
    ),
  })),
  AssemblyFailedError: class extends Error {},
}));

vi.mock("../../src/background/download-checkpoint", () => ({
  readCheckpoint: vi.fn(async () => null),
  clearCheckpoint: vi.fn(async () => {}),
  writeCheckpoint: vi.fn(async () => {}),
  updateCheckpointPhase: vi.fn(),
  updateCheckpointResourceUrls: vi.fn(async () => {}),
  pauseCheckpoint: vi.fn(async () => {}),
  restoreCheckpointPhase: vi.fn(async () => {}),
}));

import { downloadResources } from "../../src/background/download-core";
import { serverClient } from "../../src/background/server-client";
import { getResources } from "../../src/background/resources";
import { markSessionNotLive } from "../../src/background/download-state";
import type { FilterOptions } from "../../src/types/filterTypes";

function serverDownloadOptions(
  overrides: Partial<FilterOptions> = {},
): FilterOptions {
  return {
    downloadHTML: true,
    downloadImages: false,
    downloadLinks: false,
    downloadAssets: false,
    downloadContentAsText: false,
    downloadDocuments: false,
    singleFile: false,
    ...overrides,
  } as FilterOptions;
}

const keysOf = (sendMessage: vi.Mock): string[] =>
  sendMessage.mock.calls.map((call) => (call[0] as { key: string }).key);

const assemblyPushes = (sendMessage: vi.Mock) =>
  sendMessage.mock.calls.filter(
    (call) => (call[0] as { key: string }).key === "status.assemblyProgress",
  );

const livenessRecord = () =>
  sessionStore["downloadLiveness:sess-hb"] as
    | { serverSessionId: string; heartbeatAt: number }
    | undefined;

import {
  messageWorker,
  getActiveServerSessionId,
} from "../../src/background/message";
import { messageActions } from "../../src/common/message";
import {
  classifyDownloadMessage,
  type DownloadIdentity,
} from "../../src/sidepanel/utils/downloadRouting";
import {
  collectWatchdogSessionIds,
  shouldDeclareInterruptedForAll,
  shouldResetWatchdog,
} from "../../src/sidepanel/utils/downloadWatchdog";

describe("background: create-session then download for the same tab", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    registry.pending.length = 0;
    installSessionStorage();
    vi.spyOn(console, "warn").mockImplementation(() => {});
    vi.mocked(serverClient.createSession).mockResolvedValue("sess-one");
    vi.mocked(serverClient.getSessionStatus).mockResolvedValue({
      status: "ready",
      download_url: "https://server.example.com/dl",
    } as any);
  });

  afterEach(() => {
    vi.useRealTimers();
    markSessionNotLive("sess-one");
  });

  it("calls createSession exactly once and announces the used session", async () => {
    const created = await messageWorker(
      messageActions.SERVER_CREATE_SESSION,
      { url: "https://fixture.test/page.html", tabId: 7002, setActive: true },
      vi.fn(),
    );
    expect(created).toEqual({ success: true, sessionId: "sess-one" });
    expect(getActiveServerSessionId(7002)).toBe("sess-one");

    const sendMessage = vi.fn();
    void downloadResources(
      "<html><body>page</body></html>",
      "https://fixture.test/page.html",
      serverDownloadOptions(),
      sendMessage,
      undefined,
      7002,
    );
    for (
      let i = 0;
      i < 50 && !keysOf(sendMessage).includes("status.assemblingServer");
      i++
    ) {
      await new Promise((r) => setTimeout(r, 5));
    }
    expect(serverClient.createSession).toHaveBeenCalledTimes(1);
    const pin = sendMessage.mock.calls.find(
      (c) => (c[0] as any).key === "status.serverSessionPinned",
    );
    expect((pin![0] as any).options.serverSessionId).toBe("sess-one");
    registry.releaseAssembly(undefined);
  });

  it("rejects a create-session without tabId (no orphan stored)", async () => {
    const res = await messageWorker(
      messageActions.SERVER_CREATE_SESSION,
      { url: "https://fixture.test/" },
      vi.fn(),
    );
    expect(res.success).toBe(false);
    expect(serverClient.createSession).not.toHaveBeenCalled();
  });
});

describe("routing: re-pin on session mismatch", () => {
  const pinned: DownloadIdentity = {
    originTabId: 9,
    serverSessionId: "orphan",
  };

  it("re-pins when the origin tab pushes another session and the pin is not live", () => {
    expect(
      classifyDownloadMessage(
        pinned,
        { tabId: 9, serverSessionId: "real" },
        "progress",
        { pinnedSessionLive: false },
      ),
    ).toBe("repin");
    expect(shouldResetWatchdog("repin")).toBe(true);
  });

  it("ignores stale pushes of an older (retired) download", () => {
    expect(
      classifyDownloadMessage(
        pinned,
        { tabId: 9, serverSessionId: "old" },
        "progress",
        { pinnedSessionLive: false, retiredSessionIds: new Set(["old"]) },
      ),
    ).toBe("ignore");
  });

  it("ignores a mismatch while the pinned session is live or from another tab", () => {
    expect(
      classifyDownloadMessage(
        pinned,
        { tabId: 9, serverSessionId: "real" },
        "progress",
        { pinnedSessionLive: true },
      ),
    ).toBe("ignore");
    expect(
      classifyDownloadMessage(
        pinned,
        { tabId: 3, serverSessionId: "real" },
        "progress",
        { pinnedSessionLive: false },
      ),
    ).toBe("ignore");
  });
});

describe("watchdog: probes every session of the tab", () => {
  it("collects pinned and pushed ids without duplicates", () => {
    expect(collectWatchdogSessionIds(["a", null, "b"], ["b", "c"])).toEqual([
      "a",
      "b",
      "c",
    ]);
  });

  it("declares only when every probed session is dead", () => {
    const dead = { live: false, heartbeatFresh: false };
    const live = { live: true, heartbeatFresh: false };
    expect(shouldDeclareInterruptedForAll([dead, dead])).toBe(true);
    expect(shouldDeclareInterruptedForAll([dead, live])).toBe(false);
    expect(
      shouldDeclareInterruptedForAll([
        dead,
        { live: false, heartbeatFresh: true },
      ]),
    ).toBe(false);
  });
});

describe("regression: >45 s assembly with correct ids", () => {
  const id: DownloadIdentity = { originTabId: 9, serverSessionId: "real" };

  it("heartbeat pushes keep applying/resetting the watchdog and the terminal applies", () => {
    for (const key of ["status.assemblyProgress"]) {
      void key;
      const d = classifyDownloadMessage(
        id,
        { tabId: 9, serverSessionId: "real" },
        "progress",
        { pinnedSessionLive: true },
      );
      expect(d).toBe("apply");
      expect(shouldResetWatchdog(d)).toBe(true);
    }
    expect(
      classifyDownloadMessage(
        id,
        { tabId: 9, serverSessionId: "real" },
        "terminal",
      ),
    ).toBe("terminal-apply");
  });
});
