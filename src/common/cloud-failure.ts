/**
 * PagePocket storage-full handling — pure decision/mapping helpers shared by
 * the background (pre-flight, post-failure push) and the side panel
 * (reducer, UI). No chrome.* access here so everything is unit-testable.
 */

import { PAGEPOCKET_URL } from "./pagepocket-mode";
import { classifyError, type ErrorCode } from "./error-codes";

/** Server `cloud_error_code` contract. */
export type CloudErrorCode = "storage_full" | "page_quota" | "upload_failed";

/** Subset of the gateway `/archive/storage` snapshot the pre-flight needs. */
export interface StorageUsageSnapshot {
  usedBytes: number | null;
  storageLimitBytes: number | null;
  pagesThisMonth: number | null;
  pageLimitMonthly: number | null;
}

export type PreflightDecision =
  | { block: false }
  | { block: true; reason: "storage_full" | "page_quota" };

/**
 * Pre-flight verdict. Unknown/missing/non-positive limits are treated as
 * "unknown" (never block). Storage-full wins over page quota.
 */
export function decideCloudPreflight(
  usage: StorageUsageSnapshot | null | undefined,
): PreflightDecision {
  if (!usage) return { block: false };
  const { usedBytes, storageLimitBytes, pagesThisMonth, pageLimitMonthly } =
    usage;
  if (
    usedBytes != null &&
    storageLimitBytes != null &&
    storageLimitBytes > 0 &&
    usedBytes >= storageLimitBytes
  ) {
    return { block: true, reason: "storage_full" };
  }
  if (
    pagesThisMonth != null &&
    pageLimitMonthly != null &&
    pageLimitMonthly > 0 &&
    pagesThisMonth >= pageLimitMonthly
  ) {
    return { block: true, reason: "page_quota" };
  }
  return { block: false };
}

/** Terminal pushes for a cloud failure WITHOUT a ZIP fallback. */
const FAILURE_KEY_BY_CODE: Record<CloudErrorCode, string> = {
  storage_full: "status.pagepocketStorageFull",
  page_quota: "status.pagepocketPageQuota",
  upload_failed: "status.pagepocketUploadError",
};

/** Non-terminal pushes announcing a cloud failure that fell back to a ZIP. */
const FALLBACK_KEY_BY_CODE: Record<CloudErrorCode, string> = {
  storage_full: "status.pagepocketFallbackStorageFull",
  page_quota: "status.pagepocketFallbackPageQuota",
  upload_failed: "status.pagepocketFallbackUploadFailed",
};

const CODE_BY_FAILURE_KEY = new Map<string, CloudErrorCode>(
  (Object.entries(FAILURE_KEY_BY_CODE) as [CloudErrorCode, string][]).map(
    ([code, key]) => [key, code],
  ),
);
const CODE_BY_FALLBACK_KEY = new Map<string, CloudErrorCode>(
  (Object.entries(FALLBACK_KEY_BY_CODE) as [CloudErrorCode, string][]).map(
    ([code, key]) => [key, code],
  ),
);

/** Keys of the terminal cloud-failure pushes (no fallback ZIP). */
export const CLOUD_FAILURE_TERMINAL_KEYS: readonly string[] =
  Object.values(FAILURE_KEY_BY_CODE);

export function isCloudFailureTerminalKey(
  key: string | undefined | null,
): boolean {
  return key != null && CODE_BY_FAILURE_KEY.has(key);
}

/** Normalize an unknown server value to a known code (default upload_failed). */
export function normalizeCloudErrorCode(value: unknown): CloudErrorCode {
  return value === "storage_full" || value === "page_quota"
    ? value
    : "upload_failed";
}

export function cloudFailurePush(
  code: CloudErrorCode,
  error: string,
): {
  key: string;
  options: { error: string; errorCode: ErrorCode; code: CloudErrorCode };
} {
  return {
    key: FAILURE_KEY_BY_CODE[code],
    options: { error, errorCode: classifyError(error), code },
  };
}

export function cloudFallbackPush(
  code: CloudErrorCode,
  error: string,
): {
  key: string;
  options: { error: string; errorCode: ErrorCode; code: CloudErrorCode };
} {
  return {
    key: FALLBACK_KEY_BY_CODE[code],
    options: { error, errorCode: classifyError(error), code },
  };
}

/** Reducer helper: classify a cloud-failure push key. */
export function classifyCloudFailureKey(
  key: string,
): { code: CloudErrorCode; fallback: boolean } | null {
  const failure = CODE_BY_FAILURE_KEY.get(key);
  if (failure) return { code: failure, fallback: false };
  const fb = CODE_BY_FALLBACK_KEY.get(key);
  if (fb) return { code: fb, fallback: true };
  return null;
}

/** PagePocket web-app library (where the user frees space / upgrades). */
export function manageStorageUrl(): string | null {
  return PAGEPOCKET_URL ? `${PAGEPOCKET_URL.replace(/\/+$/, "")}/app` : null;
}
