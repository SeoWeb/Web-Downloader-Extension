/**
 * Tests for ServerDownloadHandler (tasks 11.1–11.6).
 *
 * Verifies:
 * - (11.5) Download triggers correctly when server ZIP is ready
 * - (11.6) Local fallback works when user chooses after server failure
 * - Assembly polling with adaptive intervals and the 35-minute timeout
 *   envelope (task 6.1 / design D10) plus elapsed-second surfacing
 * - chrome.downloads.download with server URL and custom filename
 * - Error categorization and fallback callbacks
 */

import {
  ServerDownloadHandler,
  ServerDownloadResult,
  AssemblyFailedError,
} from "../../src/background/server-download";
import {
  ServerClient,
  ServerUnavailableError,
  AuthenticationError,
  AssemblyTimeoutError,
  ConfigurationError,
  SessionStatusResponse,
} from "../../src/background/server-client";

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

/** Create a mock SessionStatusResponse. */
function mockStatus(
  overrides: Partial<SessionStatusResponse> = {},
): SessionStatusResponse {
  return {
    id: "test-session-id",
    status: "assembling",
    url: "https://example.com/page",
    html_chunks: 5,
    resources_discovered: 10,
    resources_received: 10,
    total_size: 1024,
    assembly_phase: "merging",
    assembly_progress_pct: 50,
    assembly_elapsed_seconds: null,
    download_url: null,
    output_type: null,
    output_size: null,
    error_message: null,
    api_version: "v1",
    ...overrides,
  };
}

/** Create a ServerDownloadHandler with a mock ServerClient. */
function createHandler(): {
  handler: ServerDownloadHandler;
  mockGetSessionStatus: vi.SpiedFunction<ServerClient["getSessionStatus"]>;
} {
  const client = new ServerClient();
  const mockGetSessionStatus = vi.spyOn(client, "getSessionStatus");
  const handler = new ServerDownloadHandler(client);
  return { handler, mockGetSessionStatus };
}

// Mock chrome.downloads.download
let mockChromeDownloadsDownload: vi.Mock;
let mockChromeRuntimeLastError: { message: string } | undefined;

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date(2025, 0, 1, 0, 0, 0));

  mockChromeDownloadsDownload = vi.fn();
  mockChromeRuntimeLastError = undefined;

  // Extend existing chrome mock with downloads API and runtime
  (globalThis.chrome as any).downloads = {
    download: mockChromeDownloadsDownload,
  };
  (globalThis.chrome as any).runtime = {
    ...(globalThis.chrome as any).runtime,
    get lastError() {
      return mockChromeRuntimeLastError;
    },
    connect: vi.fn().mockReturnValue({
      name: "keepalive",
      onDisconnect: { addListener: vi.fn() },
      onMessage: { addListener: vi.fn() },
      postMessage: vi.fn(),
      disconnect: vi.fn(),
    }),
  };

  // Default: successful download
  mockChromeDownloadsDownload.mockImplementation(
    (options: any, callback: (id: number) => void) => {
      callback(42);
    },
  );
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

// ---------------------------------------------------------------------------
// 11.1 — ServerDownloadHandler class creation
// ---------------------------------------------------------------------------

