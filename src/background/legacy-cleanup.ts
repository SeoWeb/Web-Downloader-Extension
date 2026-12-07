/**
 * Upgrade cleanup (extension-upgrade-cloud-mode-ux D6 / tasks 7.1–7.3).
 *
 * The Chrome Web Store build (manifest 5.0.0.5) was offline-only and the
 * old pipeline left two Dexie IndexedDB databases behind; commit 144375e
 * ("remove local mode") dropped the code that used them but nothing deletes
 * the databases themselves. After an update, this helper deletes EXACTLY
 * those two databases, from an explicit allowlist — databases are never
 * enumerated. The token vault's IndexedDB (`pagepocket-token-vault`,
 * src/background/token-vault.ts:29) holds the non-extractable AES key and
 * must never appear in the list.
 *
 * The same pass clears the retired `downloadLinks` preference from the
 * stored filter options. That key is inert since 144375e
 * (simplify-scraping-options decided "drop silently — no migration"), so
 * this only clears the stale stored value — it does not reintroduce any
 * behavior. Users who had NOT already enabled full scraping get
 * `legacy_download_links_notice` set, for the one-line disclosure line
 * (D4 / task 7.4).
 *
 * Everything is idempotent: `deleteDatabase` on a missing database is a
 * no-op, and stored options without `downloadLinks: true` are left
 * untouched. Deletions that were blocked (a live connection held the
 * database) or failed never throw — they are reported to the caller, which
 * persists a retry flag so `onStartup` re-runs the pass.
 */

import { FILTER_OPTIONS_STORAGE_KEY } from "../types/filterTypes";

/** The offline-era Dexie databases created before commit 144375e. */
const LEGACY_DB_NAMES = [
  "WebsiteDownloaderDB",
  "StreamingDownloadsDB",
] as const;

/**
 * storage.local flag consumed by the disclosure notice: the user had the
 * retired simple "Download links" option on without full scraping (task 7.4).
 */
export const LEGACY_DOWNLOAD_LINKS_NOTICE_KEY = "legacy_download_links_notice";

/** storage.local flag: a previous pass had blocked or failed deletions. */
export const LEGACY_CLEANUP_RETRY_KEY = "legacy_cleanup_retry";

/** Result of one cleanup pass. */
export interface LegacyCleanupResult {
  /**
   * Legacy databases whose deletion was blocked (an open connection held
   * the database) or failed. Empty when everything was deleted.
   */
  pendingDeletions: string[];
}

type DeletionOutcome = "deleted" | "blocked";

/**
 * Promise wrapper around one `indexedDB.deleteDatabase` call. `onblocked`
 * resolves (instead of hanging or rejecting): the delete may still complete
 * later, but the caller conservatively treats the name as pending and
 * retries on the next startup.
 */
function deleteDatabaseOnce(name: string): Promise<DeletionOutcome> {
  return new Promise((resolve, reject) => {
    if (typeof indexedDB === "undefined") {
      // No IndexedDB in this context — there is no legacy database to
      // delete either, so the deletion is vacuously done.
      resolve("deleted");
      return;
    }

    // After `onblocked` fires the browser may still deliver `onsuccess`
    // (once the blocking connections close). Settle once, first event wins.
    let settled = false;
    const settle = (finish: () => void) => {
      if (!settled) {
        settled = true;
        finish();
      }
    };

    const request = indexedDB.deleteDatabase(name);
    request.onblocked = () => {
      console.debug(
        `[legacyCleanup] Deletion of "${name}" is blocked by an open connection — will retry on next startup`,
      );
      settle(() => resolve("blocked"));
    };
    request.onsuccess = () => settle(() => resolve("deleted"));
    request.onerror = () =>
      settle(() =>
        reject(request.error ?? new Error(`deleteDatabase("${name}") failed`)),
      );
  });
}

/**
 * Deletes the legacy databases. Each deletion is awaited in its own
 * try/catch: a failing or blocked delete is logged and reported, never
 * thrown, and the remaining deletions still run.
 */
