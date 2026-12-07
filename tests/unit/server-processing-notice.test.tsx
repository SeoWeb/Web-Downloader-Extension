/**
 * @vitest-environment jsdom
 *
 * Server-processing disclosure (extension-upgrade-cloud-mode-ux D4 /
 * tasks 4.1, 4.2, 4.4 + 7.4).
 *
 * Pinned here, through the real ServerProcessingNotice + the real
 * PagePocketAnnouncement wired exactly like sidepanel.tsx (notice first,
 * announcement suppressed until the notice reports "hidden"):
 *
 * (a) The notice shows when there is no ack — naming the VITE_SERVER_URL
 *     host and linking the privacy policy — and the announcement stays
 *     hidden while it is visible.
 * (b) "Got it" writes the ack version to chrome.storage.local, hides the
 *     notice, and lets the announcement through.
 * (c) The notice reappears when the version is raised (ack <
 *     SERVER_NOTICE_VERSION) — the announcement is suppressed again.
 * (d) The legacy download-links flag (legacy-cleanup.ts, task 7.4) adds
 *     ONE line INSIDE the unacknowledged notice, cleared on ack.
 * (e) With the notice already acknowledged, the same flag shows a
 *     standalone one-time banner instead, and the flag is cleared as soon
 *     as it is shown.
 *
 * Same harness as sidepanel-auth-gating.test.tsx: react-dom/client + act,
 * no @testing-library, i18n resolved through the REAL en.json (with
 * {{host}} interpolation), chrome.storage.local from setup.cjs.
 */

import { act, useState } from "react";
import { createRoot } from "react-dom/client";
import { beforeEach, describe, expect, it, vi } from "vitest";
import en from "../../src/i18n/locales/en.json";
import type { ServerNoticeVisibility } from "../../src/components/ServerProcessingNotice";

// ---------------------------------------------------------------------------
// i18n mock — resolve through the REAL en.json (flat dotted key → nested
// translation map), interpolating {{name}} like i18next would.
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
      const str =
        typeof value === "string"
          ? value
          : typeof defaultValueOrOptions === "string"
            ? defaultValueOrOptions
            : key;
      const opts =
        typeof defaultValueOrOptions === "object" &&
        defaultValueOrOptions !== null
          ? (defaultValueOrOptions as Record<string, unknown>)
          : {};
      // Interpolate {{name}} like i18next would.
      return str.replace(/\{\{(\w+)\}\}/g, (_m, name: string) =>
        opts[name] !== undefined ? String(opts[name]) : _m,
      );
    },
  }),
}));

// ---------------------------------------------------------------------------
// Heavy background graph kept out (same pattern as sidepanel-auth-gating
// .test.tsx): PagePocketAnnouncement → usePagePocket → pagepocketStore →
// client/message → common/chrome → background/message → background/jobs →
// download.ts registers chrome.downloads listeners the jsdom chrome mock
// cannot satisfy. The component's REAL legacy-cleanup import is untouched.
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
// chrome.storage — setup.cjs provides storage.local (with _store). Extend
// local.get with the callback form (PagePocketAnnouncement uses it).
// ---------------------------------------------------------------------------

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
  // pagepocketStore registers a cross-tab sync listener at import time —
  // provide the stub BEFORE the component tree is imported (same as
  // sidepanel-auth-gating.test.tsx).
  storageArea.onChanged = {
    addListener: vi.fn(),
    removeListener: vi.fn(),
  };
}

const {
  ServerProcessingNotice,
  SERVER_NOTICE_ACK_KEY,
  SERVER_NOTICE_VERSION,
  PRIVACY_POLICY_URL,
  normalizeServerNoticeAck,
  shouldShowServerNotice,
  serverHostFromEnv,
} = await import("../../src/components/ServerProcessingNotice");
const { PagePocketAnnouncement } =
  await import("../../src/components/PagePocketAnnouncement");
const { LEGACY_DOWNLOAD_LINKS_NOTICE_KEY } =
  await import("../../src/background/legacy-cleanup");

