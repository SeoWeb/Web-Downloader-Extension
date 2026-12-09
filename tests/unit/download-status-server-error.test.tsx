/**
 * @vitest-environment jsdom
 *
 * Honest server-error state (extension-upgrade-cloud-mode-ux D2 / task 2.7).
 *
 * (a) Each server-error reason renders its reason-specific message and a
 *     single Retry button — never a "Download locally" action or the
 *     local-mode warning.
 * (b) A legacy `status.serverError` push that still carries
 *     `canFallback: true` (pre-update background) renders the same
 *     Retry-only state — the panel ignores unknown payload fields.
 * (c) The download-core server-error pushes carry NO `canFallback` /
 *     `fallbackUrl` key — asserted on the actual push payloads by driving
 *     downloadResources with a failing server (same harness as
 *     download-core-stop-cancel.test.ts).
 *
 * Rendering resolves through the REAL en.json like
 * download-status-stopped-archive.test.tsx.
 */

import { act } from "react";
import { createRoot } from "react-dom/client";
import { beforeEach, describe, expect, it, vi } from "vitest";
import en from "../../src/i18n/locales/en.json";
import { DownloadStatus } from "../../src/sidepanel/components/DownloadStatus";
import {
  applyServerModeMessage,
  initialServerModeState,
  type ServerModeState,
} from "../../src/sidepanel/server-mode-state";

// ---------------------------------------------------------------------------
// i18n mock — resolve through the REAL en.json (flat dotted key → nested
// translation map), falling back to the raw key, exactly how i18next does.
// ---------------------------------------------------------------------------

const translation = (en as { translation: Record<string, unknown> })
  .translation;

function resolveKey(key: string): unknown {
  return key
    .split(".")
    .reduce<unknown>(
      (acc, part) =>
        acc !== null && typeof acc === "object"
          ? (acc as Record<string, unknown>)[part]
          : undefined,
      translation,
    );
}

vi.mock("react-i18next", () => ({
  useTranslation: () => ({
    t: (key: string, defaultValueOrOptions?: unknown) => {
      const value = resolveKey(key);
      if (typeof value === "string") return value;
      if (typeof defaultValueOrOptions === "string") {
        return defaultValueOrOptions;
      }
      return key;
    },
  }),
}));

// DownloadStatus → common/chrome → background/message → background/
// download-core → cleanupHandlers touches chrome.runtime at module scope.
vi.mock("../../src/common/chrome", () => ({
  sendMessage: vi.fn(async () => {}),
}));

// React 19 requires this flag for act() outside its own test renderer.
(globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;

// ---------------------------------------------------------------------------
// Render harness (createRoot + act, per download-status-stopped-archive)
// ---------------------------------------------------------------------------

function renderUi(ui: React.ReactElement) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => {
    root.render(ui);
  });
  const queryButtons = () => Array.from(container.querySelectorAll("button"));
  const findButtonByText = (text: string) =>
    queryButtons().find((b) => b.textContent?.includes(text)) ?? null;
  const click = (el: Element) =>
    act(() => {
      el.dispatchEvent(
        new MouseEvent("click", { bubbles: true, cancelable: true }),
      );
    });
  return {
    container,
    queryButtons,
    findButtonByText,
    click,
    unmount: () =>
      act(() => {
        root.unmount();
      }),
  };
}

function baseState(overrides: Partial<ServerModeState>): ServerModeState {
  return {
    ...initialServerModeState,
    ...overrides,
  };
}

function renderServerMode(state: ServerModeState, extra?: Partial<any>) {
  return renderUi(
    <DownloadStatus
      tabId={1}
      isScraping={false}
      isScrapingLinkedPages={false}
      isPaused={false}
      action={null}
      downloadResponse={null}
      setIsPaused={() => {}}
      serverModeState={state}
      {...extra}
    />,
  );
}

/** The strings the removed fallback UI used to render — never again. */
const REMOVED_STRINGS = [
  "Download locally",
  "Falling back to local mode",
] as const;

function expectRetryOnly(
  harness: ReturnType<typeof renderUi>,
  onRetryServer: vi.Mock,
) {
  const { container, queryButtons, findButtonByText, click, unmount } = harness;

  // Exactly one action — the Retry button.
  const retry = findButtonByText(resolveKey("status.retryServer") as string);
  expect(retry).not.toBeNull();
  expect(queryButtons()).toHaveLength(1);
  click(retry!);
  expect(onRetryServer).toHaveBeenCalledTimes(1);

  // The removed fallback affordances never render.
  for (const removed of REMOVED_STRINGS) {
    expect(container.textContent).not.toContain(removed);
  }
  // The raw key of the removed button never leaks either.
  expect(container.textContent).not.toContain("status.downloadLocally");
  expect(container.textContent).not.toContain("status.localFallbackWarning");

  unmount();
}

