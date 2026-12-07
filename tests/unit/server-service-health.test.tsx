/**
 * @vitest-environment jsdom
 *
 * Server service not-configured / unreachable states
 * (extension-upgrade-cloud-mode-ux D3 / task 3.5).
 *
 * - The panel (MainContent) renders the "Download service not configured"
 *   state instead of the download form when the health probe reports
 *   `configured: false` — no Download form (button) is offered.
 * - A failed probe renders the non-blocking "Download service unreachable"
 *   banner, whose Retry re-runs the check (useServerHealth.recheck).
 * - The useServerHealth hook classifies the SERVER_HEALTH_CHECK reply:
 *   configured / not-configured / unreachable, and never blocks the form
 *   while the opening probe is in flight.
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

// The health probe goes through the background message client — mocked so
// each scenario can script the SERVER_HEALTH_CHECK reply.
const sendMessageToBackgroundMock = vi.hoisted(() => vi.fn());

vi.mock("../../src/client/message", () => ({
  sendMessageToBackground: sendMessageToBackgroundMock,
}));

// MainContent lazy-loads the download form (Filter — owned elsewhere);
// a marker mock keeps the test focused on which branch renders.
vi.mock("../../src/components/Filter", () => ({
  default: () => <div data-testid="filter-form">FILTER</div>,
}));

// Heading pulls the language switcher, which needs a live i18n instance —
// irrelevant here, stubbed out.
vi.mock("../../src/components/Heading", () => ({
  default: () => <div data-testid="heading" />,
}));

vi.mock("../../src/components/PagePocketAuth", () => ({
  PagePocketAuth: () => <div data-testid="auth-form">AUTH</div>,
}));

import { MainContent } from "../../src/sidepanel/components/MainContent";
import { ServiceUnreachableBanner } from "../../src/sidepanel/components/ServiceUnreachableBanner";
import { ServiceNotConfigured } from "../../src/sidepanel/components/ServiceNotConfigured";
import { useServerHealth } from "../../src/sidepanel/hooks/useServerHealth";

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

function renderMainContent(props: Partial<Record<string, unknown>>) {
  return renderUi(
    <MainContent
      messages={[]}
      tabId={1}
      isScraping={false}
      isScrapingLinkedPages={false}
      action={null}
      downloadResponse={null}
      onClickStartDownload={() => {}}
      tabUrl="https://fixture.test/page.html"
      {...props}
    />,
  );
}

beforeEach(() => {
  document.body.innerHTML = "";
  sendMessageToBackgroundMock.mockReset();
});

// ---------------------------------------------------------------------------
// MainContent: the not-configured state replaces the download form
// ---------------------------------------------------------------------------

describe("MainContent serviceNotConfigured (D3)", () => {
  it("renders the not-configured state instead of the download form", () => {
    const { container, queryButtons, unmount } = renderMainContent({
      serviceNotConfigured: true,
    });

    expect(container.textContent).toContain(
      resolveKey("status.serviceNotConfigured") as string,
    );
    // The download form (Filter) never renders — Download unavailable.
    expect(container.querySelector("[data-testid='filter-form']")).toBeNull();
    expect(queryButtons()).toHaveLength(0);

    unmount();
  });

  it("renders the download form when the service is configured", async () => {
    const { container, unmount } = renderMainContent({});

    // The form is React.lazy — let the lazy import resolve.
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(container.textContent).not.toContain(
      resolveKey("status.serviceNotConfigured") as string,
    );
    expect(
      container.querySelector("[data-testid='filter-form']"),
    ).not.toBeNull();

    unmount();
  });
});

// ---------------------------------------------------------------------------
// ServiceUnreachableBanner + ServiceNotConfigured components
// ---------------------------------------------------------------------------

describe("service state components (D3)", () => {
  it("the unreachable banner renders the message and its Retry re-runs the check", () => {
    const onRetry = vi.fn();
    const { container, findButtonByText, click, unmount } = renderUi(
      <ServiceUnreachableBanner onRetry={onRetry} />,
    );

    expect(container.textContent).toContain(
      resolveKey("status.serviceUnreachable") as string,
    );
    const retry = findButtonByText(resolveKey("status.retryServer") as string);
    expect(retry).not.toBeNull();
    click(retry!);
    expect(onRetry).toHaveBeenCalledTimes(1);

    unmount();
  });

  it("the not-configured card renders the message without any action", () => {
    const { container, queryButtons, unmount } = renderUi(
      <ServiceNotConfigured />,
    );

    expect(container.textContent).toContain(
      resolveKey("status.serviceNotConfigured") as string,
    );
    expect(queryButtons()).toHaveLength(0);

    unmount();
  });
});

// ---------------------------------------------------------------------------
// useServerHealth: reply classification + working Retry
// ---------------------------------------------------------------------------

function renderHealthHook() {
  const latest: {
    configured: boolean | null;
    unreachable: boolean;
    recheck: () => Promise<void>;
  } = { configured: null, unreachable: false, recheck: async () => {} };

  function Probe() {
    const health = useServerHealth();
    latest.configured = health.configured;
    latest.unreachable = health.unreachable;
    latest.recheck = health.recheck;
    return null;
  }

  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => {
    root.render(<Probe />);
  });
  return {
    latest,
    unmount: () =>
      act(() => {
        root.unmount();
      }),
  };
}

async function flush() {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();
  });
}

describe("useServerHealth (D3)", () => {
  it("reports a healthy server as configured without a banner", async () => {
    sendMessageToBackgroundMock.mockResolvedValue({
      success: true,
      configured: true,
      result: { status: "ok" },
    });

    const { latest, unmount } = renderHealthHook();
    await flush();

    expect(sendMessageToBackgroundMock).toHaveBeenCalledWith(
      "SERVER_HEALTH_CHECK",
      {},
    );
    expect(latest.configured).toBe(true);
    expect(latest.unreachable).toBe(false);

    unmount();
  });

  it("reports configured:false when the background has no server URL", async () => {
    sendMessageToBackgroundMock.mockResolvedValue({
      success: false,
      configured: false,
    });

    const { latest, unmount } = renderHealthHook();
    await flush();

    expect(latest.configured).toBe(false);
    expect(latest.unreachable).toBe(false);

    unmount();
  });

  it("reports unreachable when the probe fails — and Retry re-runs the check", async () => {
    sendMessageToBackgroundMock.mockResolvedValue({
      success: false,
      configured: true,
      error: "Connection refused",
    });

    const { latest, unmount } = renderHealthHook();
    await flush();

    expect(latest.configured).toBe(true);
    expect(latest.unreachable).toBe(true);

    // The banner's Retry: the next probe succeeds → the banner clears.
    sendMessageToBackgroundMock.mockResolvedValue({
      success: true,
      configured: true,
    });
    await act(async () => {
      await latest.recheck();
    });

    expect(sendMessageToBackgroundMock).toHaveBeenCalledTimes(2);
    expect(latest.unreachable).toBe(false);

    unmount();
  });

  it("treats a thrown messaging error as unreachable, never as unconfigured", async () => {
    sendMessageToBackgroundMock.mockRejectedValue(new Error("no receiver"));

    const { latest, unmount } = renderHealthHook();
    await flush();

    expect(latest.configured).toBe(true);
    expect(latest.unreachable).toBe(true);

    unmount();
  });
});
