/**
 * @vitest-environment jsdom
 *
 * Cloud sign-in must never lock out the download form
 * (extension-upgrade-cloud-mode-ux D1 / tasks 1.1, 1.3, 1.4, 1.7).
 *
 * Pinned here, through the real MainContent branching + real gate helper
 * (src/sidepanel/auth-gating.ts) + real store + real components:
 *
 * (a) Cloud ON with `isAuthenticated: undefined` renders the Filter —
 *     never the auth form — with the toggle showing "Checking sign-in…".
 * (b) Cloud ON with `isAuthenticated: false` renders the auth form, and
 *     "Continue without PagePocket" turns cloud OFF and returns the Filter.
 * (c) The announcement's "Get started" followed by the auth form leaves
 *     the download form reachable in ONE click (via the opt-out).
 * (d) A transient (network) failure during auth init sets
 *     `authUnreachable`, keeps the Filter in front with the amber banner,
 *     and the banner's Retry re-runs auth init. A 401 is definitive — no
 *     banner, the auth form shows instead.
 *
 * Since extension-auth-and-queue-reliability D1 the panel never drives the
 * client's refresh/restore paths itself: token refresh and keep-signed-in
 * restore run in the BACKGROUND service worker, and the store asks for a
 * token via the PAGEPOCKET_GET_ACCESS_TOKEN message, whose structured
 * reply ({accessToken,…} | {error: "auth"|"transient"}) these tests script
 * (same mock as pagepocket-store-init.test.ts).
 *
 * Same harness as server-service-health.test.tsx / filter-text-only.test.tsx:
 * react-dom/client + act, no @testing-library, i18n resolved through the
 * REAL en.json, filter store mocked (its internals are covered elsewhere).
 */

import { act } from "react";
import { createRoot } from "react-dom/client";
import { beforeEach, describe, expect, it, vi } from "vitest";
import en from "../../src/i18n/locales/en.json";
import { messageActions } from "../../src/common/message";

// ---------------------------------------------------------------------------
// i18n mock — resolve through the REAL en.json (flat dotted key → nested
// translation map), falling back to the raw key.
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

// ---------------------------------------------------------------------------
// Heavy background graph kept out (same pattern as filter-text-only.test.tsx):
// pagepocketStore → client/message → common/chrome → background/message →
// background/jobs → download.ts registers chrome.downloads listeners the
// jsdom chrome mock cannot satisfy.
// ---------------------------------------------------------------------------

vi.mock("../../src/background/jobs", () => ({
  scrollDownAndScrape: vi.fn(),
  startDownload: vi.fn(),
}));
vi.mock("../../src/background/download-core", () => ({
  resumeServerDownload: vi.fn(),
  resumeFromParkedScrape: vi.fn(),
  finalizeParkedDownload: vi.fn(),
}));

// ---------------------------------------------------------------------------
// (extension-auth-and-queue-reliability D1 / task 1.2) initializeFromStorage
// no longer calls the client's refresh/restore paths directly — it asks the
// service worker via the PAGEPOCKET_GET_ACCESS_TOKEN message. The mock
// below scripts the worker's structured reply for each scenario; without
// it the store's message call would reject in jsdom (setup.cjs has no
// chrome.runtime) and every init would land in authUnreachable.
// ---------------------------------------------------------------------------
const sendMessageToBackgroundMock = vi.fn();

vi.mock("../../src/client/message", () => ({
  sendMessageToBackground: (...args: unknown[]) =>
    sendMessageToBackgroundMock(...args),
}));

// ---------------------------------------------------------------------------
// pagepocket-client — the client mocks are kept ONLY to assert the panel
// NEVER drives them itself (the worker owns refresh/restore now).
// ---------------------------------------------------------------------------

const refreshTokenMock = vi.fn();
const logoutMock = vi.fn();

vi.mock("../../src/background/pagepocket-client", async (importOriginal) => {
  const actual =
    await importOriginal<
      typeof import("../../src/background/pagepocket-client")
    >();
  return {
    ...actual,
    pagepocketClient: {
      refreshToken: (...args: unknown[]) => refreshTokenMock(...args),
      logout: (...args: unknown[]) => logoutMock(...args),
    },
  };
});

vi.mock("../../src/background/cloud-binding", () => ({
  linkCloudAccount: vi.fn(),
  clearCloudBinding: vi.fn(async () => {}),
  clearServerBinding: vi.fn(async () => {}),
  restoreCloudBindingFromLocal: vi.fn(async () => {}),
}));

