/**
 * Typed error-code layer.
 *
 * The background/service worker has no reliable translator and the server
 * (and Chrome) speak English, so raw `Error.message` text must never be
 * interpolated into a translated sentence. Instead:
 *
 *   - background code attaches a machine `errorCode` (see `classifyError`)
 *     next to the human message in `{ key, options: { error, errorCode } }`
 *     pushes and `{ success: false, error, errorCode }` responses;
 *   - the side panel maps the code to a translated text with
 *     `localizeError` / `localizeMessage`; unknown codes (and text that
 *     cannot be classified) fall back to the generic `errors.unknown`.
 *
 * Raw detail stays in console logs only. No chrome.* access — pure/testable.
 */

export type ErrorCode =
  | "unknown"
  | "invalidCredentials"
  | "emailTaken"
  | "authFailed"
  | "rateLimited"
  | "sessionLimit"
  | "sessionFull"
  | "urlNotAllowed"
  | "noActiveSession"
  | "serverUnavailable"
  | "network"
  | "timeout"
  | "cloudSizeLimit"
  | "cloudAssetLimit"
  | "cloudUploadFailed"
  | "cloudNotConfigured"
  | "cloudPushInFlight"
  | "htmlChunkUploadFailed"
  | "downloadNetworkFailed"
  | "downloadNoSpace"
  | "downloadFileFailed"
  | "downloadBlocked"
  | "downloadTooLarge"
  | "downloadServerFailed"
  | "downloadInterrupted";

/** Translation key per code (existing keys reused where one fits). */
export const ERROR_CODE_KEYS: Record<ErrorCode, string> = {
  unknown: "errors.unknown",
  invalidCredentials: "errors.invalidCredentials",
  emailTaken: "errors.emailTaken",
  authFailed: "status.authFailed",
  rateLimited: "errors.rateLimited",
  sessionLimit: "status.sessionLimitExceeded",
  sessionFull: "errors.sessionFull",
  urlNotAllowed: "errors.urlNotAllowed",
  noActiveSession: "errors.noActiveSession",
  serverUnavailable: "status.serverUnavailable",
  network: "status.networkError",
  timeout: "errors.timeout",
  cloudSizeLimit: "errors.cloudSizeLimit",
  cloudAssetLimit: "errors.cloudAssetLimit",
  cloudUploadFailed: "errors.cloudUploadFailed",
  cloudNotConfigured: "errors.cloudNotConfigured",
  cloudPushInFlight: "errors.cloudPushInFlight",
  htmlChunkUploadFailed: "errors.htmlChunkUploadFailed",
  downloadNetworkFailed: "errors.downloadNetworkFailed",
  downloadNoSpace: "errors.downloadNoSpace",
  downloadFileFailed: "errors.downloadFileFailed",
  downloadBlocked: "errors.downloadBlocked",
  downloadTooLarge: "errors.downloadTooLarge",
  downloadServerFailed: "errors.downloadServerFailed",
  downloadInterrupted: "errors.downloadInterrupted",
};

export function isErrorCode(value: unknown): value is ErrorCode {
  return (
    typeof value === "string" &&
    Object.prototype.hasOwnProperty.call(ERROR_CODE_KEYS, value)
  );
}

/** Chrome `DownloadInterruptReason` -> code. */
export function classifyDownloadInterrupt(
  reason: string | undefined,
): ErrorCode {
  const r = (reason ?? "").toUpperCase();
  if (r === "FILE_NO_SPACE") return "downloadNoSpace";
  if (r === "FILE_TOO_LARGE") return "downloadTooLarge";
  if (r.startsWith("NETWORK_")) return "downloadNetworkFailed";
  if (r.startsWith("SERVER_")) return "downloadServerFailed";
  if (
    r === "FILE_BLOCKED" ||
    r === "FILE_SECURITY_CHECK_FAILED" ||
    r === "FILE_VIRUS_INFECTED" ||
    r === "FILE_ACCESS_DENIED"
  ) {
    return "downloadBlocked";
  }
  if (r.startsWith("FILE_")) return "downloadFileFailed";
  return "downloadInterrupted";
}

