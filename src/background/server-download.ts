/**
 * Server Download Handler — manages the server-mode download lifecycle:
 * assembly polling, download triggering, and local fallback.
 *
 * Tasks 11.1–11.4 of the server-side-microservice migration.
 *
 * Key behaviors:
 * - (11.1) Server-side download flow
 * - (11.2) Uses chrome.downloads.download with server URL and custom filename
 * - (11.3) Polls session status with adaptive intervals after finalize until ready/failed
 *          with a 35-minute timeout (AssemblyTimeoutError — assembly-timeout envelope)
 * - (11.4) Offers local fallback when server fails or times out
 */

import {
  ServerClient,
  ServerUnavailableError,
  AuthenticationError,
  ConfigurationError,
  AssemblyTimeoutError,
  assertSecureBaseUrl,
  upgradeInsecureServerUrl,
  SessionStatusResponse,
  serverClient as defaultServerClient,
} from "./server-client";
import {
  normalizeCloudErrorCode,
  type CloudErrorCode,
} from "../common/cloud-failure";
import { trackDownload } from "./download-state";

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

/** Result of a successful server download trigger. */
export interface ServerDownloadResult {
  /** The chrome.downloads.download ID. */
  downloadId: number;
  /** The server download URL used. */
  downloadUrl: string;
  /** Filename assigned to the download. */
  filename: string;
  /** PagePocket cloud page ID when server pushed to cloud instead of ZIP. */
  cloudPageId?: string;
  /** Cloud push error message when server cloud push failed. */
  cloudError?: string;
  /** Machine-readable reason for `cloudError` / `cloudFallback`. */
  cloudErrorCode?: CloudErrorCode;
  /**
   * Cloud push failed but the server built the ZIP as a fallback and it was
   * downloaded normally (this result then carries the usual ZIP fields).
   */
  cloudFallback?: { code: CloudErrorCode; error: string };
}

/** Callback type for status updates during assembly polling. */
export type AssemblyStatusCallback = (
  status: string,
  phase: string | null,
  progressPct: number | null,
  /** Seconds elapsed since assembly started (additive; null/undefined on older servers). */
  elapsedSeconds?: number | null,
) => void;

/** Callback type for offering local fallback to the user. */
export type LocalFallbackCallback = (
  reason:
    | "server_unavailable"
    | "assembly_timeout"
    | "assembly_failed"
    | "auth_failed",
  errorMessage: string,
) => Promise<boolean>; // returns true if user chose local fallback

/** Thrown when the server reports that assembly has failed (status === "failed"). */
export class AssemblyFailedError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "AssemblyFailedError";
  }
}

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

/**
 * Assembly timeout envelope (task 6.1 / design D10 —
 * harden-backend-security-and-ops).
 *
 * Server worst case for a cloud assembly: 3 sequential gRPC push calls at
 * 600 s each + up to 120 s queue wait = 32 minutes. The old 5-minute client
 * timeout abandoned assemblies the server was still actively completing
 * (guaranteed false failures). 35 minutes covers the worst case with margin.
 */
const ASSEMBLY_TIMEOUT_MS = 35 * 60 * 1000; // 35 minutes

/** Adaptive polling interval: fast for quick assemblies, slower for long ones. */
function getPollInterval(elapsedMs: number): number {
  if (elapsedMs < 6000) return 1000; // 1s for first 6s
  if (elapsedMs < 30000) return 2000; // 2s for 6-30s
  if (elapsedMs < 60000) return 3000; // 3s for 30-60s
  return 5000; // 5s after 60s
}

// ---------------------------------------------------------------------------
// ServerDownloadHandler
// ---------------------------------------------------------------------------

/**
 * Handles the server-mode download lifecycle: after the extension finalizes
 * a session, this handler polls for assembly completion and triggers the
 * download via chrome.downloads.download when the ZIP is ready.
 *
 * Unlike the previous local-mode flow (which delegated to the side panel for
 * blob URL creation), server downloads use a direct URL — no panel needed.
 */
export class ServerDownloadHandler {
  private readonly serverClient: ServerClient;

  constructor(serverClient: ServerClient) {
    this.serverClient = serverClient;
  }

  // -----------------------------------------------------------------------
  // Public API
  // -----------------------------------------------------------------------