// Heading pulls the language switcher, which needs a live i18n instance —
// irrelevant here, stubbed out.
vi.mock("../../src/components/Heading", () => ({
  default: () => <div data-testid="heading" />,
}));

// ---------------------------------------------------------------------------
// Filter's own store is mocked (its storage internals are covered in the
// filter-* suites); the REAL Filter component renders, including the
// PagePocketToggle and the D1 unreachable banner.
// ---------------------------------------------------------------------------

vi.mock("../../src/stores/filterStore", () => ({
  useFilterStore: () => ({
    options: {
      downloadHTML: true,
      downloadImages: true,
      downloadLinks: false,
      downloadAssets: true,
      downloadContentAsText: false,
      downloadContentAsMarkdown: false,
      downloadDocuments: true,
      singleFile: false,
      alwaysAskWhereToSave: true,
    },
    isLoading: false,
    isInitialized: true,
    hasStorageError: false,
    storageErrorMessage: null,
    setFilterOption: vi.fn(),
    setAllOptions: vi.fn(),
    resetToDefaults: vi.fn(),
    initializeFromStorage: vi.fn(async () => {}),
    clearStorageError: vi.fn(),
    hasAnyContentSelected: () => true,
    isValidConfiguration: () => true,
  }),
}));

// ---------------------------------------------------------------------------
// chrome.storage — setup.cjs provides storage.local (with _store). Add the
// session area + onChanged BEFORE importing the component tree, and extend
// local.get with the callback form (PagePocketAnnouncement uses it).
// ---------------------------------------------------------------------------

const sessionStore: Record<string, unknown> = {};

function localStore(): Record<string, unknown> {
  return (globalThis.chrome?.storage?.local?._store ?? {}) as Record<
    string,
    unknown
  >;
}

if (typeof globalThis.chrome?.storage === "object") {
  const storageArea = globalThis.chrome.storage as Record<string, unknown>;
  const localArea = storageArea.local as {
    get: (...args: unknown[]) => Promise<Record<string, unknown>>;
  };
  const promiseGet = localArea.get.bind(localArea);
  localArea.get = async (...args: unknown[]) => {
    const result = await promiseGet(args[0]);
    const callback = args[1];
    if (typeof callback === "function") callback(result);
    return result;
  };
  storageArea.session = {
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
  storageArea.onChanged = {
    addListener: vi.fn(),
    removeListener: vi.fn(),
  };
}

const { default: Filter } = await import("../../src/components/Filter");
const { MainContent } =
  await import("../../src/sidepanel/components/MainContent");
const { PagePocketAnnouncement } =
  await import("../../src/components/PagePocketAnnouncement");
const { usePagePocketStore } = await import("../../src/stores/pagepocketStore");
const { shouldShowAuthForm } = await import("../../src/sidepanel/auth-gating");
const { PAGEPOCKET_AUTH_STORAGE_KEY, PAGEPOCKET_CLOUD_ENABLED_KEY } =
  await import("../../src/types/authTypes");

// React 19 requires this flag for act() outside its own test renderer.
(globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;

// jsdom has no ResizeObserver; Radix Checkbox mounts one for its
// bubble-input when rendered inside a form (PagePocketAuth's form does).
if (typeof globalThis.ResizeObserver === "undefined") {
  globalThis.ResizeObserver = class ResizeObserverStub {
    observe(): void {}
    unobserve(): void {}
    disconnect(): void {}
  } as unknown as typeof ResizeObserver;
}

// ---------------------------------------------------------------------------
// Render harness (createRoot + act, per server-service-health.test.tsx)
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

/** Let the lazy Filter import + mount effects settle. */
async function flush() {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();
  });
}

/**
 * The exact wiring sidepanel.tsx uses: store state → shouldShowAuthForm →
 * MainContent's showAuthForm prop. Real Filter / PagePocketAuth render
 * inside MainContent's lazy + auth branches.
 */
function GateHarness({ isScraping = false }: { isScraping?: boolean }) {
  const { cloudStorageEnabled, isAuthenticated, authUnreachable } =
    usePagePocketStore();
  return (
    <MainContent
      messages={[]}
      tabId={1}
      isScraping={isScraping}
      isScrapingLinkedPages={false}
      action={null}
      downloadResponse={null}
      onClickStartDownload={() => {}}
      tabUrl="https://fixture.test/page.html"
      showAuthForm={shouldShowAuthForm({
        cloudStorageEnabled,
        isAuthenticated,
        isScraping,
        authUnreachable,
      })}
    />
  );
}