describe("ServerDownloadHandler", () => {
  it("can be instantiated with a ServerClient", () => {
    const client = new ServerClient();
    const handler = new ServerDownloadHandler(client);
    expect(handler).toBeDefined();
  });

  // -----------------------------------------------------------------------
  // 11.2 — chrome.downloads.download with server URL and custom filename
  // -----------------------------------------------------------------------

  describe("triggerServerDownload", () => {
    it("calls chrome.downloads.download with the server URL and filename", async () => {
      const { handler } = createHandler();

      const result = await handler.triggerServerDownload(
        "https://test-server.example.com/api/v1/sessions/test-123/download",
        "example-page-1234567890.zip",
      );

      expect(mockChromeDownloadsDownload).toHaveBeenCalledWith(
        {
          url: "https://test-server.example.com/api/v1/sessions/test-123/download",
          filename: "example-page-1234567890.zip",
          saveAs: true,
        },
        expect.any(Function),
      );

      expect(result).toBe(42);
    });

    it("throws if chrome.downloads.download fails", async () => {
      const { handler } = createHandler();

      mockChromeRuntimeLastError = { message: "Download failed" };
      mockChromeDownloadsDownload.mockImplementation(
        (options: any, callback: (id: number) => void) => {
          callback(undefined as any);
        },
      );

      await expect(
        handler.triggerServerDownload(
          "https://test-server.example.com/api/v1/sessions/test-123/download",
          "test.zip",
        ),
      ).rejects.toThrow("chrome.downloads.download failed");
    });

    it("rejects HTTP non-loopback download URLs with ConfigurationError (D11)", async () => {
      const { handler } = createHandler();

      await expect(
        handler.triggerServerDownload(
          "http://myserver.example.com/api/v1/sessions/test-123/download",
          "test.zip",
        ),
      ).rejects.toThrow(ConfigurationError);

      // Fail fast — nothing may be handed to chrome.downloads
      expect(mockChromeDownloadsDownload).not.toHaveBeenCalled();
    });

    it("rejects an HTTPS download URL on a foreign origin (origin pinning)", async () => {
      const { handler } = createHandler();

      for (const foreign of [
        "https://evil.example.net/payload.exe",
        "https://test-server.example.com.evil.net/x",
        "https://test-server.example.com:8443/api/v1/sessions/x/download",
        "https://192.168.1.1/admin",
      ]) {
        await expect(
          handler.triggerServerDownload(foreign, "test.zip"),
        ).rejects.toThrow(ConfigurationError);
      }
      expect(mockChromeDownloadsDownload).not.toHaveBeenCalled();
    });

    it("still upgrades a same-host http download URL, then accepts it", async () => {
      const { handler } = createHandler();

      await expect(
        handler.triggerServerDownload(
          "http://test-server.example.com/api/v1/sessions/x/download",
          "test.zip",
        ),
      ).resolves.toBe(42);
      expect(mockChromeDownloadsDownload).toHaveBeenCalledWith(
        expect.objectContaining({
          url: "https://test-server.example.com/api/v1/sessions/x/download",
        }),
        expect.any(Function),
      );
    });

    it("allows HTTPS download URLs", async () => {
      const { handler } = createHandler();

      const result = await handler.triggerServerDownload(
        "https://test-server.example.com/api/v1/sessions/test-123/download",
        "test.zip",
      );

      expect(mockChromeDownloadsDownload).toHaveBeenCalledWith(
        expect.objectContaining({
          url: "https://test-server.example.com/api/v1/sessions/test-123/download",
        }),
        expect.any(Function),
      );
      expect(result).toBe(42);
    });

    it("allows loopback HTTP download URLs (local development)", async () => {
      // A loopback dev server: the configured base URL is itself loopback.
      const client = new ServerClient();
      vi.spyOn(client, "baseUrl", "get").mockReturnValue(
        "http://127.0.0.1:8000",
      );
      const handler = new ServerDownloadHandler(client);

      await expect(
        handler.triggerServerDownload(
          "http://127.0.0.1:8000/api/v1/sessions/test-123/download",
          "test.zip",
        ),
      ).resolves.toBe(42);

      expect(mockChromeDownloadsDownload).toHaveBeenCalledWith(
        expect.objectContaining({
          url: "http://127.0.0.1:8000/api/v1/sessions/test-123/download",
        }),
        expect.any(Function),
      );
    });
  });

  // -----------------------------------------------------------------------
  // 11.3 — Assembly polling (adaptive interval, 35-min timeout envelope)
  // -----------------------------------------------------------------------

  describe("pollAssemblyStatus", () => {
    it("returns immediately when status is ready", async () => {
      const { handler, mockGetSessionStatus } = createHandler();

      mockGetSessionStatus.mockResolvedValue(
        mockStatus({
          status: "ready",
          download_url:
            "https://test-server.example.com/api/v1/sessions/test/download",
          output_type: "zip",
          output_size: 50000,
        }),
      );

      const result = await handler.pollAssemblyStatus("test-session-id");

      expect(result.status).toBe("ready");
      expect(result.download_url).toBe(
        "https://test-server.example.com/api/v1/sessions/test/download",
      );
      expect(mockGetSessionStatus).toHaveBeenCalledTimes(1);
    });

    it("polls with adaptive intervals until status is ready", async () => {
      const { handler, mockGetSessionStatus } = createHandler();

      let callCount = 0;
      mockGetSessionStatus.mockImplementation(async () => {
        callCount++;
        if (callCount < 3) {
          return mockStatus({
            status: "assembling",
            assembly_progress_pct: callCount * 30,
          });
        }
        return mockStatus({
          status: "ready",
          download_url:
            "https://test-server.example.com/api/v1/sessions/test/download",
          assembly_progress_pct: 100,
        });
      });

      const statusUpdates: Array<{
        status: string;
        phase: string | null;
        pct: number | null;
      }> = [];
      const promise = handler.pollAssemblyStatus(
        "test-session-id",
        (status, phase, pct) => {
          statusUpdates.push({ status, phase, pct });
        },
      );

      // Adaptive intervals: first poll at 1s (elapsed < 6s)
      await vi.advanceTimersByTimeAsync(1000);
      // Second poll at 1s (elapsed ~2s, still < 6s)
      await vi.advanceTimersByTimeAsync(1000);
      // Third poll at 1s (elapsed ~3s, still < 6s)
      await vi.advanceTimersByTimeAsync(1000);

      const result = await promise;

      expect(result.status).toBe("ready");
      expect(mockGetSessionStatus.mock.calls.length).toBeGreaterThanOrEqual(3);
      expect(statusUpdates.length).toBeGreaterThanOrEqual(2);
    });

    it("throws when status becomes failed", async () => {
      const { handler, mockGetSessionStatus } = createHandler();

      mockGetSessionStatus.mockResolvedValue(
        mockStatus({
          status: "failed",
          error_message: "Assembly error: missing resource",
        }),
      );

      await expect(
        handler.pollAssemblyStatus("test-session-id"),
      ).rejects.toThrow("Assembly failed: Assembly error: missing resource");
    });

    it("throws AssemblyTimeoutError only after the 35-minute envelope", async () => {
      vi.useFakeTimers();
      vi.setSystemTime(new Date(2025, 0, 1, 0, 0, 0));

      const client = new ServerClient();
      const mockStatusFn = vi.spyOn(client, "getSessionStatus");
      mockStatusFn.mockResolvedValue(mockStatus({ status: "assembling" }));
      const handlerTimeout = new ServerDownloadHandler(client);

      // Attach the rejection handler BEFORE starting the poll
      const pollPromise = handlerTimeout.pollAssemblyStatus("test-session-id");
      const rejectionPromise = pollPromise.catch((err) => err);

      // Advance system time to simulate 35 minutes passing
      // and advance timers to resolve the sleep() calls
      //
      // We do this in large steps: advance time, then advance timers
      // so both Date.now() and setTimeout are synchronized.
      // 20s × 106 = 2120s ≥ the 35-minute (2100s) envelope; the poll must
      // SURVIVE the old 5-minute timeout and only give up past 35 minutes.
      for (let i = 0; i < 106; i++) {
        vi.setSystemTime(Date.now() + 20000); // 20 seconds per step
        await vi.advanceTimersByTimeAsync(20000);
      }

      const error = await rejectionPromise;
      expect(error).toBeInstanceOf(AssemblyTimeoutError);

      mockStatusFn.mockRestore();
    }, 10000);

    it("surfaces assembly_elapsed_seconds to the status callback (task 6.1)", async () => {
      const { handler, mockGetSessionStatus } = createHandler();

      mockGetSessionStatus.mockResolvedValue(
        mockStatus({
          status: "assembling",
          assembly_phase: "pushing_cloud",
          assembly_progress_pct: 40,
          assembly_elapsed_seconds: 615,
        }),
      );

      const updates: Array<{
        status: string;
        phase: string | null;
        pct: number | null;
        elapsed: number | null | undefined;
      }> = [];
      const promise = handler.pollAssemblyStatus(
        "test-session-id",
        (status, phase, pct, elapsedSeconds) => {
          updates.push({ status, phase, pct, elapsed: elapsedSeconds });
        },
      );

      await vi.advanceTimersByTimeAsync(2000);

      mockGetSessionStatus.mockResolvedValue(
        mockStatus({
          status: "ready",
          download_url:
            "https://test-server.example.com/api/v1/sessions/test/download",
          assembly_elapsed_seconds: 630,
        }),
      );
      await vi.advanceTimersByTimeAsync(2000);

      await promise;

      const pushUpdate = updates.find((u) => u.phase === "pushing_cloud");
      expect(pushUpdate).toBeDefined();
      expect(pushUpdate!.elapsed).toBe(615);
      // The final ready update carries the last elapsed value
      expect(updates[updates.length - 1].elapsed).toBe(630);
    });

    it("keeps polling servers that don't send assembly_elapsed_seconds (backward compat)", async () => {
      const { handler, mockGetSessionStatus } = createHandler();

      // Older server shape: no assembly_elapsed_seconds field at all
      const legacyStatus = mockStatus({
        status: "assembling",
      }) as SessionStatusResponse;
      delete (legacyStatus as Partial<SessionStatusResponse>)
        .assembly_elapsed_seconds;
      mockGetSessionStatus.mockResolvedValue(legacyStatus);

      const updates: Array<number | null | undefined> = [];
      const promise = handler.pollAssemblyStatus(
        "test-session-id",
        (_status, _phase, _pct, elapsedSeconds) => {
          updates.push(elapsedSeconds);
        },
      );

      await vi.advanceTimersByTimeAsync(2000);

      mockGetSessionStatus.mockResolvedValue(
        mockStatus({
          status: "ready",
          download_url:
            "https://test-server.example.com/api/v1/sessions/test/download",
        }),
      );
      await vi.advanceTimersByTimeAsync(2000);

      const result = await promise;
      expect(result.status).toBe("ready");
      expect(updates.length).toBeGreaterThan(0);
      expect(updates.every((e) => e === null)).toBe(true);
    });

    it("continues polling through transient ServerUnavailableError", async () => {
      const { handler, mockGetSessionStatus } = createHandler();

      let callCount = 0;
      mockGetSessionStatus.mockImplementation(async () => {
        callCount++;
        if (callCount === 1) {
          throw new ServerUnavailableError(
            "Network error",
            undefined,
            undefined,
          );
        }
        return mockStatus({
          status: "ready",
          download_url:
            "https://test-server.example.com/api/v1/sessions/test/download",
        });
      });

      const promise = handler.pollAssemblyStatus("test-session-id");

      // Advance through the first failed poll
      await vi.advanceTimersByTimeAsync(2000);
      // Advance through the second successful poll
      await vi.advanceTimersByTimeAsync(2000);

      const result = await promise;
      expect(result.status).toBe("ready");
    });

    it("can be cancelled via a caller-supplied AbortSignal", async () => {
      const client = new ServerClient();
      const mockStatusFn = vi.spyOn(client, "getSessionStatus");
      mockStatusFn.mockResolvedValue(mockStatus({ status: "assembling" }));
      const handlerCancel = new ServerDownloadHandler(client);

      const controller = new AbortController();

      // Attach rejection handler BEFORE starting the poll
      const pollPromise = handlerCancel.pollAssemblyStatus(
        "test-session-id",
        undefined,
        controller.signal,
      );
      const rejectionPromise = pollPromise.catch((err) => err);

      // Advance one poll cycle
      vi.setSystemTime(Date.now() + 2000);
      await vi.advanceTimersByTimeAsync(2000);

      // Cancel via the caller-owned signal
      controller.abort();

      // Advance timers to trigger the sleep which will detect abort
      vi.setSystemTime(Date.now() + 2000);
      await vi.advanceTimersByTimeAsync(2000);

      const error = await rejectionPromise;
      expect(error).toBeDefined();
      expect(error.name).toBe("AbortError");

      mockStatusFn.mockRestore();
    });

    it("abort wakes the polling sleep IMMEDIATELY — no wait for the pending timer, no further status requests (stop-cancel-semantics, task 4.3)", async () => {
      const { handler, mockGetSessionStatus } = createHandler();

      mockGetSessionStatus.mockResolvedValue(
        mockStatus({ status: "assembling" }),
      );
      const controller = new AbortController();

      const pollPromise = handler.pollAssemblyStatus(
        "test-session-id",
        undefined,
        controller.signal,
      );
      const rejectionPromise = pollPromise.catch((err) => err);

      // Let exactly one poll complete and the abortable sleep register —
      // WITHOUT advancing past its 1–5s interval.
      await vi.advanceTimersByTimeAsync(1);
      expect(mockGetSessionStatus).toHaveBeenCalledTimes(1);

      // Stop pressed: the sleep must reject NOW, while its timer is still
      // pending — advancing no further time proves the wake is immediate.
      controller.abort();
      const error = await rejectionPromise;

      expect(error).toBeInstanceOf(DOMException);
      expect(error.name).toBe("AbortError");
      // The loop died in the sleep — no follow-up status request ever fired.
      expect(mockGetSessionStatus).toHaveBeenCalledTimes(1);
    });

    it("removes each poll tick's abort listener when the sleep timer fires (no listener accumulation)", async () => {
      const { handler, mockGetSessionStatus } = createHandler();

      mockGetSessionStatus.mockResolvedValue(
        mockStatus({ status: "assembling" }),
      );
      const controller = new AbortController();
      const addSpy = vi.spyOn(controller.signal, "addEventListener");
      const removeSpy = vi.spyOn(controller.signal, "removeEventListener");

      const pollPromise = handler.pollAssemblyStatus(
        "test-session-id",
        undefined,
        controller.signal,
      );
      const rejectionPromise = pollPromise.catch((err) => err);

      // Several full poll ticks.
      for (let i = 0; i < 5; i++) {
        vi.setSystemTime(Date.now() + 5000);
        await vi.advanceTimersByTimeAsync(5000);
      }
      expect(mockGetSessionStatus.mock.calls.length).toBeGreaterThan(3);

      const abortAdds = addSpy.mock.calls.filter(([t]) => t === "abort");
      const abortRemoves = removeSpy.mock.calls.filter(([t]) => t === "abort");
      // Every completed sleep detached its listener; at most the currently
      // pending sleep still holds one.
      expect(abortAdds.length - abortRemoves.length).toBeLessThanOrEqual(1);
      expect(abortRemoves.length).toBeGreaterThan(2);

      controller.abort();
      await rejectionPromise;
    });

    it("cancelling one poll leaves a concurrent poll running (task 4.2)", async () => {
      const client = new ServerClient();
      const mockStatusFn = vi.spyOn(client, "getSessionStatus");
      let pollACalls = 0;
      let pollBCalls = 0;
      mockStatusFn.mockImplementation(async () => {
        // Both polls hit the same client; count calls per session id is not
        // possible here, so we just count total calls and assert both sides
        // keep polling via their own completion signals below.
        pollACalls++;
        pollBCalls++;
        return mockStatus({ status: "assembling" });
      });
      const handler = new ServerDownloadHandler(client);

      const controllerA = new AbortController();

      // Poll A will be cancelled; poll B runs to completion.
      const pollA = handler
        .pollAssemblyStatus("session-A", undefined, controllerA.signal)
        .catch((err) => err);
      const pollBStatuses: string[] = [];
      const pollB = handler.pollAssemblyStatus("session-B", (status) => {
        pollBStatuses.push(status);
      });

      // Advance one poll cycle so both polls have fired at least once
      vi.setSystemTime(Date.now() + 2000);
      await vi.advanceTimersByTimeAsync(2000);

      // Cancel ONLY poll A
      controllerA.abort();
      vi.setSystemTime(Date.now() + 2000);
      await vi.advanceTimersByTimeAsync(2000);

      const errorA = await pollA;
      expect(errorA).toBeInstanceOf(DOMException);
      expect(errorA.name).toBe("AbortError");

      // Poll B is still running — flip the server to ready and let it finish
      mockStatusFn.mockResolvedValue(
        mockStatus({
          status: "ready",
          download_url:
            "https://test-server.example.com/api/v1/sessions/session-B/download",
        }),
      );
      vi.setSystemTime(Date.now() + 5000);
      await vi.advanceTimersByTimeAsync(5000);

      const resultB = await pollB;
      expect(resultB.status).toBe("ready");
      expect(pollBStatuses).toContain("assembling");
      expect(pollBStatuses).toContain("ready");

      // The shared mock served both polls before cancellation
      expect(pollACalls).toBeGreaterThanOrEqual(2);

      mockStatusFn.mockRestore();
    });

    it("does not expose a shared polling controller field (task 4.2)", () => {
      const handler = new ServerDownloadHandler(new ServerClient());
      // The singleton `pollingAbortController` field is gone — polling
      // cancellation is caller-scoped via AbortSignal.
      expect((handler as any).pollingAbortController).toBeUndefined();
      expect((handler as any).cancelPolling).toBeUndefined();
    });

    it("calls onStatusUpdate with assembly phase and progress", async () => {
      const { handler, mockGetSessionStatus } = createHandler();

      mockGetSessionStatus.mockResolvedValue(
        mockStatus({
          status: "assembling",
          assembly_phase: "converting",
          assembly_progress_pct: 75,
        }),
      );

      const updates: Array<{
        status: string;
        phase: string | null;
        pct: number | null;
      }> = [];
      const promise = handler.pollAssemblyStatus(
        "test-session-id",
        (status, phase, pct) => {
          updates.push({ status, phase, pct });
        },
      );

      // Let one poll happen
      await vi.advanceTimersByTimeAsync(2000);

      // Now resolve with ready
      mockGetSessionStatus.mockResolvedValue(
        mockStatus({
          status: "ready",
          download_url:
            "https://test-server.example.com/api/v1/sessions/test/download",
          assembly_phase: null,
          assembly_progress_pct: null,
        }),
      );

      await vi.advanceTimersByTimeAsync(2000);

      const result = await promise;
      expect(result.status).toBe("ready");

      // Check that at least one update with phase and progress was received
      const assemblingUpdate = updates.find((u) => u.phase === "converting");
      expect(assemblingUpdate).toBeDefined();
      expect(assemblingUpdate!.pct).toBe(75);
    });

    it("uses adaptive polling intervals (1s → 2s → 3s → 5s)", async () => {
      const { handler, mockGetSessionStatus } = createHandler();

      const pollTimes: number[] = [];

      mockGetSessionStatus.mockImplementation(async () => {
        pollTimes.push(Date.now());
        return mockStatus({ status: "assembling" });
      });

      const pollPromise = handler.pollAssemblyStatus("test-session-id");
      const resultPromise = pollPromise.catch(() => "polling");

      // Advance 80 seconds in 1-second steps (GCD of all intervals)
      // so timers at every tier fire cleanly without desynchronization.
      for (let i = 0; i < 80; i++) {
        await vi.advanceTimersByTimeAsync(1000);
      }

      expect(pollTimes.length).toBeGreaterThan(10);

      // Verify every gap matches the expected interval for its tier.
      // The gap between poll[i-1] and poll[i] was set by getPollInterval(elapsed)
      // where elapsed = pollTimes[i-1] (since startTime = 0).
      function expectedGap(elapsedMs: number): number {
        if (elapsedMs < 6000) return 1000;
        if (elapsedMs < 30000) return 2000;
        if (elapsedMs < 60000) return 3000;
        return 5000;
      }

      // Compute elapsed relative to the first poll (which equals startTime)
      const startTime = pollTimes[0];
      for (let i = 1; i < pollTimes.length; i++) {
        const gap = pollTimes[i] - pollTimes[i - 1];
        const elapsed = pollTimes[i - 1] - startTime;
        expect(gap).toBe(expectedGap(elapsed));
      }
    });
  });

  // -----------------------------------------------------------------------
  // 11.5 — Verify: download triggers correctly when server ZIP is ready
  // -----------------------------------------------------------------------

  describe("waitForDownload", () => {
    it("polls for assembly, then triggers download when ready", async () => {
      const { handler, mockGetSessionStatus } = createHandler();

      mockGetSessionStatus.mockResolvedValue(
        mockStatus({
          status: "ready",
          download_url:
            "https://test-server.example.com/api/v1/sessions/test/download",
          output_type: "zip",
        }),
      );

      const result = await handler.waitForDownload(
        "test-session-id",
        "https://example.com/page",
        false, // isSingleFile
      );

      // Verify download was triggered
      expect(mockChromeDownloadsDownload).toHaveBeenCalledWith(
        expect.objectContaining({
          url: "https://test-server.example.com/api/v1/sessions/test/download",
          filename: expect.stringMatching(/\.zip$/),
          saveAs: true,
        }),
        expect.any(Function),
      );

      // Verify result
      expect(result.downloadId).toBe(42);
      expect(result.downloadUrl).toBe(
        "https://test-server.example.com/api/v1/sessions/test/download",
      );
      expect(result.filename).toMatch(/\.zip$/);
    });

    it("uses .html extension for single-file mode", async () => {
      const { handler, mockGetSessionStatus } = createHandler();

      mockGetSessionStatus.mockResolvedValue(
        mockStatus({
          status: "ready",
          download_url:
            "https://test-server.example.com/api/v1/sessions/test/download",
          output_type: "html",
        }),
      );

      const result = await handler.waitForDownload(
        "test-session-id",
        "https://example.com/page",
        true, // isSingleFile
      );

      expect(result.filename).toMatch(/\.html$/);
    });

    it("throws if download_url is missing in ready status", async () => {
      const { handler, mockGetSessionStatus } = createHandler();

      mockGetSessionStatus.mockResolvedValue(
        mockStatus({
          status: "ready",
          download_url: null, // No download URL!
        }),
      );

      await expect(
        handler.waitForDownload(
          "test-session-id",
          "https://example.com/page",
          false,
        ),
      ).rejects.toThrow("no download URL returned");
    });
  });

  // -----------------------------------------------------------------------
  // 11.4 + 11.6 — Local fallback on server failure/timeout
  // -----------------------------------------------------------------------

  describe("downloadWithFallback", () => {
    it("returns result on success without invoking fallback", async () => {
      const { handler, mockGetSessionStatus } = createHandler();

      mockGetSessionStatus.mockResolvedValue(
        mockStatus({
          status: "ready",
          download_url:
            "https://test-server.example.com/api/v1/sessions/test/download",
        }),
      );

      const fallbackCb = vi.fn();

      const result = await handler.downloadWithFallback(
        "test-session-id",
        "https://example.com/page",
        false,
        fallbackCb,
      );

      expect(result).not.toBeNull();
      expect(result!.downloadId).toBe(42);
      expect(fallbackCb).not.toHaveBeenCalled();
    });

    it("offers local fallback on AssemblyTimeoutError", async () => {
      const { handler, mockGetSessionStatus } = createHandler();

      // Always return assembling to trigger timeout
      mockGetSessionStatus.mockResolvedValue(
        mockStatus({ status: "assembling" }),
      );

      const fallbackCb = vi.fn().mockResolvedValue(true); // User chooses local

      const promise = handler.downloadWithFallback(
        "test-session-id",
        "https://example.com/page",
        false,
        fallbackCb,
      );

      // Advance past the 35-minute timeout envelope
      await vi.advanceTimersByTimeAsync(35 * 60 * 1000 + 2000);

      const result = await promise;

      // User chose local fallback → result is null
      expect(result).toBeNull();
      expect(fallbackCb).toHaveBeenCalledWith(
        "assembly_timeout",
        expect.stringContaining("taking too long"),
      );
    });

    it("categorizes AuthenticationError as auth_failed", async () => {
      const { handler, mockGetSessionStatus } = createHandler();

      // AuthenticationError is NOT caught by the polling loop and will
      // propagate immediately to downloadWithFallback, where it is
      // now explicitly categorized as auth_failed.
      mockGetSessionStatus.mockRejectedValue(
        new AuthenticationError("Auth failed after re-registration"),
      );

      const fallbackCb = vi.fn().mockResolvedValue(true);

      const result = await handler.downloadWithFallback(
        "test-session-id",
        "https://example.com/page",
        false,
        fallbackCb,
      );

      expect(result).toBeNull();
      expect(fallbackCb).toHaveBeenCalledWith(
        "auth_failed",
        expect.stringContaining("Authentication failed"),
      );
    });

    it("offers local fallback on AssemblyFailedError", async () => {
      const { handler, mockGetSessionStatus } = createHandler();

      mockGetSessionStatus.mockResolvedValue(
        mockStatus({
          status: "failed",
          error_message: "Missing critical resource",
        }),
      );

      const fallbackCb = vi.fn().mockResolvedValue(true);

      const result = await handler.downloadWithFallback(
        "test-session-id",
        "https://example.com/page",
        false,
        fallbackCb,
      );

      expect(result).toBeNull();
      expect(fallbackCb).toHaveBeenCalledWith(
        "assembly_failed",
        expect.stringContaining("Missing critical resource"),
      );
    });

    it("re-throws error when user declines local fallback", async () => {
      const { handler, mockGetSessionStatus } = createHandler();

      mockGetSessionStatus.mockResolvedValue(
        mockStatus({
          status: "failed",
          error_message: "Something went wrong",
        }),
      );

      const fallbackCb = vi.fn().mockResolvedValue(false); // User declines

      await expect(
        handler.downloadWithFallback(
          "test-session-id",
          "https://example.com/page",
          false,
          fallbackCb,
        ),
      ).rejects.toThrow("Assembly failed");

      expect(fallbackCb).toHaveBeenCalled();
    });

    it("categorizes AssemblyFailedError correctly", async () => {
      const { handler, mockGetSessionStatus } = createHandler();

      // Simulate an assembly failure
      mockGetSessionStatus.mockResolvedValue(
        mockStatus({
          status: "failed",
          error_message: "Disk write error",
        }),
      );

      const fallbackCb = vi.fn().mockResolvedValue(true);

      const result = await handler.downloadWithFallback(
        "test-session-id",
        "https://example.com/page",
        false,
        fallbackCb,
      );

      expect(result).toBeNull();
      expect(fallbackCb).toHaveBeenCalledWith(
        "assembly_failed",
        expect.stringContaining("Assembly failed"),
      );
    });
    it("categorizes ServerUnavailableError as server_unavailable (not assembly_failed)", async () => {
      const { handler, mockGetSessionStatus } = createHandler();

      // Simulate persistent server unavailability that times out the poll loop.
      // After timeout, the AssemblyTimeoutError will be thrown, but we need
      // to test ServerUnavailableError categorization in downloadWithFallback.
      // Instead, directly test by making pollAssemblyStatus throw ServerUnavailableError.
      const pollSpy = vi.spyOn(handler, "pollAssemblyStatus");
      pollSpy.mockRejectedValue(
        new ServerUnavailableError("Connection refused", undefined, 503),
      );

      const fallbackCb = vi.fn().mockResolvedValue(true);

      const result = await handler.downloadWithFallback(
        "test-session-id",
        "https://example.com/page",
        false,
        fallbackCb,
      );

      expect(result).toBeNull();
      expect(fallbackCb).toHaveBeenCalledWith(
        "server_unavailable",
        expect.stringContaining("Server is unavailable"),
      );

      pollSpy.mockRestore();
    });

    it("rethrows AbortError WITHOUT offering the local fallback (stop-cancel-semantics, task 4.3)", async () => {
      const { handler, mockGetSessionStatus } = createHandler();

      mockGetSessionStatus.mockResolvedValue(
        mockStatus({ status: "assembling" }),
      );
      const controller = new AbortController();
      const fallbackCb = vi.fn().mockResolvedValue(true);

      const promise = handler.downloadWithFallback(
        "test-session-id",
        "https://example.com/page",
        false,
        fallbackCb,
        undefined, // onStatusUpdate
        undefined, // tabId
        true, // saveAs
        controller.signal,
      );
      const rejectionPromise = promise.catch((err) => err);

      // One poll completes, the abortable sleep registers…
      await vi.advanceTimersByTimeAsync(1);
      // …then the caller's stop signal fires — no fallback dialog may show.
      controller.abort();

      const error = await rejectionPromise;
      expect(error).toBeInstanceOf(DOMException);
      expect(error.name).toBe("AbortError");
      // A cancelled poll is teardown, not failure — no fallback offer.
      expect(fallbackCb).not.toHaveBeenCalled();
      expect(mockGetSessionStatus).toHaveBeenCalledTimes(1);
    });
  });
});
