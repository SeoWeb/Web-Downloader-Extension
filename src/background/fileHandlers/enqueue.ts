import { requestQueue } from "../../utils/RequestQueue";
import { RequestQueueError } from "../../types/queue";
import type { QueuedRequest, RequestResult } from "../../types/queue";
import type { FileHandlerOptions } from "../urlUtils";

/** Outcome of a queued fetch — either a result or the failure. */
export type QueueOutcome =
  | { ok: true; result: RequestResult }
  | { ok: false; error: unknown };

/**
 * Handler options as seen by the file handlers: the shared
 * {@link FileHandlerOptions} plus the download's stop signal.
 *
 * `signal` is the per-download abort signal (user pressed Stop). Once it is
 * aborted the handlers stop enqueueing new fetches — every remaining
 * resource settles immediately as a `cancelled` failure — so the asset
 * phase drains promptly and the flow reaches its salvage/cancel report.
 * (Already-queued/in-flight fetches are purged by the caller via
 * `requestQueue.clearDownload(downloadId)`.)
 */
export type HandlerRunOptions = FileHandlerOptions & { signal?: AbortSignal };

/** Per-download scoping applied to every handler fetch. */
export interface QueueScope {
  /** Tag for scoped teardown (`requestQueue.clearDownload`). */
  downloadId?: string;
  /** The download's stop signal — no new fetches once aborted. */
  signal?: AbortSignal;
  /**
   * Absolute URL of the archived document the resource was found in —
   * drives the RequestQueue fetch security policy (credential scoping,
   * private-host gating).
   */
  documentUrl?: string;
}

/**
 * Enqueue one fetch on the shared RequestQueue and settle to a plain
 * outcome (never throws).
 *
 * The request is tagged with `downloadId` so scoped teardown
 * (`requestQueue.clearDownload(downloadId)`) — on stop and on download end —
 * purges exactly this download's queued/in-flight/retry state without
 * touching a concurrent download's requests.
 */
export function enqueueRequest(
  request: Omit<QueuedRequest, "id" | "status" | "queuedAt">,
  scope: QueueScope = {},
): Promise<QueueOutcome> {
  if (scope.signal?.aborted) {
    return Promise.resolve({
      ok: false,
      error: new RequestQueueError("Download was cancelled", "cancelled"),
    });
  }
  return new Promise<QueueOutcome>((resolve) => {
    requestQueue
      .enqueue({
        ...request,
        ...(scope.downloadId ? { downloadId: scope.downloadId } : {}),
        ...(scope.documentUrl ? { documentUrl: scope.documentUrl } : {}),
        onComplete: (result) => resolve({ ok: true, result }),
        onError: (error) => resolve({ ok: false, error }),
      })
      .catch((error) => resolve({ ok: false, error }));
  });
}