const START_DOWNLOAD_TEXT = resolveKey("filter.startDownload") as string;
const CONTINUE_WITHOUT_TEXT = resolveKey(
  "pagepocketAuth.continueWithout",
) as string;
const CHECKING_SIGN_IN_TEXT = resolveKey(
  "pagepocketToggle.checkingSignIn",
) as string;
const SIGN_IN_UNREACHABLE_TEXT = resolveKey(
  "pagepocketToggle.signInUnreachable",
) as string;
const LOGIN_REQUIRED_TEXT = resolveKey("filter.cloudLoginRequired") as string;
const BANNER_TEXT = resolveKey("pagepocketToggle.unreachableBanner") as string;
const RETRY_AUTH_TEXT = resolveKey("pagepocketToggle.retryAuth") as string;
const CONFIGURATION_TEXT = resolveKey("filter.configuration") as string;
const GET_STARTED_TEXT = resolveKey(
  "pagepocketAnnouncement.getStarted",
) as string;
// (google-only-auth) The auth card's only sign-in action + stale-client note.
const CONTINUE_WITH_GOOGLE_TEXT = resolveKey(
  "filter.cloudContinueWithGoogle",
) as string;
const GOOGLE_ONLY_NOTE_TEXT = resolveKey(
  "filter.cloudGoogleOnlyNote",
) as string;

/** Seed the store to a given gating scenario. */
function seedStore(
  state: Partial<{
    cloudStorageEnabled: boolean;
    isAuthenticated: boolean | undefined;
    authUnreachable: boolean;
  }>,
): void {
  usePagePocketStore.setState({
    cloudStorageEnabled: false,
    isAuthenticated: undefined,
    authUser: null,
    isAuthLoading: false,
    authUnreachable: false,
    authInitPromise: null,
    ...state,
  });
}

beforeEach(() => {
  document.body.innerHTML = "";
  refreshTokenMock.mockReset();
  logoutMock.mockReset();
  // Default reply for the mount-triggered initializeFromStorage calls
  // (Filter / PagePocketAuth / PagePocketAnnouncement all init on mount):
  // the worker reports "definitively signed out, nothing to restore" —
  // which keeps the seeded `isAuthenticated: false` intact. Tests that
  // need another outcome override this in their body.
  sendMessageToBackgroundMock.mockReset();
  sendMessageToBackgroundMock.mockResolvedValue({
    error: "auth",
    message: "No refresh token available",
  });
  seedStore({});
  Object.keys(sessionStore).forEach((k) => delete sessionStore[k]);
  const local = localStore();
  Object.keys(local).forEach((k) => delete local[k]);
});

// ---------------------------------------------------------------------------
// The gate itself (task 1.1) — truth table
// ---------------------------------------------------------------------------

describe("shouldShowAuthForm (D1 gate)", () => {
  const base = {
    cloudStorageEnabled: true,
    isAuthenticated: false,
    isScraping: false,
    authUnreachable: false,
  };

  it("shows the auth form only for a KNOWN false sign-in state", () => {
    expect(shouldShowAuthForm(base)).toBe(true);
  });

  it("never shows it while the auth state is unknown (undefined)", () => {
    expect(shouldShowAuthForm({ ...base, isAuthenticated: undefined })).toBe(
      false,
    );
  });

  it("never shows it while PagePocket is unreachable", () => {
    expect(shouldShowAuthForm({ ...base, authUnreachable: true })).toBe(false);
  });

  it("never shows it mid-scraping", () => {
    expect(shouldShowAuthForm({ ...base, isScraping: true })).toBe(false);
  });

  it("never shows it when cloud mode is off", () => {
    expect(shouldShowAuthForm({ ...base, cloudStorageEnabled: false })).toBe(
      false,
    );
  });
});

// ---------------------------------------------------------------------------
// (a) Cloud ON + unknown auth → Filter, with "Checking sign-in…" toggle
// ---------------------------------------------------------------------------

describe("auth gating in the panel (D1 / task 1.7a)", () => {
  it("cloud ON with isAuthenticated undefined renders the Filter, not the auth form", async () => {
    localStore()[PAGEPOCKET_CLOUD_ENABLED_KEY] = true;
    // Auth init in flight (the worker token request never resolves) →
    // isAuthenticated stays unknown.
    sendMessageToBackgroundMock.mockImplementation(() => new Promise(() => {}));
    seedStore({ cloudStorageEnabled: true, isAuthenticated: undefined });

    const ui = renderUi(<GateHarness />);
    await flush();

    expect(ui.container.textContent).toContain(START_DOWNLOAD_TEXT);
    expect(ui.container.textContent).not.toContain(CONTINUE_WITHOUT_TEXT);

    // Expand the advanced section: the toggle shows the checking status —
    // NOT the old "login required" (the state is unknown, not false).
    const configButton = ui.findButtonByText(CONFIGURATION_TEXT);
    expect(configButton).not.toBeNull();
    ui.click(configButton!);
    await flush();

    expect(ui.container.textContent).toContain(CHECKING_SIGN_IN_TEXT);
    expect(ui.container.textContent).not.toContain(LOGIN_REQUIRED_TEXT);

    ui.unmount();
  });
});

