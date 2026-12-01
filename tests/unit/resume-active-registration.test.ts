/**
 * Regression tests for the resumed / parked download flows (correctness
 * round):
 *
 * 1. resumeServerDownload, resumeFromParkedScrape and finalizeParkedDownload
 *    register their tab as an ACTIVE download for the whole run (and
 *    unregister it afterwards). Before the fix they never did, so
 *    `isAnyDownloadInProgress()` / `isOtherDownloadActive()` were false for
 *    them — a peer download finishing ran the GLOBAL request-queue clear /
 *    memory forceCleanup and wiped the resume's fetches, and a concurrent
 *    START_DOWNLOAD on the same tab was accepted.
 * 6. A Stop during finalize-from-park (AbortError) is reported as
 *    status.cancelled, never as a failure.
 * 8. The resume "assembling" branch runs the assembly heartbeat and sends
 *    status.serverDownloadReady (parity with the main path).
 *
 * download-state is REAL (the registration is the subject under test);
 * server, poll handler, scraper and queue collaborators are mocked.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const handlerMock = vi.hoisted(() => ({ downloadWithFallback: vi.fn() }));

vi.mock("../../src/background/download-liveness", () => ({
  writeLivenessHeartbeat: vi.fn(async () => {}),
  clearLivenessRecord: vi.fn(async () => {}),
  isLivenessFresh: vi.fn(async () => false),
  probeServerSessionStatus: vi.fn(async () => null),
}));

vi.mock("../../src/background/server-client", () => {
  class HttpError extends Error {
    statusCode: number;
    errorCode?: string;
    constructor(message: string, statusCode: number, errorCode?: string) {
      super(message);
      this.statusCode = statusCode;
      this.errorCode = errorCode;
    }
  }
  return {
    serverClient: {
      baseUrl: "https://server.example.com",
      createSession: vi.fn(async () => "sess-new"),
      getSessionStatus: vi.fn(),
      scrapeComplete: vi.fn(async () => undefined),
      finalizeSession: vi.fn(async () => undefined),
      uploadResource: vi.fn(),
      uploadPageContent: vi.fn(),
    },
    assertSecureBaseUrl: vi.fn(),
    upgradeInsecureServerUrl: vi.fn((url: string) => url),
    ServerUnavailableError: class extends Error {},
    AuthenticationError: class extends Error {},
    AssemblyTimeoutError: class extends Error {},
    HttpError,
  };
});

vi.mock("../../src/background/server-download", () => ({
  getServerDownloadHandler: vi.fn(() => ({
    downloadWithFallback: handlerMock.downloadWithFallback,
  })),
  AssemblyFailedError: class extends Error {},
}));

vi.mock("../../src/common/storage/filterStorage", () => ({
  loadFilterOptions: vi.fn(async () => ({
    alwaysAskWhereToSave: false,
    downloadHTML: true,
  })),
}));

vi.mock("../../src/background/download-checkpoint", () => ({
  writeCheckpoint: vi.fn(async () => {}),
  updateCheckpointPhase: vi.fn(async () => {}),
  updateCheckpointResourceUrls: vi.fn(async () => {}),
  clearCheckpoint: vi.fn(async () => {}),
  readCheckpoint: vi.fn(async () => null),
  pauseCheckpoint: vi.fn(async () => {}),
  restoreCheckpointPhase: vi.fn(async () => {}),
}));

vi.mock("../../src/background/scraper-state", () => ({
  setCurrentScraper: vi.fn(),
  stopScraping: vi.fn(),
}));

vi.mock("../../src/background/cleanupHandlers", () => ({
  cleanupAfterDownload: vi.fn(async () => {}),
}));

vi.mock("../../src/background/download-utils", () => ({
  performInitialCleanup: vi.fn(async () => {}),
}));

vi.mock("../../src/background/message", () => ({
  setActiveServerSession: vi.fn(),
  getActiveServerSessionId: vi.fn(() => null),
  hasStreamedHtmlChunks: vi.fn(() => false),
}));

vi.mock("../../src/background/linked-page-scraper", () => ({
  LinkedPageScraper: { fromSnapshot: vi.fn() },
}));

vi.mock("../../src/background/upload-queue", () => ({
  UploadQueue: class {
    onProgress: unknown = null;
    getResourceUrls = vi.fn(() => []);
    getResourceCount = vi.fn(() => 0);
    getProgress = vi.fn(() => ({
      completedCount: 0,
      failedCount: 0,
      totalCount: 0,
      bytesUploaded: 0,
      totalBytes: 0,
    }));
    waitForAll = vi.fn(async () => {});
    enqueue = vi.fn(async () => "t");
    cancel = vi.fn();
  },
}));

import {
  downloadResources,
  finalizeParkedDownload,
  resumeFromParkedScrape,
  resumeServerDownload,
} from "../../src/background/download-core";
import {
  abortActiveDownload,
  isAnyDownloadInProgress,
  isOtherDownloadActive,
  isTabDownloadInProgress,
} from "../../src/background/download-state";
import { serverClient } from "../../src/background/server-client";
import { LinkedPageScraper } from "../../src/background/linked-page-scraper";
import { requestQueue } from "../../src/utils/RequestQueue";
import type { LinkedScraperSnapshot } from "../../src/background/scraper-snapshot";
import type { FilterOptions } from "../../src/types/filterTypes";

(globalThis.chrome as { runtime?: unknown }).runtime = {
  connect: () => ({
    onMessage: { addListener: () => {} },
    onDisconnect: { addListener: () => {} },
    postMessage: () => {},
    disconnect: () => {},
  }),
};

const sc = (m: string) => (serverClient as any)[m] as ReturnType<typeof vi.fn>;

function deferred<T>() {
  let resolve!: (v: T) => void;
  const promise = new Promise<T>((r) => (resolve = r));
  return { promise, resolve };
}

function snapshot(tabId: number): LinkedScraperSnapshot {
  return {
    version: 1,
    serverSessionId: `sess-park-${tabId}`,
    tabId,
    tabUrl: "https://example.com/",
    phase: "internal",
    internalQueue: [{ url: "https://example.com/a", depth: 1 }],
    externalQueue: [],
    visitedUrls: [],
    successCount: 0,
    failCount: 0,
    options: {
      maxPages: 10,
      delayBetweenPages: 0,
      includeExternal: false,
      pageTimeout: 30000,
      downloadImages: true,
      downloadAssets: true,
      downloadDocuments: true,
      extractText: false,
    },
    previousCheckpointPhase: "scraping",
    timestamp: Date.now(),
  } as LinkedScraperSnapshot;
}

beforeEach(() => {
  vi.clearAllMocks();
  handlerMock.downloadWithFallback.mockReset();
});

afterEach(() => {
  vi.useRealTimers();
});

describe("resumed flows are registered as active downloads (item 1)", () => {
  it("resumeServerDownload registers its tab for the whole run and refuses a concurrent START_DOWNLOAD on it", async () => {
    sc("getSessionStatus").mockResolvedValue({ status: "assembling" });
    const poll = deferred<any>();
    handlerMock.downloadWithFallback.mockReturnValue(poll.promise);

    const flow = resumeServerDownload(
      { serverSessionId: "sess-resume", tabId: 51, tabUrl: "https://x.test/" },
      vi.fn(),
    );
    await vi.waitFor(() =>
      expect(handlerMock.downloadWithFallback).toHaveBeenCalled(),
    );

    // Mid-resume: visible to the shared-state gates…
    expect(isTabDownloadInProgress(51)).toBe(true);
    expect(isAnyDownloadInProgress()).toBe(true);
    // …so a PEER download's teardown stays scoped (no global clear)…
    expect(isOtherDownloadActive(999)).toBe(true);
    // …and a second download on the same tab is refused.
    const startSend = vi.fn();
    await downloadResources(
      "<html></html>",
      "https://x.test/",
      {} as FilterOptions,
      startSend,
      undefined,
      51,
    );
    expect(startSend).toHaveBeenCalledWith({ key: "app.downloadInProgress" });
    expect(sc("createSession")).not.toHaveBeenCalled();

    poll.resolve({ downloadUrl: "https://server.example.com/a.zip" });
    await flow;
    expect(isTabDownloadInProgress(51)).toBe(false);
    expect(isAnyDownloadInProgress()).toBe(false);
  });

  it("resumeFromParkedScrape registers its tab while scraping and purges only its own requests at the end", async () => {
    sc("getSessionStatus").mockResolvedValue({ status: "scraping" });
    handlerMock.downloadWithFallback.mockResolvedValue({
      downloadUrl: "https://server.example.com/p.zip",
    });
    const clearSpy = vi.spyOn(requestQueue, "clear");
    const clearDownloadSpy = vi.spyOn(requestQueue, "clearDownload");
    let activeDuringScrape = false;
    let peerSeesUs = false;
    let contextDownloadId: string | undefined;
    vi.mocked(LinkedPageScraper.fromSnapshot as any).mockReturnValue({
      reacquireTab: async (id: number) => id,
      processQueue: async (_t: number, _s: unknown, _m: unknown, ctx: any) => {
        activeDuringScrape = isTabDownloadInProgress(52);
        peerSeesUs = isOtherDownloadActive(999);
        contextDownloadId = ctx.downloadId;
      },
    });

    await resumeFromParkedScrape(snapshot(52), vi.fn());

    expect(activeDuringScrape).toBe(true);
    expect(peerSeesUs).toBe(true);
    expect(isTabDownloadInProgress(52)).toBe(false);
    expect(clearDownloadSpy).toHaveBeenCalledWith(contextDownloadId);
    expect(clearSpy).not.toHaveBeenCalled();
    clearSpy.mockRestore();
    clearDownloadSpy.mockRestore();
  });

  it("does not unregister a tab that another flow had already registered", async () => {
    sc("getSessionStatus").mockResolvedValue({
      status: "ready",
      download_url: "https://server.example.com/r.zip",
    });
    const { setTabDownloadActive, setTabDownloadComplete } =
      await import("../../src/background/download-state");
    await setTabDownloadActive(53);
    try {
      await resumeServerDownload(
        { serverSessionId: "sess-r", tabId: 53, tabUrl: "https://x.test/" },
        vi.fn(),
      );
      expect(isTabDownloadInProgress(53)).toBe(true);
    } finally {
      await setTabDownloadComplete(53);
    }
  });
});

describe("stop during finalize-from-park (item 6)", () => {
  it("reports status.cancelled (not a failure) and resolves", async () => {
    // The Stop lands while the status probe is in flight; the finalize then
    // short-circuits with AbortError at finalizeAndPollAssembly's entry.
    sc("getSessionStatus").mockImplementation(async () => {
      abortActiveDownload(54);
      return { status: "scraping", resources_received: 1 };
    });
    const send = vi.fn();

    await expect(
      finalizeParkedDownload(
        { serverSessionId: "sess-ps", tabId: 54, tabUrl: "https://x.test/" },
        send,
      ),
    ).resolves.toBeUndefined();

    const keys = send.mock.calls.map((c) => c[0]?.key);
    expect(keys).toContain("status.cancelled");
    expect(keys).not.toContain("status.failedWithError");
    expect(handlerMock.downloadWithFallback).not.toHaveBeenCalled();
    expect(isTabDownloadInProgress(54)).toBe(false);
  });
});

describe("resume 'assembling' branch parity (item 8)", () => {
  it("runs the assembly heartbeat during the poll and sends serverDownloadReady", async () => {
    vi.useFakeTimers();
    sc("getSessionStatus").mockResolvedValue({ status: "assembling" });
    const poll = deferred<any>();
    handlerMock.downloadWithFallback.mockReturnValue(poll.promise);
    const send = vi.fn();

    const flow = resumeServerDownload(
      { serverSessionId: "sess-asm", tabId: 55, tabUrl: "https://x.test/" },
      send,
    );
    await vi.waitFor(() =>
      expect(handlerMock.downloadWithFallback).toHaveBeenCalled(),
    );
    await vi.advanceTimersByTimeAsync(16_000);
    const beats = send.mock.calls.filter(
      (c) =>
        c[0]?.key === "status.assemblyProgress" &&
        c[0]?.options?.status === "waiting",
    );
    expect(beats.length).toBeGreaterThanOrEqual(1);

    poll.resolve({ downloadUrl: "https://server.example.com/asm.zip" });
    await flow;

    // Heartbeat stopped with the poll.
    const before = send.mock.calls.length;
    await vi.advanceTimersByTimeAsync(60_000);
    expect(send.mock.calls.length).toBe(before);

    const ready = send.mock.calls.find(
      (c) => c[0]?.key === "status.serverDownloadReady",
    );
    expect(ready?.[0].options).toMatchObject({
      downloadUrl: "https://server.example.com/asm.zip",
      serverSessionId: "sess-asm",
    });
    expect(send.mock.calls.some((c) => c[0]?.key === "status.complete")).toBe(
      true,
    );
  });
});
