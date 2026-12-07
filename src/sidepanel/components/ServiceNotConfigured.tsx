import { useTranslation } from "react-i18next";
import { ServerOff } from "lucide-react";

/**
 * Download-service-not-configured state (extension-upgrade-cloud-mode-ux
 * D3 / task 3.3).
 *
 * Rendered in place of the download form when the background reports an
 * unconfigured server URL (no VITE_SERVER_URL — possible only in dev/test
 * builds; production builds fail fast on it). Downloading is unavailable:
 * the form (and with it the Download button) is replaced by this card.
 */
export function ServiceNotConfigured() {
  const { t } = useTranslation();

  return (
    <div className="pt-4 animate-fade-in">
      <div className="card p-6 bg-gradient-to-b from-amber-50 to-white border-amber-200 space-y-3">
        <div className="flex items-center gap-3">
          <ServerOff className="w-8 h-8 text-amber-500 flex-shrink-0" />
          <h3 className="font-bold text-slate-800">
            {t("status.serviceNotConfigured")}
          </h3>
        </div>
      </div>
    </div>
  );
}