// ---------------------------------------------------------------------------
// (a) Every reason renders its message + Retry — never the fallback UI
// ---------------------------------------------------------------------------

describe("DownloadStatus server-error state is Retry-only (D2)", () => {
  beforeEach(() => {
    document.body.innerHTML = "";
  });

  it.each([
    {
      name: "server_unavailable",
      state: baseState({
        phase: "failed",
        serverError: {
          error: "Connection refused",
          reason: "server_unavailable",
        },
      }),
      messageKey: "status.serverUnavailable",
    },
    {
      name: "assembly_failed",
      state: baseState({
        phase: "failed",
        serverError: {
          error: "Assembly crashed",
          reason: "assembly_failed",
        },
      }),
      messageKey: "status.assemblyFailed",
    },
    {
      name: "auth_failed",
      state: baseState({
        phase: "failed",
        serverError: { error: "API key rejected", reason: "auth_failed" },
      }),
      messageKey: "status.authFailed",
    },
  ])(
    "renders the reason message + Retry for $name — no local fallback",
    ({ state, messageKey }) => {
      const onRetryServer = vi.fn();
      const harness = renderServerMode(state, { onRetryServer });

      expect(harness.container.textContent).toContain(
        resolveKey(messageKey) as string,
      );
      // The one-line server-processing disclosure sits under the error.
      expect(harness.container.textContent).toContain(
        resolveKey("status.serverProcessedHint") as string,
      );
      expectRetryOnly(harness, onRetryServer);
    },
  );

  it("renders the timeout message + Retry for the timeout phase — no local fallback", () => {
    const onRetryServer = vi.fn();
    const harness = renderServerMode(
      baseState({
        phase: "timeout",
        serverError: {
          error: "Assembly took too long",
          reason: "assembly_timeout",
        },
      }),
      { onRetryServer },
    );

    expect(harness.container.textContent).toContain(
      resolveKey("status.assemblyTimeout") as string,
    );
    expect(harness.container.textContent).toContain(
      resolveKey("status.serverProcessedHint") as string,
    );
    expectRetryOnly(harness, onRetryServer);
  });
});

// ---------------------------------------------------------------------------
// (b) A legacy push with canFallback: true still renders Retry only
// ---------------------------------------------------------------------------

describe("legacy serverError push with canFallback (D2)", () => {
  beforeEach(() => {
    document.body.innerHTML = "";
  });

  it("ignores the legacy canFallback field and renders Retry only", () => {
    const onRetryServer = vi.fn();
    // The panel's ACTUAL processing of the pushed payload — the state
    // machine must drop the unknown fields instead of flipping the UI
    // into the removed fallback mode.
    const state = applyServerModeMessage(
      initialServerModeState,
      "status.serverError",
      {
        error: "Connection refused",
        canFallback: true,
        fallbackUrl: "https://server.example.com/legacy.zip",
        reason: "server_unavailable",
      },
    );
    expect(state.serverError).toEqual({
      error: "Connection refused",
      reason: "server_unavailable",
    });

    const harness = renderServerMode(state, { onRetryServer });
    expect(harness.container.textContent).toContain(
      resolveKey("status.serverUnavailable") as string,
    );
    expectRetryOnly(harness, onRetryServer);
  });
});

// ---------------------------------------------------------------------------
// (c) download-core server-error pushes carry no canFallback key
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// Hoisted state shared with the vi.mock factories below (factories run at
// import time — plain module consts would be in the TDZ).
// ---------------------------------------------------------------------------

const queueHolder = vi.hoisted(() => ({ current: null as any }));
const handlerMock = vi.hoisted(() => ({
  downloadWithFallback: vi.fn(),
}));

// The flow's collaborators are replaced — downloadResources itself runs for
// real so the ACTUAL pushed payloads are asserted (same harness as
// download-core-stop-cancel.test.ts).
vi.mock("../../src/background/cleanupHandlers", () => ({
  cleanupAfterDownload: vi.fn(async () => {}),
}));

vi.mock("../../src/background/download-checkpoint", () => ({
  writeCheckpoint: vi.fn(async () => {}),
  updateCheckpointPhase: vi.fn(),
  updateCheckpointResourceUrls: vi.fn(async () => {}),
  clearCheckpoint: vi.fn(async () => {}),
  pauseCheckpoint: vi.fn(async () => {}),
  restoreCheckpointPhase: vi.fn(async () => {}),
}));

