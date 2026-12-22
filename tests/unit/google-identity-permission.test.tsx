/**
 * @vitest-environment jsdom
 */
/**
 * Optional `identity` permission flow in PagePocketAuth.
 *
 * `identity` moved from required to optional permissions so a store update
 * never makes Chrome disable the extension for re-approval. Pinned here:
 * - granted → no modal, Google sign-in starts straight away;
 * - not granted → the explainer modal shows, sign-in does NOT start;
 * - modal "Allow" calls chrome.permissions.request({permissions:["identity"]})
 *   synchronously in the click (user gesture), then signs in on grant;
 * - denial / "Not now" → stays signed out with a message.
 */

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const googleLoginMock = vi.fn(async () => {});

vi.mock("../../src/hooks/usePagePocket", () => ({
  usePagePocket: () => ({
    login: vi.fn(),
    register: vi.fn(),
    googleLogin: googleLoginMock,
    isAuthLoading: false,
    setCloudStorageEnabled: vi.fn(),
  }),
}));

vi.mock("../../src/background/pagepocket-client", () => ({
  PagePocketAuthError: class PagePocketAuthError extends Error {},
}));

(globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;
if (typeof globalThis.ResizeObserver === "undefined") {
  globalThis.ResizeObserver = class {
    observe(): void {}
    unobserve(): void {}
    disconnect(): void {}
  } as unknown as typeof ResizeObserver;
}

const containsMock = vi.fn();
const requestMock = vi.fn();

async function flush() {
  await act(async () => {
    for (let i = 0; i < 5; i++) await Promise.resolve();
  });
}

async function renderAuth() {
  const { PagePocketAuth } =
    await import("../../src/components/PagePocketAuth");
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => {
    root.render(<PagePocketAuth />);
  });
  const byText = (text: string) =>
    Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes(text),
    ) ?? null;
  const byTestId = (id: string) =>
    container.querySelector(`[data-testid="${id}"]`) as HTMLElement | null;
  const click = async (el: Element | null) => {
    expect(el).not.toBeNull();
    act(() => {
      el!.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    await flush();
  };
  return {
    container,
    byText,
    byTestId,
    click,
    unmount: () => act(() => root.unmount()),
  };
}

describe("PagePocketAuth — optional identity permission", () => {
  const chromeRef = globalThis.chrome as unknown as Record<string, unknown>;
  let prevPermissions: unknown;
  let ui: Awaited<ReturnType<typeof renderAuth>> | null = null;

  beforeEach(() => {
    googleLoginMock.mockClear();
    containsMock.mockReset();
    requestMock.mockReset();
    prevPermissions = chromeRef.permissions;
    chromeRef.permissions = { contains: containsMock, request: requestMock };
  });

  afterEach(() => {
    ui?.unmount();
    ui = null;
    document.body.innerHTML = "";
    chromeRef.permissions = prevPermissions;
  });

  it("already granted → no modal, sign-in starts", async () => {
    containsMock.mockResolvedValue(true);
    ui = await renderAuth();
    await ui.click(ui.byText("filter.cloudContinueWithGoogle"));

    expect(ui.byTestId("google-permission-modal")).toBeNull();
    expect(googleLoginMock).toHaveBeenCalledTimes(1);
    expect(requestMock).not.toHaveBeenCalled();
  });

  it("not granted → modal; Allow requests identity in the click, then signs in", async () => {
    containsMock.mockResolvedValue(false);
    requestMock.mockResolvedValue(true);
    ui = await renderAuth();
    await ui.click(ui.byText("filter.cloudContinueWithGoogle"));

    expect(ui.byTestId("google-permission-modal")).not.toBeNull();
    expect(googleLoginMock).not.toHaveBeenCalled();

    // The request must fire synchronously inside the click (user gesture).
    const allow = ui.byTestId("google-permission-allow");
    act(() => {
      allow!.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    expect(requestMock).toHaveBeenCalledWith({ permissions: ["identity"] });
    await flush();

    expect(ui.byTestId("google-permission-modal")).toBeNull();
    expect(googleLoginMock).toHaveBeenCalledTimes(1);
  });

  it("denied → stays signed out with a message", async () => {
    containsMock.mockResolvedValue(false);
    requestMock.mockResolvedValue(false);
    ui = await renderAuth();
    await ui.click(ui.byText("filter.cloudContinueWithGoogle"));
    await ui.click(ui.byTestId("google-permission-allow"));

    expect(googleLoginMock).not.toHaveBeenCalled();
    expect(ui.container.textContent).toContain("permissions.identity.denied");
  });

  it("Not now → closes the modal without requesting", async () => {
    containsMock.mockResolvedValue(false);
    ui = await renderAuth();
    await ui.click(ui.byText("filter.cloudContinueWithGoogle"));
    await ui.click(ui.byTestId("google-permission-cancel"));

    expect(ui.byTestId("google-permission-modal")).toBeNull();
    expect(requestMock).not.toHaveBeenCalled();
    expect(googleLoginMock).not.toHaveBeenCalled();
  });
});