  /**
   * (11.3) Poll the server for assembly completion after finalization.
   *
   * Polls `getSessionStatus` with adaptive intervals (1s→2s→3s→5s) until:
   * - status === "ready" → returns the session status (with download URL)
   * - status === "failed" → throws an error with the server's error message
   * - timeout (35 minutes) → throws AssemblyTimeoutError
   *
   * Cancellation (D7 / task 4.2) is caller-scoped: pass an AbortSignal to
   * cancel this polling loop only. There is no shared/singleton controller,
   * so two concurrent downloads never cancel each other's polling.
   *
   * @param sessionId The server session ID to poll
   * @param onStatusUpdate Optional callback for progress updates during polling
   * @param signal Optional caller-supplied signal — aborting it cancels this
   *   poll loop (rejects with AbortError) without affecting other polls
   * @returns The final session status when assembly is complete
   */
  async pollAssemblyStatus(
    sessionId: string,
    onStatusUpdate?: AssemblyStatusCallback,
    signal?: AbortSignal,
  ): Promise<SessionStatusResponse> {
    const startTime = Date.now();

    // eslint-disable-next-line no-constant-condition
    while (true) {
      // Check for cancellation
      if (signal?.aborted) {
        throw new DOMException("Assembly polling was cancelled", "AbortError");
      }

      // Check for timeout
      const elapsed = Date.now() - startTime;
      if (elapsed >= ASSEMBLY_TIMEOUT_MS) {
        throw new AssemblyTimeoutError(
          `Server assembly did not complete within ${ASSEMBLY_TIMEOUT_MS / 1000} seconds. ` +
            "You can try again or download locally.",
        );
      }

      // Poll server status
      let status: SessionStatusResponse;
      try {
        status = await this.serverClient.getSessionStatus(sessionId);
      } catch (err) {
        // If the server is temporarily unreachable during polling,
        // we don't immediately fail — we continue polling until timeout.
        // This handles brief network blips gracefully.
        if (err instanceof ServerUnavailableError) {
          // Continue polling — the server may come back
        } else {
          // Non-transient errors (e.g. AuthenticationError) should propagate
          throw err;
        }

        // Wait before next poll and continue
        await sleep(getPollInterval(elapsed), signal);
        continue;
      }

      // Notify caller of current status (elapsedSeconds is undefined-safe:
      // older servers don't send assembly_elapsed_seconds)
      onStatusUpdate?.(
        status.status,
        status.assembly_phase,
        status.assembly_progress_pct,
        status.assembly_elapsed_seconds ?? null,
      );

      if (status.status === "ready") {
        return status;
      }

      if (status.status === "failed") {
        const errorMsg =
          status.error_message ??
          "Server assembly failed with no error message";
        throw new AssemblyFailedError(`Assembly failed: ${errorMsg}`);
      }

      // Status is still "assembling" (or transitional) — wait and poll again
      await sleep(getPollInterval(elapsed), signal);
    }
  }

  /**
   * (11.2) Trigger a download from the server URL using chrome.downloads.download.
   *
   * Unlike the previous local-mode flow that required panel delegation for blob URLs,
   * server downloads use a direct HTTP URL that Chrome can download natively.
   * No side panel interaction is needed.
   *
   * The download URL is first self-healed (a same-host `http://` scheme from
   * a TLS-terminating-proxy misconfig is upgraded to https — see
   * `upgradeInsecureServerUrl`), then validated: plain `http://` with a
   * non-loopback host still throws a ConfigurationError (fail fast per D11 /
   * task 7.4); loopback hosts stay allowed for development.
   *
   * @param downloadUrl The server download URL (from session status)
   * @param filename The desired filename for the download
   * @param tabId Optional tab ID for download tracking
   * @returns The chrome.downloads.download ID
   */
  async triggerServerDownload(
    downloadUrl: string,
    filename: string,
    tabId?: number,
    saveAs: boolean = true,
  ): Promise<number> {
    // Self-heal a same-host http:// scheme BEFORE the strict scheme check
    // (server behind a TLS-terminating proxy reports uvicorn's http scheme —
    // see upgradeInsecureServerUrl), then validate: plain HTTP on a
    // non-loopback host is still refused (D11 / task 7.4), loopback stays
    // allowed for development.
    const secureUrl = upgradeInsecureServerUrl(
      downloadUrl,
      this.serverClient.baseUrl,
    );
    assertSecureBaseUrl(secureUrl, "Download URL");
    // Pin to the configured server origin: a compromised/misbehaving server
    // response must not be able to make chrome.downloads fetch (and save)
    // an arbitrary third-party or intranet URL.
    assertServerOriginUrl(secureUrl, this.serverClient.baseUrl);

    // Use chrome.downloads.download with the server URL directly.
    // No blob URL or panel delegation needed — the URL is a regular HTTP(S) URL.
    const chromeDownloadId = await new Promise<number>((resolve, reject) => {
      chrome.downloads.download(
        {
          url: secureUrl,
          filename,
          saveAs,
        },
        (id) => {
          if (chrome.runtime.lastError) {
            reject(
              new Error(
                `chrome.downloads.download failed: ${chrome.runtime.lastError.message}`,
              ),
            );
          } else if (id === undefined) {
            reject(
              new Error("chrome.downloads.download returned undefined ID"),
            );
          } else {
            resolve(id);
          }
        },
      );
    });

    // Track the download for completion detection
    doTrackDownload(chromeDownloadId, filename, tabId);

    return chromeDownloadId;
  }