vi.mock("../../src/background/download-utils", () => ({
  performInitialCleanup: vi.fn(async () => {}),
}));

vi.mock("../../src/background/resources", () => ({
  getResources: vi.fn(() => ({
    images: ["https://fixture.test/a.png"],
    css: [],
    js: [],
    links: [],
    documents: [],
    text: "",
  })),
}));

vi.mock("../../src/background/download-processors", () => ({
  processImages: vi.fn(
    async () => new Map([["https://fixture.test/a.png", "images/a.png"]]),
  ),
  processAssets: vi.fn(async () => new Map()),
  processDocuments: vi.fn(async () => new Map()),
  mergeFilenameMaps: (...maps: Array<Map<string, string> | undefined>) => {
    const merged = new Map<string, string>();
    for (const map of maps) {
      if (!map) continue;
      for (const [k, v] of map) merged.set(k, v);
    }
    return merged;
  },
}));

vi.mock("../../src/background/linked-page-scraper", () => ({
  LinkedPageScraper: class {},
}));

vi.mock("../../src/background/storage/server-storage-adapter", () => ({
  ServerStorageAdapter: class {
    setSessionId() {}
    getUploadQueue() {
      return queueHolder.current;
    }
  },
}));

// The error classes MUST be the same objects download-core instanceof-checks
// against — they come from this shared mock.
vi.mock("../../src/background/server-client", () => {
  class ServerUnavailableError extends Error {
    constructor(message = "server unavailable") {
      super(message);
      this.name = "ServerUnavailableError";
    }
  }
  class AuthenticationError extends Error {
    constructor(message = "auth failed") {
      super(message);
      this.name = "AuthenticationError";
    }
  }
  class AssemblyTimeoutError extends Error {
    constructor(message = "assembly timeout") {
      super(message);
      this.name = "AssemblyTimeoutError";
    }
  }
  class HttpError extends Error {
    statusCode: number;
    errorCode?: string;
    constructor(message: string, statusCode: number, errorCode?: string) {
      super(message);
      this.name = "HttpError";
      this.statusCode = statusCode;
      this.errorCode = errorCode;
    }
  }
  return {
    serverClient: {
      baseUrl: "https://server.example.com",
      createSession: vi.fn(async () => "sess-server-error"),
      uploadHtmlChunk: vi.fn(async () => undefined),
      uploadFilenameMap: vi.fn(async () => undefined),
      uploadContent: vi.fn(async () => undefined),
      uploadPageContent: vi.fn(async () => ({ api_version: "v1" })),
      scrapeComplete: vi.fn(async () => undefined),
      finalizeSession: vi.fn(async () => undefined),
      getSessionStatus: vi.fn(),
    },
    assertSecureBaseUrl: vi.fn(),
    upgradeInsecureServerUrl: vi.fn((url: string) => url),
    ServerUnavailableError,
    AuthenticationError,
    AssemblyTimeoutError,
    HttpError,
  };
});

vi.mock("../../src/background/upload-queue", () => ({
  UploadQueue: class {},
}));

vi.mock("../../src/background/server-download", () => ({
  getServerDownloadHandler: vi.fn(() => ({
    downloadWithFallback: handlerMock.downloadWithFallback,
  })),
  AssemblyFailedError: class extends Error {},
}));

vi.mock("../../src/background/scraper-state", () => ({
  setCurrentScraper: vi.fn(),
  stopScraping: vi.fn(),
}));

vi.mock("../../src/background/message", () => ({
  setActiveServerSession: vi.fn(),
  getActiveServerSessionId: vi.fn(() => null),
  hasStreamedHtmlChunks: vi.fn(() => false),
}));

vi.mock("../../src/common/storage/filterStorage", () => ({
  loadFilterOptions: vi.fn(async () => ({})),
}));

import { downloadResources } from "../../src/background/download-core";
import {
  ServerUnavailableError,
  AssemblyTimeoutError,
  serverClient,
} from "../../src/background/server-client";
import type { FilterOptions } from "../../src/types/filterTypes";

// createKeepalivePort needs chrome.runtime.connect (setup.cjs provides the
// storage areas).
(globalThis.chrome as { runtime?: unknown }).runtime = {
  connect: () => ({
    onMessage: { addListener: () => {} },
    onDisconnect: { addListener: () => {} },
    postMessage: () => {},
    disconnect: () => {},
  }),
};

function sc(method: string): vi.Mock {
  return (serverClient as any)[method] as vi.Mock;
}