async function deleteLegacyDatabases(): Promise<string[]> {
  const pendingDeletions: string[] = [];
  for (const name of LEGACY_DB_NAMES) {
    try {
      const outcome = await deleteDatabaseOnce(name);
      if (outcome === "blocked") {
        pendingDeletions.push(name);
      }
    } catch (error) {
      console.debug(`[legacyCleanup] Failed to delete "${name}":`, error);
      pendingDeletions.push(name);
    }
  }
  return pendingDeletions;
}

/**
 * Normalizes the stored filter options in place (task 7.2): the retired
 * `downloadLinks` flag is rewritten to false. When the user had NOT already
 * enabled full scraping, `legacy_download_links_notice` is set so the
 * disclosure notice can add one line (D4 / task 7.4).
 */
async function normalizeLegacyFilterOptions(): Promise<void> {
  const stored = await chrome.storage.local.get([FILTER_OPTIONS_STORAGE_KEY]);
  const options: unknown = stored[FILTER_OPTIONS_STORAGE_KEY];
  if (!options || typeof options !== "object") {
    return;
  }
  if ((options as Record<string, unknown>).downloadLinks !== true) {
    return;
  }

  const updates: Record<string, unknown> = {
    [FILTER_OPTIONS_STORAGE_KEY]: {
      ...(options as Record<string, unknown>),
      downloadLinks: false,
    },
  };
  if ((options as Record<string, unknown>).downloadLinksFullScraping !== true) {
    updates[LEGACY_DOWNLOAD_LINKS_NOTICE_KEY] = true;
  }
  await chrome.storage.local.set(updates);
}

/**
 * Runs the whole cleanup pass once: deletes the two legacy databases and
 * normalizes the stored filter options. Never throws — every storage or
 * IndexedDB failure is logged and folded into the result.
 */
export async function cleanupLegacyLocalData(): Promise<LegacyCleanupResult> {
  const pendingDeletions = await deleteLegacyDatabases();
  try {
    await normalizeLegacyFilterOptions();
  } catch (error) {
    // Non-fatal: the database deletions are the payload of this pass, and
    // the flag write can succeed on a later attempt.
    console.debug(
      "[legacyCleanup] Filter-options normalization failed:",
      error,
    );
  }
  return { pendingDeletions };
}

/** Persists (or clears) the onStartup retry flag. Never throws. */
async function persistRetryFlag(hasPending: boolean): Promise<void> {
  try {
    if (hasPending) {
      await chrome.storage.local.set({ [LEGACY_CLEANUP_RETRY_KEY]: true });
    } else {
      await chrome.storage.local.remove(LEGACY_CLEANUP_RETRY_KEY);
    }
  } catch (error) {
    console.debug("[legacyCleanup] Could not update the retry flag:", error);
  }
}

/**
 * `onInstalled` (reason "update") entry point: one cleanup pass, then
 * record whether the deletions need a retry on the next startup.
 */
export async function runLegacyUpdateCleanup(): Promise<LegacyCleanupResult> {
  const result = await cleanupLegacyLocalData();
  await persistRetryFlag(result.pendingDeletions.length > 0);
  return result;
}

/**
 * `onStartup` entry point: re-runs the cleanup only when a previous pass
 * left blocked or failed deletions behind. The pass is idempotent, so a
 * retry is always safe.
 */
export async function retryLegacyCleanupIfPending(): Promise<void> {
  let hasPending = false;
  try {
    const stored = await chrome.storage.local.get([LEGACY_CLEANUP_RETRY_KEY]);
    hasPending = stored[LEGACY_CLEANUP_RETRY_KEY] === true;
  } catch (error) {
    console.debug("[legacyCleanup] Could not read the retry flag:", error);
    return;
  }
  if (!hasPending) {
    return;
  }
  const result = await cleanupLegacyLocalData();
  await persistRetryFlag(result.pendingDeletions.length > 0);
}