  /**
   * (11.1 + 11.3) Full server download lifecycle:
   * finalize → poll → download.
   *
   * Convenience method that combines pollAssemblyStatus and triggerServerDownload
   * into a single call. The caller must have already called
   * ServerClient.finalizeSession() before invoking this method.
   *
   * @param sessionId The server session ID
   * @param tabUrl The original page URL (used to derive the filename)
   * @param isSingleFile Whether the output is a single HTML file (vs ZIP)
   * @param onStatusUpdate Optional callback for assembly progress updates
   * @param tabId Optional tab ID for download tracking
   * @param saveAs Whether to prompt for a save location
   * @param signal Optional caller-supplied abort signal forwarded to polling
   * @returns ServerDownloadResult with the download ID, URL, and filename
   */
  async waitForDownload(
    sessionId: string,
    tabUrl: string,
    isSingleFile: boolean,
    onStatusUpdate?: AssemblyStatusCallback,
    tabId?: number,
    saveAs: boolean = true,
    signal?: AbortSignal,
  ): Promise<ServerDownloadResult> {
    // Poll until assembly is complete
    const status = await this.pollAssemblyStatus(
      sessionId,
      onStatusUpdate,
      signal,
    );

    // Cloud mode: server pushed to PagePocket instead of creating a download
    if (status.cloud_page_id) {
      return {
        downloadId: 0,
        downloadUrl: "",
        filename: "",
        cloudPageId: status.cloud_page_id,
      };
    }

    // Cloud push failed. With `fallback_zip` the server also built the normal
    // ZIP: fall through to the regular ZIP download below and tag the result.
    // Without a fallback ZIP surface the specific error (no download URL).
    let cloudFallback: ServerDownloadResult["cloudFallback"];
    if (status.cloud_error || status.cloud_status === "failed") {
      const code = normalizeCloudErrorCode(status.cloud_error_code);
      const error = status.cloud_error ?? "";
      if (status.fallback_zip === true && status.download_url) {
        cloudFallback = { code, error };
      } else {
        return {
          downloadId: 0,
          downloadUrl: "",
          filename: "",
          cloudError: error,
          cloudErrorCode: code,
        };
      }
    }

    // Extract download URL from status, self-healing a same-host http://
    // scheme (TLS-terminating proxy misconfig — see upgradeInsecureServerUrl)
    // so every downstream consumer — triggerServerDownload and the UI retry
    // buttons fed from ServerDownloadResult — gets the fixed URL.
    const downloadUrl = status.download_url
      ? upgradeInsecureServerUrl(status.download_url, this.serverClient.baseUrl)
      : null;
    if (!downloadUrl) {
      throw new ServerUnavailableError(
        "Assembly completed but no download URL returned by server",
      );
    }

    // Derive a safe filename from the URL. Raw single-file artifacts
    // (output_type "file", text-native-downloads D3) take their extension
    // from the server-provided output_filename — falling back to a
    // content-type map — instead of forcing .zip/.html. The html/zip
    // branches keep byte-identical behavior to before.
    const filename = deriveFilename(tabUrl, isSingleFile, {
      type: status.output_type,
      filename: status.output_filename,
      contentType: status.output_content_type,
    });

    // Trigger the download
    const chromeDownloadId = await this.triggerServerDownload(
      downloadUrl,
      filename,
      tabId,
      saveAs,
    );

    return {
      downloadId: chromeDownloadId,
      downloadUrl,
      filename,
      ...(cloudFallback ? { cloudFallback } : {}),
    };
  }

