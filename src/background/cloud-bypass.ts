/**
 * Per-tab "download as ZIP instead" override. Set when the user picks the ZIP
 * action on the storage-full pre-flight card: resolveCloudCredential() then
 * returns undefined for that tab so the server creates a normal (non-cloud)
 * session. Kept in chrome.storage.session so it survives a service-worker
 * restart mid-run; cleared when the run ends or on the next pre-flight.
 */

const BYPASS_KEY = "pagepocketCloudBypassTabs";

async function readTabs(): Promise<number[]> {
  try {
    if (!chrome?.storage?.session) return [];
    const res = await chrome.storage.session.get(BYPASS_KEY);
    const v = res?.[BYPASS_KEY];
    return Array.isArray(v) ? v.filter((n) => typeof n === "number") : [];
  } catch {
    return [];
  }
}

async function writeTabs(tabs: number[]): Promise<void> {
  try {
    if (!chrome?.storage?.session) return;
    await chrome.storage.session.set({ [BYPASS_KEY]: tabs });
  } catch {
    /* best effort */
  }
}

export async function setCloudBypass(tabId: number): Promise<void> {
  const tabs = await readTabs();
  if (!tabs.includes(tabId)) await writeTabs([...tabs, tabId]);
}

export async function isCloudBypassed(
  tabId: number | undefined,
): Promise<boolean> {
  if (tabId == null) return false;
  return (await readTabs()).includes(tabId);
}

export async function clearCloudBypass(
  tabId: number | undefined,
): Promise<void> {
  if (tabId == null) return;
  const tabs = await readTabs();
  if (tabs.includes(tabId)) await writeTabs(tabs.filter((t) => t !== tabId));
}
