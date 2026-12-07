/**
 * Download Checkpoint — lightweight session-scoped persistence for detecting
 * and recovering from service worker termination during an active download.
 *
 * Uses `chrome.storage.session` (cleared on browser close) to store the
 * minimum metadata needed to detect interruption and offer the user a restart.
 *
 * (D4 / fix-archived-page-pipeline) Storage is keyed PER DOWNLOAD (by server
 * session id) so concurrent downloads can no longer clobber each other's
 * recovery state — the single global `downloadCheckpoint` key is replaced by
 * a `downloadCheckpoint:<serverSessionId>` namespace. The legacy key is still
 * read for checkpoints written by an older extension version. Only small
 * metadata manifests are stored — upload BLOBS are never persisted.
 */

import { logger } from "../common/logger";

const STORAGE_KEY_PREFIX = "downloadCheckpoint";
/** Legacy single global key (pre per-download keying). */
const LEGACY_STORAGE_KEY = "downloadCheckpoint";

/** True for any checkpoint storage key (namespaced or legacy). */
function isCheckpointKey(key: string): boolean {
  return key === LEGACY_STORAGE_KEY || key.startsWith(`${STORAGE_KEY_PREFIX}:`);
}

function checkpointKey(serverSessionId?: string): string {
  return serverSessionId
    ? `${STORAGE_KEY_PREFIX}:${serverSessionId}`
    : LEGACY_STORAGE_KEY;
}

/**
 * Per-key write serialization. Every checkpoint mutation for a key
 * (write / phase update / resource-URL update / pause / restore / clear) is
 * a read-modify-write against chrome.storage.session; run concurrently, a
 * slow phase update could re-write a checkpoint AFTER the download's
 * teardown cleared it, resurrecting a finished download as an
 * "interrupted" one. Chaining every mutation for the same key onto one
 * promise makes them apply in call order, so a clear issued last always
 * lands last. A failed operation never blocks the chain.
 */
const keyChains = new Map<string, Promise<unknown>>();

function serializeOnKey<T>(key: string, op: () => Promise<T>): Promise<T> {
  const previous = keyChains.get(key) ?? Promise.resolve();
  const run = previous.then(op, op);
  const tail = run.then(
    () => undefined,
    () => undefined,
  );
  keyChains.set(key, tail);
  void tail.then(() => {
    if (keyChains.get(key) === tail) keyChains.delete(key);
  });
  return run;
}

export interface ResourceUrlEntry {
  url: string;
  path: string;
  contentType: string;
  /**
   * Resource size in bytes (from the upload task). Metadata only — blobs are
   * never persisted to storage (design D4.4).
   */
  size?: number;
}

export interface DownloadCheckpoint {
  downloadInterrupted: boolean;
  serverSessionId?: string;
  tabId?: number;
  tabUrl?: string;
  phase: string;
  /**
   * (multipage-download-fixes D2 / task 4.4) Phase the download was in
   * BEFORE it paused — set by pauseCheckpoint(), restored by
   * restoreCheckpointPhase(). Present only while a pause is held.
   */
  previousPhase?: string;
  timestamp: number;
  resourceUrls?: ResourceUrlEntry[];
}

/**
 * (multipage-download-fixes D2 / task 4.4) Checkpoint phase used while a
 * pause is held. A `paused` checkpoint is NOT an interrupted download:
 * worker-wake detection must route it to the parked path (Paused card with
 * Resume/Stop), never to the interrupted card.
 */
export const PAUSED_CHECKPOINT_PHASE = "paused";

/**
 * (multipage-download-fixes D2 / task 4.4) Flip the checkpoint for
 * `serverSessionId` to the `paused` phase while a pause is held, recording
 * the prior phase so resume can restore it. No-op if no checkpoint exists
 * (non-server downloads never park) or the checkpoint is already paused.
 */
export async function pauseCheckpoint(serverSessionId?: string): Promise<void> {
  const key = checkpointKey(serverSessionId);
  return serializeOnKey(key, async () => {
    const existing = await readCheckpointByKey(key);
    if (existing && existing.phase !== PAUSED_CHECKPOINT_PHASE) {
      existing.previousPhase = existing.phase;
      existing.phase = PAUSED_CHECKPOINT_PHASE;
      await chrome.storage?.session?.set({ [key]: existing });
      logger.debug(
        `[Checkpoint] Paused (previous phase=${existing.previousPhase ?? "unknown"})`,
      );
    }
  });
}

/**
 * (multipage-download-fixes D2 / task 4.4) Restore the checkpoint phase the
 * download had before the pause (upstream transitions to
 * uploading/assembling keep working on resume). No-op if no checkpoint.
 */
export async function restoreCheckpointPhase(
  serverSessionId?: string,
): Promise<void> {
  const key = checkpointKey(serverSessionId);
  return serializeOnKey(key, async () => {
    const existing = await readCheckpointByKey(key);
    if (existing && existing.phase === PAUSED_CHECKPOINT_PHASE) {
      existing.phase = existing.previousPhase ?? "scraping";
      delete existing.previousPhase;
      await chrome.storage?.session?.set({ [key]: existing });
      logger.debug(
        `[Checkpoint] Pause lifted — phase restored: ${existing.phase}`,
      );
    }
  });
}