  /**
   * (11.4) Execute the full server download flow with local fallback support.
   *
   * After finalization, polls for assembly completion. If the server fails,
   * becomes unavailable, or assembly times out, the localFallbackCallback
   * is invoked to offer the user a local download option.
   *
   * @param sessionId The server session ID
   * @param tabUrl The original page URL (used for filename derivation)
   * @param isSingleFile Whether the output is a single HTML file
   * @param onLocalFallback Callback to offer the user a local fallback option
   * @param onStatusUpdate Optional callback for assembly progress updates
   * @param tabId Optional tab ID for download tracking
   * @param saveAs Whether to prompt for a save location
   * @param signal Optional caller-supplied abort signal forwarded to polling
   * @returns ServerDownloadResult, or null if the user chose local fallback
   */
  async downloadWithFallback(
    sessionId: string,
    tabUrl: string,
    isSingleFile: boolean,
    onLocalFallback: LocalFallbackCallback,
    onStatusUpdate?: AssemblyStatusCallback,
    tabId?: number,
    saveAs: boolean = true,
    signal?: AbortSignal,
  ): Promise<ServerDownloadResult | null> {
    try {
      return await this.waitForDownload(
        sessionId,
        tabUrl,
        isSingleFile,
        onStatusUpdate,
        tabId,
        saveAs,
        signal,
      );
    } catch (err) {
      // A cancelled poll (user pressed Stop) must not trigger the fallback
      // offer — the download is being torn down, not failed.
      if (err instanceof DOMException && err.name === "AbortError") {
        throw err;
      }

      // Categorize the error and offer local fallback
      let reason:
        | "server_unavailable"
        | "assembly_timeout"
        | "assembly_failed"
        | "auth_failed";
      let errorMessage: string;

      if (err instanceof AssemblyTimeoutError) {
        reason = "assembly_timeout";
        errorMessage =
          "Server assembly is taking too long. You can try again or download locally.";
      } else if (err instanceof AssemblyFailedError) {
        reason = "assembly_failed";
        errorMessage = err.message;
      } else if (err instanceof ServerUnavailableError) {
        reason = "server_unavailable";
        errorMessage =
          "Server is unavailable. You can try again when the server is back, or download locally.";
      } else if (err instanceof AuthenticationError) {
        reason = "auth_failed";
        errorMessage =
          "Authentication failed. You can try again or download locally.";
      } else {
        reason = "assembly_failed";
        errorMessage =
          err instanceof Error
            ? err.message
            : "An unknown error occurred during server download.";
      }

      // Offer the user a local fallback option
      const choseLocal = await onLocalFallback(reason, errorMessage);

      if (choseLocal) {
        // User chose local fallback — return null so the caller can
        // restart the download using the local pipeline.
        // The caller is responsible for re-scraping the page (with warning).
        return null;
      }

      // User did not choose local fallback — re-throw the error
      throw err;
    }
  }

  // NOTE (D7 / task 4.2): the former singleton `pollingAbortController`
  // field and `cancelPolling()` were removed — polling cancellation is now
  // caller-scoped via the AbortSignal passed to pollAssemblyStatus, so two
  // concurrent downloads can poll and cancel independently.
}

/** Singleton instance for use throughout the extension background context. */
let _serverDownloadHandler: ServerDownloadHandler | null = null;

/**
 * Get the singleton ServerDownloadHandler instance.
 * Lazily initialized to avoid circular dependency at module load time.
 */
