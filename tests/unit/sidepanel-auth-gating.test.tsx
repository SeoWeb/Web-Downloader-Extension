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
 * (d) A transient (network) failure during auth refresh sets
 *     `authUnreachable`, keeps the Filter in front with the amber banner,
 *     and the banner's Retry re-runs auth init. A 401 is definitive — no
 *     banner, the auth form shows instead.
 *
 * Same harness as server-service-health.test.tsx / filter-text-only.test.tsx:
 * react-dom/client + act, no @testing-library, i18n resolved through the
 * REAL en.json, filter store mocked (its internals are covered elsewhere).
 */

import { act } from "react";
import { createRoot } from "react-dom/client";
import { beforeEach, describe, expect, it, vi } from "vitest";
import en from "../../src/i18n/locales/en.json";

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
// pagepocket-client — REAL error classes + REAL isTransientAuthError back
// the store; only the client's network methods are replaced so each
// scenario can script refresh/restore outcomes.
// ---------------------------------------------------------------------------

const restorePersistedSessionMock = vi.fn();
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
      restorePersistedSession: (...args: unknown[]) =>
        restorePersistedSessionMock(...args),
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
const LOGIN_REQUIRED_TEXT = resolveKey("filter.cloudLoginRequired") as string;
const BANNER_TEXT = resolveKey("pagepocketToggle.unreachableBanner") as string;
const RETRY_AUTH_TEXT = resolveKey("pagepocketToggle.retryAuth") as string;
const CONFIGURATION_TEXT = resolveKey("filter.configuration") as string;
const GET_STARTED_TEXT = resolveKey(
  "pagepocketAnnouncement.getStarted",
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
  restorePersistedSessionMock.mockReset();
  refreshTokenMock.mockReset();
  logoutMock.mockReset();
  restorePersistedSessionMock.mockResolvedValue(null);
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
    // Auth init in flight (never resolves) → isAuthenticated stays unknown.
    restorePersistedSessionMock.mockImplementation(() => new Promise(() => {}));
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
  it("a network error during refresh sets authUnreachable, keeps the Filter in front, and Retry re-runs init", async () => {
    const { PagePocketUploadError } =
      await import("../../src/background/pagepocket-client");
    localStore()[PAGEPOCKET_CLOUD_ENABLED_KEY] = true;
    // Expired session auth → init takes the refresh path.
    sessionStore[PAGEPOCKET_AUTH_STORAGE_KEY] = {
      user: { id: "user-1", email: "u@x.io" },
      expiresAt: Math.floor(Date.now() / 1000) - 120,
    };
    refreshTokenMock.mockRejectedValue(
      new PagePocketUploadError("Network error: offline"),
    );
    seedStore({ cloudStorageEnabled: true });

    await act(async () => {
      await usePagePocketStore.getState().initializeFromStorage();
    });

    expect(usePagePocketStore.getState().authUnreachable).toBe(true);
    expect(usePagePocketStore.getState().isAuthenticated).toBeUndefined();

    const ui = renderUi(<GateHarness />);
    await flush();

    // The Filter stays in front — no auth-form lockout — with the banner.
    expect(ui.container.textContent).toContain(START_DOWNLOAD_TEXT);
    expect(ui.container.textContent).toContain(BANNER_TEXT);
    expect(ui.container.textContent).not.toContain(CONTINUE_WITHOUT_TEXT);

    // The banner's Retry re-runs auth initialization.
    const callsBeforeRetry = refreshTokenMock.mock.calls.length;
    const retry = ui.findButtonByText(RETRY_AUTH_TEXT);
    expect(retry).not.toBeNull();
    ui.click(retry!);
    await flush();

    expect(refreshTokenMock.mock.calls.length).toBeGreaterThan(
      callsBeforeRetry,
    );
    // Still unreachable (the mock keeps failing) — banner stays honest.
    expect(usePagePocketStore.getState().authUnreachable).toBe(true);
    expect(ui.container.textContent).toContain(BANNER_TEXT);

    ui.unmount();
  });

  it("a 401 during refresh is definitive — no banner, the auth form shows", async () => {
    const { PagePocketAuthError } =
      await import("../../src/background/pagepocket-client");
    localStore()[PAGEPOCKET_CLOUD_ENABLED_KEY] = true;
    sessionStore[PAGEPOCKET_AUTH_STORAGE_KEY] = {
      user: { id: "user-1", email: "u@x.io" },
      expiresAt: Math.floor(Date.now() / 1000) - 120,
    };
    refreshTokenMock.mockRejectedValue(
      new PagePocketAuthError("Token refresh failed", 401),
    );
    seedStore({ cloudStorageEnabled: true });

    await act(async () => {
      await usePagePocketStore.getState().initializeFromStorage();
    });

    const state = usePagePocketStore.getState();
    expect(state.authUnreachable).toBe(false);
    expect(state.isAuthenticated).toBe(false);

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
