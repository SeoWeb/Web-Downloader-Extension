/**
 * Side-panel opening logic for the welcome page.
 *
 * `chrome.sidePanel.open()` only works while the page still holds the user
 * gesture from the click. Awaiting anything before calling it can lose the
 * gesture, so the welcome tab's id is resolved and the panel enabled for that
 * tab only at page load; the click handler then calls `open({ tabId })`
 * synchronously. Never call `setOptions` without a tabId: that changes the
 * global default and shows the panel on every tab.
 */

export interface SidePanelApi {
  tabs?: { getCurrent(): Promise<{ id?: number } | undefined> };
  sidePanel?: {
    setOptions(options: {
      path?: string;
      enabled?: boolean;
      tabId?: number;
    }): Promise<void>;
    open(options: { tabId: number }): Promise<void>;
  };
}

export const SIDE_PANEL_PATH = "sidePanel.html";

/**
 * Resolve the current tab id and enable the side panel for that tab only.
 * Returns null when it cannot be prepared.
 */
export async function prepareSidePanel(
  api: SidePanelApi = chrome as unknown as SidePanelApi,
): Promise<number | null> {
  try {
    if (!api.sidePanel?.open || !api.tabs?.getCurrent) return null;
    const tab = await api.tabs.getCurrent();
    if (tab?.id == null) return null;
    await api.sidePanel.setOptions({
      tabId: tab.id,
      path: SIDE_PANEL_PATH,
      enabled: true,
    });
    return tab.id;
  } catch {
    return null;
  }
}

/**
 * Open the side panel for `tabId`. Must be called synchronously from a
 * click handler: no `await` or promise hop before `open()`.
 * Resolves to true on success, false when the browser refused.
 */
export function openSidePanel(
  tabId: number | null,
  api: SidePanelApi = chrome as unknown as SidePanelApi,
): Promise<boolean> {
  if (tabId == null || !api.sidePanel?.open) return Promise.resolve(false);
  try {
    return api.sidePanel.open({ tabId }).then(
      () => true,
      () => false,
    );
  } catch {
    return Promise.resolve(false);
  }
}