export function getServerDownloadHandler(): ServerDownloadHandler {
  if (!_serverDownloadHandler) {
    _serverDownloadHandler = new ServerDownloadHandler(defaultServerClient);
  }
  return _serverDownloadHandler;
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

/**
 * Extension for a raw single-file output (`output_type: "file"`,
 * text-native-downloads D3): derived from the server-provided
 * `output_filename` when it carries one, else mapped from
 * `output_content_type`. The server only ever sends "file" for raw
 * `.md`/`.txt` artifacts — the remaining content types are covered for
 * robustness, and `.bin` is the honest fallback for anything unexpected.
 */
function rawFileExtension(output: {
  filename?: string | null;
  contentType?: string | null;
}): string {
  const filename = output.filename ?? "";
  const dot = filename.lastIndexOf(".");
  if (dot >= 0 && dot < filename.length - 1) {
    const ext = filename.slice(dot + 1).toLowerCase();
    if (/^[a-z0-9]{1,8}$/.test(ext)) {
      return `.${ext}`;
    }
  }

  const contentType = (output.contentType ?? "").toLowerCase();
  if (contentType.startsWith("text/markdown")) return ".md";
  if (contentType.startsWith("text/plain")) return ".txt";
  if (contentType.startsWith("text/html")) return ".html";
  if (contentType.startsWith("application/zip")) return ".zip";
  return ".bin";
}

/**
 * Derive a safe filename from the URL, matching the format used by the
 * server's _derive_filename() and the local download-core.ts logic.
 *
 * Format: hostname-path-timestamp.zip / .html / or — for raw single-file
 * outputs (`output_type: "file"`) — the extension of the server-provided
 * output_filename (fallback: content-type map, see rawFileExtension).
 * Max length: 200 characters.
 */
function deriveFilename(
  tabUrl: string,
  isSingleFile: boolean,
  output?: {
    type?: string | null;
    filename?: string | null;
    contentType?: string | null;
  },
): string {
  let extension: string;
  if (output?.type === "file") {
    extension = rawFileExtension(output);
  } else {
    // html/zip: byte-identical to the previous behavior
    extension = isSingleFile ? ".html" : ".zip";
  }

  try {
    const u = new URL(tabUrl);

    // Remove www prefix
    const domain = u.hostname.replace(/^www\./i, "");

    // Clean hostname: allow only alphanumeric, dots, and hyphens
    const hostname = domain.replace(/[^a-z0-9.-]/gi, "_") || "website";

    // Clean path: allow only alphanumeric, dots, and hyphens
    const pathParts = u.pathname
      .split("/")
      .filter((part) => part.length > 0)
      .map((part) => part.replace(/[^a-z0-9.-]/gi, "-"));

    let safePath = pathParts.join("-");
    if (safePath.length > 50) {
      safePath = safePath.substring(0, 50);
    }

    const baseName = safePath ? `${hostname}-${safePath}` : hostname;
    // Use Unix epoch seconds to match the server-side _derive_filename()
    const timestamp = Math.floor(Date.now() / 1000);

    const maxBase = 200 - extension.length;
    return `${baseName}-${timestamp}`.substring(0, maxBase) + extension;
  } catch {
    // Fallback for invalid URLs
    return `website-${Date.now()}${extension}`;
  }
}

/**
 * Sleep for the specified duration. Resolves early if the abort signal fires.
 */
function sleep(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(new DOMException("Aborted", "AbortError"));
      return;
    }

    const onAbort = () => {
      clearTimeout(timer);
      reject(new DOMException("Aborted", "AbortError"));
    };

    // Remove the abort listener when the timer fires: the polling loop
    // sleeps once per tick on the same long-lived signal, so leaving it
    // attached would accumulate one listener (and closure) per poll.
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);

    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

/**
 * Require a server-supplied URL to be on the configured server's origin
 * (scheme + host + port). The server builds `download_url` from the
 * externally-visible base URL of the very request the extension sent, so a
 * legitimate URL is always same-origin with `serverBaseUrl`.
 *
 * @throws ConfigurationError when unconfigured, unparseable, or cross-origin.
 */
export function assertServerOriginUrl(
  rawUrl: string,
  serverBaseUrl: string,
): void {
  let url: URL;
  let server: URL;
  try {
    url = new URL(rawUrl);
    server = new URL(serverBaseUrl);
  } catch {
    throw new ConfigurationError(
      `Download URL: "${rawUrl}" cannot be validated against the configured ` +
        "server URL",
    );
  }
  if (url.origin !== server.origin) {
    throw new ConfigurationError(
      `Download URL: origin ${url.origin} does not match the configured ` +
        `server origin ${server.origin} — refusing to download`,
    );
  }
}

/**
 * Track a chrome download for completion detection.
 * Track a chrome download for completion detection.
 */
function doTrackDownload(id: number, filename: string, tabId?: number): void {
  trackDownload(id, filename, tabId);
}