// React 19 requires this flag for act() outside its own test renderer.
(globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;

// ---------------------------------------------------------------------------
// Render harness (createRoot + act, per sidepanel-auth-gating.test.tsx)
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
    queryNotice: () =>
      container.querySelector<HTMLElement>(
        '[data-testid="server-processing-notice"]',
      ),
    queryLegacyLine: () =>
      container.querySelector<HTMLElement>(
        '[data-testid="server-notice-legacy-line"]',
      ),
    queryLegacyBanner: () =>
      container.querySelector<HTMLElement>(
        '[data-testid="legacy-download-links-banner"]',
      ),
    queryPrivacyLink: () =>
      container.querySelector<HTMLAnchorElement>(
        `a[href="${PRIVACY_POLICY_URL}"]`,
      ),
    findButtonByText,
    click,
    unmount: () =>
      act(() => {
        root.unmount();
      }),
  };
}

/** Let the storage reads + effects settle. */
async function flush() {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();
  });
}

/**
 * The exact wiring sidepanel.tsx uses: the notice FIRST, and the
 * announcement mounted only once the notice reports "hidden".
 */
function NoticeHarness({
  recheckKey = 0,
  version,
}: {
  recheckKey?: number;
  version?: number;
}) {
  const [visibility, setVisibility] =
    useState<ServerNoticeVisibility>("pending");
  return (
    <>
      <ServerProcessingNotice
        onVisibilityChange={setVisibility}
        recheckKey={recheckKey}
        version={version}
      />
      {visibility === "hidden" && <PagePocketAnnouncement />}
    </>
  );
}

const NOTICE_TITLE = resolveKey("serverNotice.title") as string;
const GOT_IT_TEXT = resolveKey("serverNotice.gotIt") as string;
const LEGACY_LINE_TEXT = resolveKey(
  "serverNotice.legacyDownloadLinks",
) as string;
const RETENTION_TEXT = resolveKey("serverNotice.bodyRetention") as string;
const COOKIES_TEXT = resolveKey("serverNotice.bodyCookies") as string;
const GET_STARTED_TEXT = resolveKey(
  "pagepocketAnnouncement.getStarted",
) as string;

/** The VITE_SERVER_URL vitest pins (vitest.config.ts define block). */
const TEST_SERVER_HOST = serverHostFromEnv();

beforeEach(() => {
  document.body.innerHTML = "";
  const local = localStore();
  Object.keys(local).forEach((k) => delete local[k]);
});

// ---------------------------------------------------------------------------
// The gate helpers (task 4.4: ack < SERVER_NOTICE_VERSION semantics)
// ---------------------------------------------------------------------------

describe("ack normalization and version gate", () => {
  it("counts a missing/invalid ack as 0", () => {
    expect(normalizeServerNoticeAck(undefined)).toBe(0);
    expect(normalizeServerNoticeAck(null)).toBe(0);
    expect(normalizeServerNoticeAck(0)).toBe(0);
    expect(normalizeServerNoticeAck(-3)).toBe(0);
    expect(normalizeServerNoticeAck(Number.NaN)).toBe(0);
    expect(normalizeServerNoticeAck("1")).toBe(0);
    expect(normalizeServerNoticeAck(1)).toBe(1);
  });

  it("shows while ack < version, hides once acked, reappears when the version is raised", () => {
    expect(shouldShowServerNotice(0)).toBe(true);
    expect(shouldShowServerNotice(SERVER_NOTICE_VERSION)).toBe(false);
    expect(
      shouldShowServerNotice(SERVER_NOTICE_VERSION, SERVER_NOTICE_VERSION + 1),
    ).toBe(true);
  });
});

// ---------------------------------------------------------------------------
// (a) No ack → notice shows, announcement suppressed
// ---------------------------------------------------------------------------

