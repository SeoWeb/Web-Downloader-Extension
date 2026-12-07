import { useTranslation } from "react-i18next";
import { CloudOff, RefreshCw } from "lucide-react";

/**
 * Download-service-unreachable banner (extension-upgrade-cloud-mode-ux
 * D3 / task 3.3).
 *
 * A NON-BLOCKING advisory: the opening SERVER_HEALTH_CHECK probe failed,
 * so downloads may fail — but the form stays usable (the D2 Retry-only
 * error state covers an actual failed download). The Retry button re-runs
 * the health check.
 */
export function ServiceUnreachableBanner({ onRetry }: { onRetry: () => void }) {
  const { t } = useTranslation();

  return (
    <div
      className="mb-4 flex items-center gap-3 rounded-lg border border-amber-200 bg-amber-50 p-3"
      data-testid="service-unreachable-banner"
    >
      <CloudOff className="w-5 h-5 text-amber-500 flex-shrink-0" />
      <p className="text-sm text-amber-700 flex-1">
        {t("status.serviceUnreachable")}
      </p>
      <button
        onClick={onRetry}
        className="btn-secondary flex items-center gap-2 cursor-pointer flex-shrink-0"
      >
        <RefreshCw className="w-4 h-4" />
        {t("status.retryServer")}
      </button>
    </div>
  );
}