// ---------------------------------------------------------------------------
// (b) Cloud ON + known false → auth form, opt-out returns the Filter
// ---------------------------------------------------------------------------

describe("opt-out via Continue without PagePocket (D1 / task 1.7b)", () => {
  it("cloud ON with isAuthenticated false renders the auth form; the opt-out turns cloud OFF and restores the Filter", async () => {
    localStore()[PAGEPOCKET_CLOUD_ENABLED_KEY] = true;
    seedStore({ cloudStorageEnabled: true, isAuthenticated: false });

    const ui = renderUi(<GateHarness />);
    await flush();

    expect(ui.container.textContent).toContain(CONTINUE_WITHOUT_TEXT);
    expect(ui.container.textContent).not.toContain(START_DOWNLOAD_TEXT);

    // (google-only-auth) The auth card shows ONLY the Google sign-in
    // action: no email/password/name inputs anywhere in the DOM, the
    // Google button and the stale-client note are visible.
    expect(ui.container.querySelectorAll("input")).toHaveLength(0);
    expect(ui.container.textContent).toContain(CONTINUE_WITH_GOOGLE_TEXT);
    expect(ui.container.textContent).toContain(GOOGLE_ONLY_NOTE_TEXT);

    const optOut = ui.findButtonByText(CONTINUE_WITHOUT_TEXT);
    expect(optOut).not.toBeNull();
    ui.click(optOut!);
    await flush();

    // The preference write landed in chrome.storage.local (§6.1)…
    expect(localStore()[PAGEPOCKET_CLOUD_ENABLED_KEY]).toBe(false);
    expect(usePagePocketStore.getState().cloudStorageEnabled).toBe(false);
    // …and the download form is back without any further click.
    expect(ui.container.textContent).toContain(START_DOWNLOAD_TEXT);
    expect(ui.container.textContent).not.toContain(CONTINUE_WITHOUT_TEXT);

    ui.unmount();
  });
});

// ---------------------------------------------------------------------------
// (c) Get started → auth form → one click back to the download form
// ---------------------------------------------------------------------------

describe("announcement funnel stays escapable (D1 / task 1.7c)", () => {
  it("Get started leads to the auth form, and one opt-out click restores the download form", async () => {
    seedStore({ cloudStorageEnabled: false, isAuthenticated: false });

    const ui = renderUi(
      <>
        <PagePocketAnnouncement />
        <GateHarness />
      </>,
    );
    await flush();

    // The funnel: "Get started" enables cloud mode…
    const getStarted = ui.findButtonByText(GET_STARTED_TEXT);
    expect(getStarted).not.toBeNull();
    ui.click(getStarted!);
    await flush();

    expect(usePagePocketStore.getState().cloudStorageEnabled).toBe(true);
    // …which (with a KNOWN false sign-in state) swaps in the auth form…
    expect(ui.container.textContent).toContain(CONTINUE_WITHOUT_TEXT);
    expect(ui.container.textContent).not.toContain(START_DOWNLOAD_TEXT);

    // …but the form is opt-out-able: ONE click returns the download form.
    const optOut = ui.findButtonByText(CONTINUE_WITHOUT_TEXT);
    expect(optOut).not.toBeNull();
    ui.click(optOut!);
    await flush();

    expect(ui.container.textContent).toContain(START_DOWNLOAD_TEXT);
    expect(usePagePocketStore.getState().cloudStorageEnabled).toBe(false);

    ui.unmount();
  });
});

// ---------------------------------------------------------------------------
// (d) Transient vs definitive auth-init failures
// ---------------------------------------------------------------------------

