import { IStorageAdapter } from "./storage/server-storage-adapter";
import {
  addCssFiles,
  addJsFiles,
  addDocumentFiles,
  addImageFiles,
} from "./fileHandlers";
import { DownloadContext } from "./download-state";
import type { ResourceFailureTally } from "./urlUtils";

/**
 * (design D6 / tasks 6.1–6.2) Fire-and-forget panel push — local twin of
 * download-core's pushToPanelSafely (importing it directly would create a
 * module cycle: download-core imports this module to inject the callback).
 *
 * The injected `sendMessage` callback returns the panel-delivery promise
 * (messageWorker's addMessage → sendMessageToPanel), so when the side panel
 * is closed every push rejects with "Receiving end does not exist". Catch
 * and log those failures at debug level so a failed push never becomes an
 * unhandled rejection in the service worker and never affects the download
 * pipeline. A successful push behaves exactly as the bare call did.
 */
function pushToPanelSafely(
  sendMessage: (message: string | { key: string; options?: any }) => unknown,
  message: string | { key: string; options?: any },
): void {
  try {
    Promise.resolve(sendMessage(message)).catch((err) => {
      console.debug(
        "[download-processors] panel push failed (ignored):",
        err instanceof Error ? err.message : err,
      );
    });
  } catch (err) {
    console.debug(
      "[download-processors] panel push failed (ignored):",
      err instanceof Error ? err.message : err,
    );
  }
}

/**
 * Options forwarded to the file handlers (D2 / tasks 1.5 + 3.1).
 *
 * `documentUrl` is the URL of the page the raw URLs were extracted from.
 * Handlers resolve relative URLs against it (falling back to the origin)
 * so nested pages resolve correctly. For linked pages this is the linked
 * page's own URL, which keeps the scraper's dedup filter aligned with the
 * fetchers (task 1.6).
 */
export interface HandlerOptions {
  documentUrl?: string;
  /**
   * Shared accumulator for failed resource fetches. When provided, it is
   * forwarded to every handler so their failCounts land under their own
   * category key; download-core sums it for the scrape-complete signal.
   */
  failureTally?: ResourceFailureTally;
  /**
   * The download's stop signal. Once aborted, the handlers stop enqueueing
   * new fetches so the asset phase drains promptly after a user Stop.
   * Defaults to the context's download-level abort signal.
   */
  signal?: AbortSignal;
}

/**
 * Build the per-handler options: the document URL plus the failure tally
 * and stop signal, each defaulting to the per-download context's (so every
 * handler call of a download feeds the same tally and observes its Stop).
 */
function handlerRunOptions(
  documentUrl: string,
  context?: DownloadContext,
  options?: HandlerOptions,
): {
  documentUrl: string;
  failureTally?: ResourceFailureTally;
  signal?: AbortSignal;
} {
  return {
    documentUrl,
    failureTally: options?.failureTally ?? context?.failureTally,
    signal: options?.signal ?? context?.abortController?.signal,
  };
}

/**
 * Merge filename maps into ONE map for upload (fix G).
 *
 * The first map (images) is copied first; every following map's entries are
 * added only when the key is not already present — earlier categories are
 * never clobbered on the (rare) shared-URL collision. Sequential guarded
 * set loops, deliberately not spread merges.
 */
export function mergeFilenameMaps(
  primary?: Map<string, string>,
  ...others: Array<Map<string, string> | undefined>
): Map<string, string> {
  const merged = new Map<string, string>();
  for (const [key, value] of primary ?? []) {
    merged.set(key, value);
  }
  for (const source of others) {
    for (const [key, value] of source ?? []) {
      if (!merged.has(key)) merged.set(key, value);
    }
  }
  return merged;
}

/**
 * Download the page's stylesheets and scripts.
 *
 * Returns the merged filename map from both handlers (raw reference AND
 * absolute URL → archive path), mirroring processImages — the caller
 * uploads one combined map to the server (fix G).
 */
export async function processAssets(
  data: { css: string[]; js: string[] },
  storage: IStorageAdapter,
  tabUrl: string,
  sendMessage: (message: string | { key: string; options?: any }) => void,
  context?: DownloadContext,
  options?: HandlerOptions,
): Promise<Map<string, string>> {
  const documentUrl = options?.documentUrl ?? tabUrl;
  let cssMap: Map<string, string> | undefined;
  let jsMap: Map<string, string> | undefined;

  if (data.css?.length) {
    pushToPanelSafely(sendMessage, {
      key: "status.downloadingCss",
      options: { count: data.css.length },
    });
    cssMap = await addCssFiles(
      data.css,
      storage,
      tabUrl,
      sendMessage,
      context?.downloadId,
      handlerRunOptions(documentUrl, context, options),
    );
    pushToPanelSafely(sendMessage, { key: "status.cssDownloaded" });
  }

  if (data.js?.length) {
    pushToPanelSafely(sendMessage, {
      key: "status.downloadingJs",
      options: { count: data.js.length },
    });
    jsMap = await addJsFiles(
      data.js,
      storage,
      tabUrl,
      sendMessage,
      context?.downloadId,
      handlerRunOptions(documentUrl, context, options),
    );
    pushToPanelSafely(sendMessage, { key: "status.jsDownloaded" });
  }

  return mergeFilenameMaps(cssMap, jsMap);
}

/**
 * Download the page's document links.
 *
 * Returns the document filename map (raw attribute AND absolute URL →
 * archive path), mirroring processImages (fix G).
 */
export async function processDocuments(
  documents: string[],
  storage: IStorageAdapter,
  tabUrl: string,
  sendMessage: (message: string | { key: string; options?: any }) => void,
  context?: DownloadContext,
  options?: HandlerOptions,
): Promise<Map<string, string>> {
  if (!documents?.length) return new Map<string, string>();

  const documentUrl = options?.documentUrl ?? tabUrl;

  pushToPanelSafely(sendMessage, {
    key: "status.downloadingDocuments",
    options: { count: documents.length },
  });
  const docMap = await addDocumentFiles(
    documents,
    storage,
    tabUrl,
    sendMessage,
    context?.downloadId,
    handlerRunOptions(documentUrl, context, options),
  );
  pushToPanelSafely(sendMessage, { key: "status.documentsDownloaded" });
  return mergeFilenameMaps(docMap);
}

export async function processImages(
  images: string[],
  storage: IStorageAdapter,
  tabUrl: string,
  sendMessage: (message: string | { key: string; options?: any }) => void,
  context?: DownloadContext,
  options?: HandlerOptions,
): Promise<Map<string, string>> {
  if (!images?.length) return new Map();

  const documentUrl = options?.documentUrl ?? tabUrl;

  pushToPanelSafely(sendMessage, {
    key: "status.downloadingImages",
    options: { count: images.length },
  });
  const filenameMap = await addImageFiles(
    images,
    storage,
    tabUrl,
    sendMessage,
    context?.downloadId,
    handlerRunOptions(documentUrl, context, options),
  );
  pushToPanelSafely(sendMessage, { key: "status.imagesDownloaded" });
  return filenameMap;
}
