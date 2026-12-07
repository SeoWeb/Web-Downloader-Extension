/**
 * Unit tests for server-mode UI state transitions (task 15.8).
 *
 * Tests the `applyServerModeMessage` pure function that drives all
 * server-mode phase transitions in the side panel UI.
 */

import {
  ServerModeState,
  initialServerModeState,
  applyServerModeMessage,
} from "../../src/sidepanel/server-mode-state";

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

/** Apply a sequence of messages and return the final state. */
function applyMessages(
  messages: Array<{ key: string; options?: Record<string, any> }>,
  start: ServerModeState = initialServerModeState,
): ServerModeState {
  return messages.reduce(
    (state, msg) => applyServerModeMessage(state, msg.key, msg.options),
    start,
  );
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

describe("applyServerModeMessage", () => {
  // -----------------------------------------------------------------------
  // Initial state
  // -----------------------------------------------------------------------

  it("should have null phase in initial state", () => {
    expect(initialServerModeState.phase).toBeNull();
    expect(initialServerModeState.uploadCompleted).toBe(0);
    expect(initialServerModeState.uploadTotal).toBe(0);
    expect(initialServerModeState.assemblyPhase).toBeNull();
    expect(initialServerModeState.assemblyProgressPct).toBeNull();
    expect(initialServerModeState.serverDownloadUrl).toBeNull();
    expect(initialServerModeState.isSingleFile).toBe(false);
    expect(initialServerModeState.serverError).toBeNull();
  });

  // -----------------------------------------------------------------------
  // 15.7 — Scraping phase
  // -----------------------------------------------------------------------

  it("should transition to scraping on status.scraping", () => {
    const next = applyServerModeMessage(
      initialServerModeState,
      "status.scraping",
    );
    expect(next.phase).toBe("scraping");
  });

  // -----------------------------------------------------------------------
  // 15.7 — Scraping → Uploading transition
  // -----------------------------------------------------------------------

  it("should transition to uploading on status.sendingScrapeComplete", () => {
    const state = applyServerModeMessage(
      initialServerModeState,
      "status.scraping",
    );
    const next = applyServerModeMessage(state, "status.sendingScrapeComplete");
    expect(next.phase).toBe("uploading");
  });

  it("should transition to uploading on status.scrapeComplete", () => {
    const state = applyServerModeMessage(
      initialServerModeState,
      "status.scraping",
    );
    const next = applyServerModeMessage(state, "status.scrapeComplete");
    expect(next.phase).toBe("uploading");
  });

  it("should transition to uploading on status.waitingForUploads", () => {
    const state = applyServerModeMessage(
      initialServerModeState,
      "status.scraping",
    );
    const next = applyServerModeMessage(state, "status.waitingForUploads");
    expect(next.phase).toBe("uploading");
  });

  // -----------------------------------------------------------------------
  // 15.1 — Upload progress
  // -----------------------------------------------------------------------

  it("should update upload progress and infer uploading phase", () => {
    const next = applyServerModeMessage(
      initialServerModeState,
      "status.uploadProgress",
      {
        completed: 5,
        total: 20,
      },
    );
    expect(next.phase).toBe("uploading");
    expect(next.uploadCompleted).toBe(5);
    expect(next.uploadTotal).toBe(20);
  });

  it("should preserve current phase during upload progress if already set", () => {
    const scraping = applyServerModeMessage(
      initialServerModeState,
      "status.scraping",
    );
    const next = applyServerModeMessage(scraping, "status.uploadProgress", {
      completed: 3,
      total: 10,
    });
    // Phase should remain 'scraping' because prev.phase is already set
    expect(next.phase).toBe("scraping");
    expect(next.uploadCompleted).toBe(3);
    expect(next.uploadTotal).toBe(10);
  });

  it("should accumulate upload progress across multiple messages", () => {
    const state1 = applyServerModeMessage(
      initialServerModeState,
      "status.uploadProgress",
      {
        completed: 3,
        total: 10,
      },
    );
    const state2 = applyServerModeMessage(state1, "status.uploadProgress", {
      completed: 7,
      total: 10,
    });
    expect(state2.uploadCompleted).toBe(7);
    expect(state2.uploadTotal).toBe(10);
  });

  // -----------------------------------------------------------------------
  // 15.2 — Assembly status display
  // -----------------------------------------------------------------------

  it("should transition to assembling on status.finalizingServer", () => {
    const uploading = applyServerModeMessage(
      initialServerModeState,
      "status.scrapeComplete",
    );
    const next = applyServerModeMessage(uploading, "status.finalizingServer");
    expect(next.phase).toBe("assembling");
  });

  it("should transition to assembling on status.assemblingServer", () => {
    const uploading = applyServerModeMessage(
      initialServerModeState,
      "status.scrapeComplete",
    );
    const next = applyServerModeMessage(uploading, "status.assemblingServer");
    expect(next.phase).toBe("assembling");
  });

  it("should update assembly progress with phase and percentage", () => {
    const uploading = applyServerModeMessage(
      initialServerModeState,
      "status.scrapeComplete",
    );
    const next = applyServerModeMessage(uploading, "status.assemblyProgress", {
      phase: "merging_html",
      progressPct: 42,
    });
    expect(next.phase).toBe("assembling");
    expect(next.assemblyPhase).toBe("merging_html");
    expect(next.assemblyProgressPct).toBe(42);
  });

  it("should preserve previous assembly values when options are absent", () => {
    const uploading = applyServerModeMessage(
      initialServerModeState,
      "status.scrapeComplete",
    );
    const assembling = applyServerModeMessage(
      uploading,
      "status.assemblyProgress",
      {
        phase: "converting",
        progressPct: 60,
      },
    );
    const next = applyServerModeMessage(
      assembling,
      "status.assemblyProgress",
      {},
    );
    expect(next.assemblyPhase).toBe("converting");
    expect(next.assemblyProgressPct).toBe(60);
  });

  // Task 6.1 — assembly-timeout envelope: elapsed seconds are additive.
  it("should record assembly elapsed seconds when the server reports them", () => {
    const next = applyServerModeMessage(
      initialServerModeState,
      "status.assemblyProgress",
      {
        phase: "pushing_cloud",
        progressPct: 30,
        elapsedSeconds: 615,
      },
    );
    expect(next.assemblyElapsedSeconds).toBe(615);
  });

  it("should keep the last elapsed value when a later message omits it", () => {
    const first = applyServerModeMessage(
      initialServerModeState,
      "status.assemblyProgress",
      {
        elapsedSeconds: 120,
      },
    );
    const next = applyServerModeMessage(first, "status.assemblyProgress", {
      phase: "zipping",
    });
    expect(next.assemblyElapsedSeconds).toBe(120);
  });

  it("stays undefined-safe when elapsedSeconds is null or missing entirely", () => {
    // Older servers never send assembly_elapsed_seconds — the option is
    // absent and the state stays null without throwing.
    const next = applyServerModeMessage(
      initialServerModeState,
      "status.assemblyProgress",
      {
        phase: "merging_html",
        progressPct: 10,
      },
    );
    expect(next.assemblyElapsedSeconds).toBeNull();
    const explicitNull = applyServerModeMessage(
      initialServerModeState,
      "status.assemblyProgress",
      {
        elapsedSeconds: null,
      },
    );
    expect(explicitNull.assemblyElapsedSeconds).toBeNull();
  });

  // -----------------------------------------------------------------------
  // 15.3 — Download from server (ready state)
  // -----------------------------------------------------------------------

  it("should transition to ready on status.complete with download URL", () => {
    const assembling = applyServerModeMessage(
      initialServerModeState,
      "status.assemblingServer",
    );
    const next = applyServerModeMessage(assembling, "status.complete", {
      downloadUrl: "https://server.example.com/api/v1/sessions/abc/download",
      isSingleFile: false,
    });
    expect(next.phase).toBe("ready");
    expect(next.serverDownloadUrl).toBe(
      "https://server.example.com/api/v1/sessions/abc/download",
    );
    expect(next.isSingleFile).toBe(false);
  });

  it("should transition to ready on status.complete with singleFile=true", () => {
    const assembling = applyServerModeMessage(
      initialServerModeState,
      "status.assemblingServer",
    );
    const next = applyServerModeMessage(assembling, "status.complete", {
      downloadUrl: "https://server.example.com/api/v1/sessions/abc/download",
      isSingleFile: true,
    });
    expect(next.phase).toBe("ready");
    expect(next.isSingleFile).toBe(true);
  });

  it("should accept download URL from status.complete even without serverDownloadReady", () => {
    const next = applyMessages([
      { key: "status.scraping" },
      { key: "status.scrapeComplete" },
      { key: "status.assemblingServer" },
      {
        key: "status.complete",
        options: {
          downloadUrl:
            "https://server.example.com/api/v1/sessions/xyz/download",
          isSingleFile: true,
        },
      },
    ]);
    expect(next.phase).toBe("ready");
    expect(next.serverDownloadUrl).toBe(
      "https://server.example.com/api/v1/sessions/xyz/download",
    );
    expect(next.isSingleFile).toBe(true);
  });

  // 15.3 — serverDownloadReady (explicit URL signal)
  it("should update download URL on status.serverDownloadReady without changing phase", () => {
    const assembling = applyServerModeMessage(
      initialServerModeState,
      "status.assemblingServer",
    );
    const next = applyServerModeMessage(
      assembling,
      "status.serverDownloadReady",
      {
        downloadUrl: "https://server.example.com/api/v1/sessions/abc/download",
        isSingleFile: false,
      },
    );
    // Phase should remain 'assembling' — serverDownloadReady only sets the URL
    expect(next.phase).toBe("assembling");
    expect(next.serverDownloadUrl).toBe(
      "https://server.example.com/api/v1/sessions/abc/download",
    );
  });

  // (delete-after-completion) serverSessionId travels in the completion
  // payloads so the panel's delete flow can target the session after the
  // background clears its active-session pointer.
  it("should record serverSessionId from status.complete", () => {
    const next = applyServerModeMessage(
      initialServerModeState,
      "status.complete",
      {
        failedCount: 0,
        serverSessionId: "sess-abc",
      },
    );
    expect(next.phase).toBe("ready");
    expect(next.serverSessionId).toBe("sess-abc");
  });

  it("should record serverSessionId from status.serverDownloadReady without changing phase", () => {
    const assembling = applyServerModeMessage(
      initialServerModeState,
      "status.assemblingServer",
    );
    const next = applyServerModeMessage(
      assembling,
      "status.serverDownloadReady",
      {
        downloadUrl: "https://server.example.com/api/v1/sessions/abc/download",
        serverSessionId: "sess-abc",
      },
    );
    expect(next.phase).toBe("assembling");
    expect(next.serverSessionId).toBe("sess-abc");
  });

  it("should keep the previous serverSessionId when status.complete omits it", () => {
    const withSession = applyServerModeMessage(
      initialServerModeState,
      "status.serverDownloadReady",
      {
        downloadUrl: "https://server.example.com/api/v1/sessions/abc/download",
        serverSessionId: "sess-abc",
      },
    );
    const next = applyServerModeMessage(withSession, "status.complete", {
      failedCount: 0,
    });
    expect(next.serverSessionId).toBe("sess-abc");
  });

  // -----------------------------------------------------------------------
  // 15.5 — Server error display
  // -----------------------------------------------------------------------

  it("should transition to failed on status.serverError (server_unavailable)", () => {
    const next = applyServerModeMessage(
      initialServerModeState,
      "status.serverError",
      {
        error: "Connection refused",
        reason: "server_unavailable",
      },
    );
    expect(next.phase).toBe("failed");
    expect(next.serverError).toEqual({
      error: "Connection refused",
      reason: "server_unavailable",
    });
  });

  it("should transition to failed on status.serverError (assembly_failed)", () => {
    const next = applyServerModeMessage(
      initialServerModeState,
      "status.serverError",
      {
        error: "Assembly crashed",
        reason: "assembly_failed",
      },
    );
    expect(next.phase).toBe("failed");
    expect(next.serverError?.reason).toBe("assembly_failed");
  });

  it("should transition to failed on status.serverError (auth_failed)", () => {
    const next = applyServerModeMessage(
      initialServerModeState,
      "status.serverError",
      {
        error: "API key rejected",
        reason: "auth_failed",
      },
    );
    expect(next.phase).toBe("failed");
    expect(next.serverError?.reason).toBe("auth_failed");
  });

  it("should default reason to server_unavailable when missing", () => {
    const next = applyServerModeMessage(
      initialServerModeState,
      "status.serverError",
      {},
    );
    expect(next.phase).toBe("failed");
    expect(next.serverError?.reason).toBe("server_unavailable");
  });

  // (extension-upgrade-cloud-mode-ux D2 / task 2.7b) A legacy push that
  // still carries `canFallback` (pre-update background) renders the same
  // Retry-only state — the panel ignores unknown payload fields.
  it("should ignore a legacy canFallback field on status.serverError", () => {
    const next = applyServerModeMessage(
      initialServerModeState,
      "status.serverError",
      {
        error: "Connection refused",
        canFallback: true,
        fallbackUrl: "https://server.example.com/legacy.zip",
        reason: "server_unavailable",
      },
    );
    expect(next.phase).toBe("failed");
    expect(next.serverError).toEqual({
      error: "Connection refused",
      reason: "server_unavailable",
    });
  });

  // -----------------------------------------------------------------------
  // 15.6 — Assembly timeout
  // -----------------------------------------------------------------------

  it("should transition to timeout on status.serverError with assembly_timeout reason", () => {
    const next = applyServerModeMessage(
      initialServerModeState,
      "status.serverError",
      {
        error: "Assembly took too long",
        reason: "assembly_timeout",
      },
    );
    expect(next.phase).toBe("timeout");
    expect(next.serverError?.reason).toBe("assembly_timeout");
  });

  // (extension-upgrade-cloud-mode-ux D2) The status.serverFallbackOffer
  // case was deleted with the local fallback — the key is now an unknown
  // message and must not change the state.
  it("should return unchanged state for the removed status.serverFallbackOffer key", () => {
    const scraping = applyServerModeMessage(
      initialServerModeState,
      "status.scraping",
    );
    const next = applyServerModeMessage(
      scraping,
      "status.serverFallbackOffer",
      {
        errorMessage: "Timeout",
        reason: "assembly_timeout",
      },
    );
    expect(next).toEqual(scraping);
  });

  // -----------------------------------------------------------------------
  // 15.8 — Full lifecycle: all states reachable
  // -----------------------------------------------------------------------

  it("should reach all 6 server-mode states in a full download lifecycle", () => {
    // Phase 1: scraping
    const s1 = applyServerModeMessage(
      initialServerModeState,
      "status.scraping",
    );
    expect(s1.phase).toBe("scraping");

    // Phase 2: uploading
    const s2 = applyServerModeMessage(s1, "status.scrapeComplete");
    expect(s2.phase).toBe("uploading");

    // Phase 3: assembling
    const s3 = applyServerModeMessage(s2, "status.assemblingServer");
    expect(s3.phase).toBe("assembling");

    // Phase 4: ready
    const s4 = applyServerModeMessage(s3, "status.complete", {
      downloadUrl: "https://server/download",
      isSingleFile: false,
    });
    expect(s4.phase).toBe("ready");
  });

  it("should reach failed state when server is unavailable", () => {
    const s1 = applyServerModeMessage(
      initialServerModeState,
      "status.scraping",
    );
    const s2 = applyServerModeMessage(s1, "status.serverError", {
      error: "Connection refused",
      reason: "server_unavailable",
    });
    expect(s2.phase).toBe("failed");
  });

  it("should reach timeout state when assembly times out", () => {
    const s1 = applyMessages([
      { key: "status.scraping" },
      { key: "status.scrapeComplete" },
      { key: "status.assemblingServer" },
    ]);
    const s2 = applyServerModeMessage(s1, "status.serverError", {
      error: "35 minute timeout",
      reason: "assembly_timeout",
    });
    expect(s2.phase).toBe("timeout");
  });

  // -----------------------------------------------------------------------
  // D3 — failedCount surfaced through the completion state
  // (fix-archived-page-pipeline)
  // -----------------------------------------------------------------------

  it("should default failedUploads to 0 in initial state", () => {
    expect(initialServerModeState.failedUploads).toBe(0);
  });

  it("should record failedUploads when status.complete carries failedCount", () => {
    const assembling = applyServerModeMessage(
      initialServerModeState,
      "status.assemblingServer",
    );
    const next = applyServerModeMessage(assembling, "status.complete", {
      downloadUrl: "https://server.example.com/dl",
      isSingleFile: false,
      failedCount: 7,
    });
    expect(next.phase).toBe("ready");
    expect(next.failedUploads).toBe(7);
    // Existing completion fields unchanged
    expect(next.serverDownloadUrl).toBe("https://server.example.com/dl");
    expect(next.isSingleFile).toBe(false);
  });

  it("should keep failedUploads at 0 for a clean completion (renders unchanged)", () => {
    const next = applyServerModeMessage(
      initialServerModeState,
      "status.complete",
      {
        downloadUrl: "https://server.example.com/dl",
        isSingleFile: true,
        failedCount: 0,
      },
    );
    expect(next.phase).toBe("ready");
    expect(next.failedUploads).toBe(0);
  });

  it("should keep the previous failedUploads when status.complete omits failedCount", () => {
    const withFailures = applyServerModeMessage(
      initialServerModeState,
      "status.complete",
      { failedCount: 3 },
    );
    const again = applyServerModeMessage(withFailures, "status.complete", {
      downloadUrl: "https://server.example.com/dl2",
    });
    expect(again.failedUploads).toBe(3);
    expect(again.serverDownloadUrl).toBe("https://server.example.com/dl2");
  });

  // -----------------------------------------------------------------------
  // D1 — terminal cancelled phase + D2 additive archiveWarning
  // (archive-warning-and-replace-fixes, download-ux-feedback delta)
  // -----------------------------------------------------------------------

  it("should transition to cancelled on status.cancelled carrying the salvaged URL", () => {
    // Stop salvage: the background emits status.serverDownloadReady (the
    // probe found the archive) then status.cancelled — the URL must
    // survive into the terminal cancelled phase.
    const salvaged = applyServerModeMessage(
      initialServerModeState,
      "status.serverDownloadReady",
      {
        downloadUrl: "https://server.example.com/api/v1/sessions/s1/download",
        serverSessionId: "sess-s1",
      },
    );
    const next = applyServerModeMessage(salvaged, "status.cancelled", {
      serverSessionId: "sess-s1",
    });
    expect(next.phase).toBe("cancelled");
    expect(next.serverDownloadUrl).toBe(
      "https://server.example.com/api/v1/sessions/s1/download",
    );
    expect(next.serverSessionId).toBe("sess-s1");
  });

  it("should transition to cancelled with no URL when the stop happened before the server produced one", () => {
    const uploading = applyServerModeMessage(
      initialServerModeState,
      "status.scrapeComplete",
    );
    const next = applyServerModeMessage(uploading, "status.cancelled", {
      serverSessionId: "sess-s2",
    });
    expect(next.phase).toBe("cancelled");
    expect(next.serverDownloadUrl).toBeNull();
  });

  it("should never terminate a stop as ready — cancellation is not success", () => {
    const salvaged = applyServerModeMessage(
      initialServerModeState,
      "status.serverDownloadReady",
      { downloadUrl: "https://server.example.com/dl" },
    );
    const next = applyServerModeMessage(salvaged, "status.cancelled", {});
    expect(next.phase).not.toBe("ready");
    expect(next.phase).toBe("cancelled");
  });

  it("should stay cancelled when a late progress push replays after the stop", () => {
    const cancelled = applyServerModeMessage(
      initialServerModeState,
      "status.cancelled",
      {},
    );
    const replayed = applyServerModeMessage(
      cancelled,
      "status.uploadProgress",
      {
        completed: 5,
        total: 20,
      },
    );
    expect(replayed.phase).toBe("cancelled");
  });

  it("should NOT enter a terminal phase when serverDownloadReady arrives mid-run", () => {
    // The self-healing mid-run URL (assembly still polling) must never
    // produce the terminal cancelled phase on its own.
    const assembling = applyServerModeMessage(
      initialServerModeState,
      "status.assemblingServer",
    );
    const next = applyServerModeMessage(
      assembling,
      "status.serverDownloadReady",
      {
        downloadUrl: "https://server.example.com/mid",
        serverSessionId: "sess-m",
      },
    );
    expect(next.phase).toBe("assembling");
    expect(next.phase).not.toBe("cancelled");
    expect(next.serverDownloadUrl).toBe("https://server.example.com/mid");
  });

  it("should store archiveWarning from status.complete", () => {
    const next = applyServerModeMessage(
      initialServerModeState,
      "status.complete",
      {
        downloadUrl: "https://server.example.com/dl",
        failedCount: 0,
        archiveWarning: "3 resources missing from the archive",
      },
    );
    expect(next.phase).toBe("ready");
    expect(next.archiveWarning).toBe("3 resources missing from the archive");
  });

  it("should store archiveWarning from status.serverDownloadReady without changing phase", () => {
    const assembling = applyServerModeMessage(
      initialServerModeState,
      "status.assemblingServer",
    );
    const next = applyServerModeMessage(
      assembling,
      "status.serverDownloadReady",
      {
        downloadUrl: "https://server.example.com/dl",
        archiveWarning: "integrity warning",
      },
    );
    expect(next.phase).toBe("assembling");
    expect(next.archiveWarning).toBe("integrity warning");
  });

  it("should keep the previous archiveWarning when the option is absent", () => {
    const warned = applyServerModeMessage(
      initialServerModeState,
      "status.serverDownloadReady",
      { downloadUrl: "https://server.example.com/dl", archiveWarning: "kept" },
    );
    const next = applyServerModeMessage(warned, "status.complete", {
      failedCount: 0,
    });
    expect(next.archiveWarning).toBe("kept");
  });

  it("should keep archiveWarning null for a clean session (no warning option ever)", () => {
    const next = applyServerModeMessage(
      initialServerModeState,
      "status.complete",
      {
        downloadUrl: "https://server.example.com/dl",
        failedCount: 0,
      },
    );
    expect(next.phase).toBe("ready");
    expect(next.archiveWarning).toBeNull();
  });

  it("should default archiveWarning to null in initial state", () => {
    expect(initialServerModeState.archiveWarning).toBeNull();
  });

  // -----------------------------------------------------------------------
  // Unknown message
  // -----------------------------------------------------------------------

  it("should return unchanged state for unknown message keys", () => {
    const scraping = applyServerModeMessage(
      initialServerModeState,
      "status.scraping",
    );
    const next = applyServerModeMessage(scraping, "status.unknownMessage");
    expect(next).toEqual(scraping);
  });

  it("should return unchanged state for empty message key", () => {
    const next = applyServerModeMessage(initialServerModeState, "");
    expect(next).toEqual(initialServerModeState);
  });
});