/** Persist a checkpoint to session storage, keyed by server session id. */
export async function writeCheckpoint(
  data: Omit<DownloadCheckpoint, "downloadInterrupted" | "timestamp">,
): Promise<void> {
  const checkpoint: DownloadCheckpoint = {
    ...data,
    downloadInterrupted: true,
    timestamp: Date.now(),
  };
  const key = checkpointKey(data.serverSessionId);
  return serializeOnKey(key, async () => {
    await chrome.storage?.session?.set({ [key]: checkpoint });
    logger.debug(
      `[Checkpoint] Written: phase=${data.phase} session=${data.serverSessionId ?? "none"}`,
    );
  });
}

/**
 * Update only the phase field of the checkpoint for `serverSessionId`.
 * No-op if none exists. When no session id is given, the legacy global key
 * is updated.
 */
export async function updateCheckpointPhase(
  phase: string,
  serverSessionId?: string,
): Promise<void> {
  const key = checkpointKey(serverSessionId);
  return serializeOnKey(key, async () => {
    const existing = await readCheckpointByKey(key);
    if (existing) {
      existing.phase = phase;
      await chrome.storage?.session?.set({ [key]: existing });
      logger.debug(`[Checkpoint] Phase updated: ${phase}`);
    }
  });
}

/**
 * Read the checkpoint for a specific download, or — when no session id is
 * given — the most recent checkpoint across all downloads (backward-compatible
 * single-checkpoint view used by the panel interrupt flow).
 */
export async function readCheckpoint(
  serverSessionId?: string,
): Promise<DownloadCheckpoint | null> {
  if (serverSessionId) {
    return readCheckpointByKey(checkpointKey(serverSessionId));
  }
  const all = await readAllCheckpoints();
  return all[0] ?? null;
}

/**
 * Enumerate ALL per-download checkpoints currently in session storage
 * (startup detection must handle multiple concurrent interrupted downloads).
 * Returned newest-first.
 */
export async function readAllCheckpoints(): Promise<DownloadCheckpoint[]> {
  if (!chrome.storage?.session) return [];
  const everything = await chrome.storage.session.get(null);
  const checkpoints: DownloadCheckpoint[] = [];
  for (const [key, value] of Object.entries(everything ?? {})) {
    if (isCheckpointKey(key) && value && typeof value === "object") {
      checkpoints.push(value as DownloadCheckpoint);
    }
  }
  checkpoints.sort((a, b) => (b.timestamp ?? 0) - (a.timestamp ?? 0));
  return checkpoints;
}

/** Update the resourceUrls field of the checkpoint for `serverSessionId`. */
export async function updateCheckpointResourceUrls(
  resourceUrls: ResourceUrlEntry[],
  serverSessionId?: string,
): Promise<void> {
  const key = checkpointKey(serverSessionId);
  return serializeOnKey(key, async () => {
    const existing = await readCheckpointByKey(key);
    if (existing) {
      existing.resourceUrls = resourceUrls;
      await chrome.storage?.session?.set({ [key]: existing });
      logger.debug(
        `[Checkpoint] Resource URLs updated: ${resourceUrls.length} entries ` +
          `(session=${serverSessionId ?? "none"})`,
      );
    }
  });
}

/**
 * Clear the checkpoint for `serverSessionId`.
 *
 * (Fix D.2 — dismiss scoping) Callers MUST scope their clear:
 *   - `clearCheckpoint(sessionId)` clears ONLY that download's checkpoint
 *     (plus the legacy global key when it holds THIS session's checkpoint).
 *   - `clearCheckpoint(undefined, { all: true })` clears every checkpoint —
 *     the explicit opt-in replaces the accidental global wipe.
 *   - `clearCheckpoint()` with neither a session id nor the all-flag is a
 *     NO-OP (logged), so an unscoped call can never destroy a concurrent
 *     download's recovery state.
 */
export async function clearCheckpoint(
  serverSessionId?: string,
  options?: { all?: boolean },
): Promise<void> {
  if (!chrome.storage?.session) return;
  if (serverSessionId) {
    const storage = chrome.storage.session;
    // Serialized behind every pending mutation of this checkpoint, so an
    // earlier un-awaited phase update can never re-create it afterwards.
    await serializeOnKey(checkpointKey(serverSessionId), async () => {
      const keys = [checkpointKey(serverSessionId)];
      const legacy = await readCheckpointByKey(LEGACY_STORAGE_KEY);
      if (legacy && legacy.serverSessionId === serverSessionId) {
        keys.push(LEGACY_STORAGE_KEY);
      }
      await storage.remove(keys);
      logger.debug(`[Checkpoint] Cleared (session=${serverSessionId})`);
    });
    return;
  }
  if (options?.all !== true) {
    console.warn(
      "[Checkpoint] clearCheckpoint() without a session id and without " +
        "{ all: true } is a no-op — pass the session id to scope the clear.",
    );
    return;
  }
  const everything = await chrome.storage.session.get(null);
  const keys = Object.keys(everything ?? {}).filter(isCheckpointKey);
  if (keys.length > 0) {
    await chrome.storage.session.remove(keys);
  }
  logger.debug(`[Checkpoint] Cleared (${keys.length} key(s))`);
}

async function readCheckpointByKey(
  key: string,
): Promise<DownloadCheckpoint | null> {
  if (!chrome.storage?.session) return null;
  const result = await chrome.storage.session.get(key);
  return (result[key] as DownloadCheckpoint) ?? null;
}