function makeAutoQueue() {
  return {
    onProgress: null as any,
    onSessionFull: null as any,
    cancel: vi.fn(),
    getResourceCount: vi.fn(() => 1),
    getResourceUrls: vi.fn(() => [] as string[]),
    isSessionFull: vi.fn(() => false),
    isCancelled: vi.fn(() => false),
    getProgress: vi.fn(() => ({
      completedCount: 1,
      failedCount: 0,
      totalCount: 1,
      bytesUploaded: 128,
      totalBytes: 1024,
    })),
    waitForAll: vi.fn(() => Promise.resolve()),
  };
}

function runDownload(tabId: number, options: Partial<FilterOptions> = {}) {
  const sendMessage = vi.fn();
  const flow = downloadResources(
    "<html><body>fixture</body></html>",
    "https://fixture.test/page.html",
    { downloadHTML: true, ...options } as FilterOptions,
    sendMessage,
    undefined,
    tabId,
  );
  return { flow, sendMessage };
}

beforeEach(() => {
  vi.clearAllMocks();
  // Per-test stubs must not leak across tests (mockRejectedValue survives
  // clearAllMocks — reset the implementations the tests override, then
  // restore the baseline session id).
  sc("getSessionStatus").mockReset();
  sc("createSession").mockReset();
  sc("createSession").mockResolvedValue("sess-server-error");
  handlerMock.downloadWithFallback.mockReset();
  queueHolder.current = null;
});

describe("download-core server-error pushes carry no fallback fields (D2)", () => {
  it("session-creation failure pushes status.serverError without canFallback/fallbackUrl", async () => {
    sc("createSession").mockRejectedValue(
      new ServerUnavailableError("Connection refused"),
    );

    const { flow, sendMessage } = runDownload(41);
    await flow;

    const serverErrors = sendMessage.mock.calls
      .map((c) => c[0])
      .filter((m: any) => m?.key === "status.serverError");
    expect(serverErrors.length).toBeGreaterThan(0);
    for (const msg of serverErrors) {
      expect(msg.options).toEqual({
        error: "Connection refused",
        errorCode: "network",
        reason: "server_unavailable",
      });
      expect(msg.options).not.toHaveProperty("canFallback");
      expect(msg.options).not.toHaveProperty("fallbackUrl");
    }
  });

  it("assembly-timeout failure pushes status.serverError without canFallback/fallbackUrl", async () => {
    queueHolder.current = makeAutoQueue();
    handlerMock.downloadWithFallback.mockRejectedValue(
      new AssemblyTimeoutError("Assembly took too long"),
    );

    const { flow, sendMessage } = runDownload(42, { downloadImages: true });
    await flow;

    const serverErrors = sendMessage.mock.calls
      .map((c) => c[0])
      .filter((m: any) => m?.key === "status.serverError");
    // The main-path catch reports the typed reason…
    const typed = serverErrors.find(
      (m: any) => m.options?.reason === "assembly_timeout",
    );
    expect(typed).toBeDefined();
    expect(typed.options).toEqual({
      error: "Assembly took too long",
      errorCode: "timeout",
      reason: "assembly_timeout",
    });
    // …and NO push anywhere reintroduces the removed fallback fields.
    for (const msg of serverErrors) {
      expect(msg.options).not.toHaveProperty("canFallback");
      expect(msg.options).not.toHaveProperty("fallbackUrl");
    }
    // The removed fallback-offer key is never pushed either.
    expect(
      sendMessage.mock.calls.some(
        (c: any[]) => c[0]?.key === "status.serverFallbackOffer",
      ),
    ).toBe(false);
  });

  it("429 session_limit_exceeded gets its own message and does NOT trigger memory cleanup", async () => {
    const { HttpError } = await import("../../src/background/server-client");
    const { memoryManager } = await import("../../src/utils/MemoryManager");
    const cleanup = vi
      .spyOn(memoryManager, "forceCleanup")
      .mockResolvedValue(undefined as any);
    sc("createSession").mockRejectedValue(
      new (HttpError as any)(
        "createSession: 429 — session_limit_exceeded",
        429,
        "session_limit_exceeded",
      ),
    );

    const { flow, sendMessage } = runDownload(43);
    await flow;

    const keys = sendMessage.mock.calls.map((c) => c[0]?.key);
    expect(keys).toContain("status.sessionLimitExceeded");
    expect(keys).not.toContain("status.memoryLimitError");
    expect(keys).not.toContain("status.memoryCleanupPerformed");
    expect(cleanup).not.toHaveBeenCalled();
    cleanup.mockRestore();
  });
});
