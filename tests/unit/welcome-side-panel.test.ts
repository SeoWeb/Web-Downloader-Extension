import { describe, it, expect, vi } from "vitest";
import {
  prepareSidePanel,
  openSidePanel,
  SIDE_PANEL_PATH,
  type SidePanelApi,
} from "../../src/components/welcome/side-panel";

function makeApi(overrides: Partial<SidePanelApi> = {}) {
  const open = vi.fn().mockResolvedValue(undefined);
  const setOptions = vi.fn().mockResolvedValue(undefined);
  const getCurrent = vi.fn().mockResolvedValue({ id: 7 });
  const api: SidePanelApi = {
    windows: { getCurrent },
    sidePanel: { open, setOptions },
    ...overrides,
  };
  return { api, open, setOptions, getCurrent };
}

describe("welcome side panel", () => {
  it("prepare resolves the window id and enables the panel", async () => {
    const { api, setOptions } = makeApi();
    await expect(prepareSidePanel(api)).resolves.toBe(7);
    expect(setOptions).toHaveBeenCalledWith({
      path: SIDE_PANEL_PATH,
      enabled: true,
    });
  });

  it("prepare returns null when the API is missing or throws", async () => {
    await expect(prepareSidePanel({})).resolves.toBeNull();
    const { api } = makeApi({
      windows: { getCurrent: vi.fn().mockRejectedValue(new Error("x")) },
    });
    await expect(prepareSidePanel(api)).resolves.toBeNull();
  });

  it("open calls sidePanel.open synchronously with the windowId", async () => {
    const { api, open } = makeApi();
    const result = openSidePanel(7, api);
    // Called before any microtask has run: the user gesture is still alive.
    expect(open).toHaveBeenCalledWith({ windowId: 7 });
    await expect(result).resolves.toBe(true);
  });

  it("open resolves false when refused, throws, or has no window id", async () => {
    const refused = makeApi();
    refused.open.mockRejectedValue(new Error("no gesture"));
    await expect(openSidePanel(7, refused.api)).resolves.toBe(false);

    const throwing = makeApi();
    throwing.open.mockImplementation(() => {
      throw new Error("sync");
    });
    await expect(openSidePanel(7, throwing.api)).resolves.toBe(false);

    const none = makeApi();
    await expect(openSidePanel(null, none.api)).resolves.toBe(false);
    expect(none.open).not.toHaveBeenCalled();
  });
});