describe("notice shows when there is no ack (task 4.4a)", () => {
  it("renders the disclosure with host, retention, cookies and privacy link", async () => {
    const ui = renderUi(<NoticeHarness />);
    await flush();

    expect(ui.queryNotice()).not.toBeNull();
    expect(ui.container.textContent).toContain(NOTICE_TITLE);
    expect(ui.container.textContent).toContain(RETENTION_TEXT);
    expect(ui.container.textContent).toContain(COOKIES_TEXT);
    // The host is named from VITE_SERVER_URL…
    expect(ui.container.textContent).toContain(TEST_SERVER_HOST);
    // …and the privacy policy is linked.
    expect(ui.queryPrivacyLink()).not.toBeNull();
    expect(ui.queryPrivacyLink()!.getAttribute("href")).toBe(
      PRIVACY_POLICY_URL,
    );

    ui.unmount();
  });

  it("keeps the PagePocket announcement suppressed while the notice is visible", async () => {
    const ui = renderUi(<NoticeHarness />);
    await flush();

    expect(ui.queryNotice()).not.toBeNull();
    expect(ui.findButtonByText(GET_STARTED_TEXT)).toBeNull();

    ui.unmount();
  });
});

// ---------------------------------------------------------------------------
// (b) "Got it" → ack written, notice hidden, announcement shows
// ---------------------------------------------------------------------------

describe("hides after Got it (task 4.4b)", () => {
  it("writes the ack version to chrome.storage.local and releases the announcement", async () => {
    const ui = renderUi(<NoticeHarness />);
    await flush();

    expect(ui.queryNotice()).not.toBeNull();
    const gotIt = ui.findButtonByText(GOT_IT_TEXT);
    expect(gotIt).not.toBeNull();
    ui.click(gotIt!);
    await flush();

    // The ack version landed in storage…
    expect(localStore()[SERVER_NOTICE_ACK_KEY]).toBe(SERVER_NOTICE_VERSION);
    // …the notice is gone…
    expect(ui.queryNotice()).toBeNull();
    // …and the previously suppressed announcement now shows.
    expect(ui.findButtonByText(GET_STARTED_TEXT)).not.toBeNull();

    ui.unmount();
  });
});

// ---------------------------------------------------------------------------
// (c) Raised version → notice reappears, announcement suppressed again
// ---------------------------------------------------------------------------

describe("reappears when the version is raised (task 4.4c)", () => {
  it("an acked user sees the notice again once the notice version exceeds the ack", async () => {
    // First: acked at the current version → nothing to show.
    localStore()[SERVER_NOTICE_ACK_KEY] = SERVER_NOTICE_VERSION;
    const acked = renderUi(<NoticeHarness />);
    await flush();
    expect(acked.queryNotice()).toBeNull();
    expect(acked.findButtonByText(GET_STARTED_TEXT)).not.toBeNull();
    acked.unmount();

    // Then: a build raises the notice version (ack 1 < 2) → the notice is
    // back, and the announcement is suppressed until re-acknowledged.
    const raised = renderUi(
      <NoticeHarness version={SERVER_NOTICE_VERSION + 1} />,
    );
    await flush();
    expect(raised.queryNotice()).not.toBeNull();
    expect(raised.findButtonByText(GET_STARTED_TEXT)).toBeNull();

    // "Got it" stores the (raised) current version and dismisses again.
    const gotIt = raised.findButtonByText(GOT_IT_TEXT);
    expect(gotIt).not.toBeNull();
    raised.click(gotIt!);
    await flush();
    expect(localStore()[SERVER_NOTICE_ACK_KEY]).toBe(SERVER_NOTICE_VERSION + 1);
    expect(raised.queryNotice()).toBeNull();

    raised.unmount();
  });
});

// ---------------------------------------------------------------------------
// (d) Legacy download-links flag + unacknowledged notice → extra line,
//     flag cleared on ack (task 7.4)
// ---------------------------------------------------------------------------