describe("authUnreachable banner (D1 / task 1.7d)", () => {
  it("a transient token error during init sets authUnreachable, keeps the Filter in front, and Retry re-runs the message init", async () => {
    localStore()[PAGEPOCKET_CLOUD_ENABLED_KEY] = true;
    // Expired session auth → init asks the service worker for a fresh
    // token via PAGEPOCKET_GET_ACCESS_TOKEN.
    sessionStore[PAGEPOCKET_AUTH_STORAGE_KEY] = {
      user: { id: "user-1", email: "u@x.io" },
      expiresAt: Math.floor(Date.now() / 1000) - 120,
    };
    // The worker classified the refresh failure (network offline) as
    // transient — the structured reply keeps every stored token.
    sendMessageToBackgroundMock.mockResolvedValue({
      error: "transient",
      message: "Network error: offline",
    });
    seedStore({ cloudStorageEnabled: true });

    await act(async () => {
      await usePagePocketStore.getState().initializeFromStorage();
    });

    const state = usePagePocketStore.getState();
    expect(state.authUnreachable).toBe(true);
    expect(state.isAuthenticated).toBeUndefined();
    // The panel asked the WORKER for a forced token and never drove the
    // client's refresh/restore paths itself.
    expect(sendMessageToBackgroundMock).toHaveBeenCalledWith(
      messageActions.PAGEPOCKET_GET_ACCESS_TOKEN,
      { forceRefresh: true },
    );
    expect(refreshTokenMock).not.toHaveBeenCalled();

    const ui = renderUi(<GateHarness />);
    await flush();
    // Drain the mount-triggered init (Filter's usePagePocket) so the
    // single-flight guard is idle before Retry starts a fresh round.
    await act(async () => {
      await usePagePocketStore.getState().authInitPromise;
    });

    // The Filter stays in front — no auth-form lockout — with the banner.
    expect(ui.container.textContent).toContain(START_DOWNLOAD_TEXT);
    expect(ui.container.textContent).toContain(BANNER_TEXT);
    expect(ui.container.textContent).not.toContain(CONTINUE_WITHOUT_TEXT);
    // The toggle no longer spins on "Checking sign-in…" forever.
    expect(ui.container.textContent).toContain(SIGN_IN_UNREACHABLE_TEXT);
    expect(ui.container.textContent).not.toContain(CHECKING_SIGN_IN_TEXT);

    // The banner's Retry re-runs auth initialization through the message
    // path (never a direct client refresh).
    const callsBeforeRetry = sendMessageToBackgroundMock.mock.calls.length;
    const retry = ui.findButtonByText(RETRY_AUTH_TEXT);
    expect(retry).not.toBeNull();
    ui.click(retry!);
    await flush();

    expect(sendMessageToBackgroundMock.mock.calls.length).toBeGreaterThan(
      callsBeforeRetry,
    );
    expect(sendMessageToBackgroundMock).toHaveBeenLastCalledWith(
      messageActions.PAGEPOCKET_GET_ACCESS_TOKEN,
      { forceRefresh: true },
    );
    // Still unreachable (the worker keeps reporting the transient error)
    // — banner stays honest.
    expect(usePagePocketStore.getState().authUnreachable).toBe(true);
    expect(ui.container.textContent).toContain(BANNER_TEXT);

    ui.unmount();
  });

  it("an auth-classified token reply is definitive — no banner, the auth form shows", async () => {
    localStore()[PAGEPOCKET_CLOUD_ENABLED_KEY] = true;
    sessionStore[PAGEPOCKET_AUTH_STORAGE_KEY] = {
      user: { id: "user-1", email: "u@x.io" },
      expiresAt: Math.floor(Date.now() / 1000) - 120,
    };
    // 401 from /auth/refresh: the worker reports the definitive verdict
    // in its structured reply (and already cleared both storage areas).
    sendMessageToBackgroundMock.mockResolvedValue({
      error: "auth",
      message: "Token refresh failed",
    });
    seedStore({ cloudStorageEnabled: true });

    await act(async () => {
      await usePagePocketStore.getState().initializeFromStorage();
    });

    const state = usePagePocketStore.getState();
    expect(state.authUnreachable).toBe(false);
    expect(state.isAuthenticated).toBe(false);
    // The verdict came from the worker's message reply, not a direct
    // client refresh in the panel.
    expect(sendMessageToBackgroundMock).toHaveBeenCalledWith(
      messageActions.PAGEPOCKET_GET_ACCESS_TOKEN,
      { forceRefresh: true },
    );
    expect(refreshTokenMock).not.toHaveBeenCalled();

    const ui = renderUi(<GateHarness />);
    await flush();

    expect(ui.container.textContent).toContain(CONTINUE_WITHOUT_TEXT);
    expect(ui.container.textContent).not.toContain(START_DOWNLOAD_TEXT);
    expect(ui.container.textContent).not.toContain(BANNER_TEXT);

    ui.unmount();
  });
});

// Filter is imported for type completeness (MainContent lazy-loads its own
// copy); keep a reference so the import is not flagged as unused.
void Filter;