const CHROME_INTERRUPT_RE = /^(NETWORK|FILE|SERVER|CRASH)_?[A-Z_]*$/;

export interface ErrorLike {
  message?: unknown;
  statusCode?: unknown;
  status?: unknown;
  errorCode?: unknown;
  name?: unknown;
}

/**
 * Classify an Error / message string by stable codes first (HTTP status,
 * server `error` code) and then by stable substrings of known server texts.
 * Returns "unknown" when nothing matches.
 */
export function classifyError(err: unknown, hintStatus?: number): ErrorCode {
  const o: ErrorLike = err && typeof err === "object" ? (err as ErrorLike) : {};
  const text = (
    typeof err === "string"
      ? err
      : typeof o.message === "string"
        ? o.message
        : ""
  ).toLowerCase();
  const status =
    hintStatus ??
    (typeof o.statusCode === "number"
      ? o.statusCode
      : typeof o.status === "number"
        ? o.status
        : undefined);
  const code = typeof o.errorCode === "string" ? o.errorCode : "";

  if (isErrorCode(code)) return code;
  if (
    code === "session_limit_exceeded" ||
    text.includes("session_limit_exceeded")
  )
    return "sessionLimit";
  if (code === "url_not_allowed" || text.includes("url_not_allowed"))
    return "urlNotAllowed";
  if (text.includes("no active server session")) return "noActiveSession";

  // Cloud (archive_client.py) — stable substrings.
  if (text.includes("cloud limit")) return "cloudSizeLimit";
  if (text.includes("cloud asset limit")) return "cloudAssetLimit";
  if (text.includes("cloud upload failed")) return "cloudUploadFailed";
  if (text.includes("archive service not configured"))
    return "cloudNotConfigured";
  if (text.includes("already in flight")) return "cloudPushInFlight";

  if (text.includes("html chunk upload")) return "htmlChunkUploadFailed";

  // Chrome download interrupt reasons (raw reason strings).
  if (typeof err === "string" && CHROME_INTERRUPT_RE.test(err.trim())) {
    return classifyDownloadInterrupt(err.trim());
  }
  if (text.includes("download was interrupted")) return "downloadInterrupted";

  if (status === 413) return "sessionFull";
  if (status === 429) return "rateLimited";
  if (status === 409 && o.name === "PagePocketAuthError") return "emailTaken";
  if (status === 401) {
    return o.name === "PagePocketAuthError"
      ? "invalidCredentials"
      : "authFailed";
  }
  if (status !== undefined && status >= 500) return "serverUnavailable";
  if (
    (typeof o.name === "string" && /timeout/i.test(o.name)) ||
    /timed? ?out|timeout|too long/.test(text)
  ) {
    return "timeout";
  }
  if (/network|failed to fetch|connection|offline/.test(text)) return "network";
  return "unknown";
}

/** Shared by background pushes: `{ error: <raw, for logs>, errorCode }`. */
export function errorOptions(err: unknown): {
  error: string;
  errorCode: ErrorCode;
} {
  return {
    error: err instanceof Error ? err.message : String(err ?? ""),
    errorCode: classifyError(err),
  };
}

type TFn = (key: string, options?: any) => unknown;

/** Translated, user-safe text for an error. Never returns raw English. */
export function localizeError(
  t: TFn,
  err: unknown,
  errorCode?: unknown,
): string {
  const code: ErrorCode = isErrorCode(errorCode)
    ? errorCode
    : classifyError(err);
  return String(t(ERROR_CODE_KEYS[code]));
}

/**
 * Resolve `options.error` of a `{ key, options }` status message into
 * translated text, so templates like "Download failed: {{error}}" never show
 * raw English. Messages without an `error` option pass through untouched.
 */
export function localizeMessage<M>(t: TFn, message: M): M {
  const m = message as any;
  if (
    !m ||
    typeof m !== "object" ||
    !m.options ||
    typeof m.options !== "object" ||
    !("error" in m.options)
  ) {
    return message;
  }
  const { errorCode, ...rest } = m.options;
  return {
    ...m,
    options: { ...rest, error: localizeError(t, m.options.error, errorCode) },
  };
}