describe("legacy line inside the unacknowledged notice (task 7.4)", () => {
  it("appends ONE legacy line and clears the flag on Got it", async () => {
    localStore()[LEGACY_DOWNLOAD_LINKS_NOTICE_KEY] = true;

    const ui = renderUi(<NoticeHarness />);
    await flush();

    // The extra line is INSIDE the notice…
    expect(ui.queryNotice()).not.toBeNull();
    expect(ui.queryLegacyLine()).not.toBeNull();
    expect(ui.container.textContent).toContain(LEGACY_LINE_TEXT);
    // …and no standalone banner competes with it.
    expect(ui.queryLegacyBanner()).toBeNull();

    const gotIt = ui.findButtonByText(GOT_IT_TEXT);
    expect(gotIt).not.toBeNull();
    ui.click(gotIt!);
    await flush();

    // On ack: the flag is cleared, the ack is written, the notice is gone.
    expect(
      Object.prototype.hasOwnProperty.call(
        localStore(),
        LEGACY_DOWNLOAD_LINKS_NOTICE_KEY,
      ),
    ).toBe(false);
    expect(localStore()[SERVER_NOTICE_ACK_KEY]).toBe(SERVER_NOTICE_VERSION);
    expect(ui.queryNotice()).toBeNull();
    expect(ui.queryLegacyLine()).toBeNull();

    ui.unmount();
  });

  it("shows no legacy line when the flag is not set", async () => {
    const ui = renderUi(<NoticeHarness />);
    await flush();

    expect(ui.queryNotice()).not.toBeNull();
    expect(ui.queryLegacyLine()).toBeNull();
    expect(ui.container.textContent).not.toContain(LEGACY_LINE_TEXT);

    ui.unmount();
  });
});

// ---------------------------------------------------------------------------
// (e) Legacy flag + already-acknowledged notice → standalone one-time
//     banner, flag cleared once shown (task 7.4)
// ---------------------------------------------------------------------------

describe("standalone banner for an already-acknowledged notice (task 7.4)", () => {
  it("shows the banner once, clears the flag immediately, and dismisses", async () => {
    localStore()[SERVER_NOTICE_ACK_KEY] = SERVER_NOTICE_VERSION;
    localStore()[LEGACY_DOWNLOAD_LINKS_NOTICE_KEY] = true;

    const ui = renderUi(<NoticeHarness />);
    await flush();

    // No modal — the notice was acknowledged — but the standalone banner…
    expect(ui.queryNotice()).toBeNull();
    expect(ui.queryLegacyBanner()).not.toBeNull();
    expect(ui.container.textContent).toContain(LEGACY_LINE_TEXT);
    // …is non-blocking (the announcement may render alongside it), and…
    expect(ui.findButtonByText(GET_STARTED_TEXT)).not.toBeNull();
    // …the flag was cleared from storage as soon as it was shown.
    expect(
      Object.prototype.hasOwnProperty.call(
        localStore(),
        LEGACY_DOWNLOAD_LINKS_NOTICE_KEY,
      ),
    ).toBe(false);

    // The dismiss button hides the banner.
    const banner = ui.queryLegacyBanner()!;
    const dismiss = banner.querySelector("button");
    expect(dismiss).not.toBeNull();
    ui.click(dismiss!);
    await flush();

    expect(ui.queryLegacyBanner()).toBeNull();

    ui.unmount();
  });

  it("does not re-show the banner once the flag was cleared", async () => {
    localStore()[SERVER_NOTICE_ACK_KEY] = SERVER_NOTICE_VERSION;
    localStore()[LEGACY_DOWNLOAD_LINKS_NOTICE_KEY] = true;

    const first = renderUi(<NoticeHarness />);
    await flush();
    expect(first.queryLegacyBanner()).not.toBeNull();
    first.unmount();

    // A fresh mount (next panel open): the flag is gone → no banner.
    const second = renderUi(<NoticeHarness />);
    await flush();
    expect(second.queryLegacyBanner()).toBeNull();
    expect(second.queryNotice()).toBeNull();

    second.unmount();
  });
});
