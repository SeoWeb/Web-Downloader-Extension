/**
 * Side-panel opening logic for the welcome page.
 *
 * `chrome.sidePanel.open()` only works while the page still holds the user
 * gesture from the click. Awaiting anything (e.g. `chrome.tabs.query`) before
 * calling it can lose the gesture, so the window id is resolved and the panel
 * enabled at page load; the click handler then calls `open()` synchronously.
 */

export interface SidePanelApi {
  windows?: { getCurrent(): Promise<{ id?: number } | undefined> };
  sidePanel?: {
    setOptions(options: {
      path?: string;
      enabled?: boolean;
      tabId?: number;
    }): Promise<void>;
    open(options: { windowId?: number; tabId?: number }): Promise<void>;
  };
}

export const SIDE_PANEL_PATH = "sidePanel.html";

/**
 * Resolve the current window id and make sure the side panel is enabled
 * (globally, so `open({ windowId })` works and the panel follows the user to
 * other tabs). Returns null when it cannot be prepared.
 */
export async function prepareSidePanel(
  api: SidePanelApi = chrome as unknown as SidePanelApi,
): Promise<number | null> {
  try {
    if (!api.sidePanel?.open || !api.windows?.getCurrent) return null;
    const win = await api.windows.getCurrent();
    if (win?.id == null) return null;
    await api.sidePanel.setOptions({ path: SIDE_PANEL_PATH, enabled: true });
    return win.id;
  } catch {
    return null;
  }
}

/**
 * Open the side panel for `windowId`. Must be called synchronously from a
 * click handler: no `await` or promise hop before `open()`.
 * Resolves to true on success, false when the browser refused.
 */
export function openSidePanel(
  windowId: number | null,
  api: SidePanelApi = chrome as unknown as SidePanelApi,
): Promise<boolean> {
  if (windowId == null || !api.sidePanel?.open) return Promise.resolve(false);
  try {
    return api.sidePanel.open({ windowId }).then(
      () => true,
      () => false,
    );
  } catch {
    return Promise.resolve(false);
  }
}
