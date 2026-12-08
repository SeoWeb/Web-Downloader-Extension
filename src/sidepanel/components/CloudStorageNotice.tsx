/**
 * PagePocket storage-full UI pieces (pre-flight card, fallback notice,
 * terminal cloud-failure card). Pure presentation — all decisions live in
 * src/common/cloud-failure.ts and the background.
 */

import { useTranslation } from "react-i18next";
import {
  AlertTriangle,
  Cloud,
  Download,
  ExternalLink,
  RefreshCw,
} from "lucide-react";
import {
  manageStorageUrl,
  type CloudErrorCode,
} from "../../common/cloud-failure";
import type { ServerModeState } from "../server-mode-state";

type CloudNotice = NonNullable<ServerModeState["cloudNotice"]>;

function ManageStorageLink() {
  const { t } = useTranslation();
  const url = manageStorageUrl();
  if (!url) return null;
  return (
    <a
      href={url}
      target="_blank"
      rel="noopener noreferrer"
      className="inline-flex items-center gap-1.5 text-sm text-indigo-600 hover:text-indigo-800 font-medium"
    >
      <ExternalLink className="w-3.5 h-3.5" />
      {t("status.pagepocketManageStorage")}
    </a>
  );
}

function useNoticeText() {
  const { t } = useTranslation();
  return (notice: CloudNotice): string => {
    if (notice.fallback) {
      switch (notice.code) {
        case "storage_full":
          return t("status.pagepocketFallbackStorageFull");
        case "page_quota":
          return t("status.pagepocketFallbackPageQuota");
        default:
          return t("status.pagepocketFallbackUploadFailed");
      }
    }
    switch (notice.code) {
      case "storage_full":
        return t("status.pagepocketStorageFull");
      case "page_quota":
        return t("status.pagepocketPageQuota");
      default:
        return t("status.pagepocketUploadError", { error: notice.error ?? "" });
    }
  };
}

/** Amber note shown with a completed ZIP that replaced a failed cloud save. */
export function CloudFallbackNotice({ notice }: { notice: CloudNotice }) {
  const text = useNoticeText()(notice);
  return (
    <div
      className="w-full bg-amber-50 border border-amber-200 rounded-lg p-4 space-y-2 text-left"
      data-testid="cloud-fallback-notice"
    >
      <div className="flex items-start gap-3">
        <AlertTriangle className="w-5 h-5 text-amber-600 flex-shrink-0" />
        <span className="text-sm text-amber-800">{text}</span>
      </div>
      {notice.code !== "upload_failed" && <ManageStorageLink />}
    </div>
  );
}

/** Terminal card: the cloud save failed and no file was produced. */
export function CloudFailureCard({
  notice,
  onRetry,
}: {
  notice: CloudNotice;
  onRetry?: () => void;
}) {
  const { t } = useTranslation();
  const text = useNoticeText()(notice);
  return (
    <div className="pt-8 animate-fade-in" data-testid="cloud-failure-card">
      <div className="card p-6 bg-gradient-to-b from-red-50 to-white border-red-200 space-y-4">
        <div className="flex items-start gap-3">
          <Cloud className="w-8 h-8 text-red-500 flex-shrink-0" />
          <p className="text-sm text-slate-700">{text}</p>
        </div>
        {notice.code !== "upload_failed" && <ManageStorageLink />}
        {notice.code === "upload_failed" && onRetry && (
          <button
            onClick={onRetry}
            className="btn-primary w-full flex items-center justify-center gap-2 cursor-pointer"
          >
            <RefreshCw className="w-4 h-4" />
            {t("status.retryServer")}
          </button>
        )}
      </div>
    </div>
  );
}

/** Pre-flight card: the download did NOT start because the account is full. */
export function CloudPreflightCard({
  reason,
  onDownloadZip,
}: {
  reason: Exclude<CloudErrorCode, "upload_failed">;
  onDownloadZip: () => void;
}) {
  const { t } = useTranslation();
  return (
    <div className="pt-8 animate-fade-in" data-testid="cloud-preflight-card">
      <div className="card p-6 bg-gradient-to-b from-amber-50 to-white border-amber-200 space-y-4">
        <div className="flex items-start gap-3">
          <AlertTriangle className="w-8 h-8 text-amber-500 flex-shrink-0" />
          <div>
            <h3 className="font-bold text-slate-800">
              {t("status.pagepocketCannotSaveTitle")}
            </h3>
            <p className="text-sm text-slate-600 mt-1">
              {reason === "storage_full"
                ? t("status.pagepocketStorageFull")
                : t("status.pagepocketPageQuota")}
            </p>
          </div>
        </div>
        <button
          onClick={onDownloadZip}
          className="btn-primary w-full flex items-center justify-center gap-2 cursor-pointer"
        >
          <Download className="w-4 h-4" />
          {t("status.pagepocketDownloadZipInstead")}
        </button>
        <ManageStorageLink />
      </div>
    </div>
  );
}
