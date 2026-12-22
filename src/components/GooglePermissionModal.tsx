import { useTranslation } from "react-i18next";
import { KeyRound } from "lucide-react";
import { Button } from "./Button";

/**
 * Explains the optional `identity` permission before Chrome's own prompt.
 *
 * `identity` is optional (adding it as a required permission would make
 * Chrome disable the extension on a store update until the user
 * re-approves it). It is only needed for "Continue with Google", so this
 * modal is shown ONLY when the user picks Google sign-in and the
 * permission is not granted yet. Same visual pattern as the
 * server-processing notice.
 *
 * `onAllow` is wired straight to the button's click: the parent must call
 * chrome.permissions.request() synchronously inside it (user gesture).
 */
export function GooglePermissionModal({
  onAllow,
  onCancel,
}: {
  onAllow: () => void;
  onCancel: () => void;
}) {
  const { t } = useTranslation();

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 backdrop-blur-sm animate-fade-in p-4"
      data-testid="google-permission-modal"
      role="dialog"
      aria-modal="true"
      aria-labelledby="google-permission-modal-title"
    >
      <div className="relative w-full max-w-md bg-white rounded-2xl shadow-2xl overflow-hidden animate-scale-in">
        <div className="bg-gradient-to-br from-slate-700 to-slate-900 px-6 pt-6 pb-6 text-white">
          <div className="flex items-center gap-2 mb-2">
            <KeyRound className="h-5 w-5" />
          </div>
          <h2
            id="google-permission-modal-title"
            className="text-lg font-bold leading-snug"
          >
            {t("permissions.identity.title")}
          </h2>
        </div>

        <div className="px-6 pt-5 pb-5 space-y-3 text-sm text-slate-600 leading-relaxed">
          <p>{t("permissions.identity.description")}</p>
          <p>{t("permissions.identity.privacy")}</p>
        </div>

        <div className="px-6 pb-6 flex flex-col gap-2">
          <Button
            onClick={onAllow}
            className="w-full"
            data-testid="google-permission-allow"
          >
            {t("permissions.identity.grant")}
          </Button>
          <Button
            variant="secondary"
            onClick={onCancel}
            className="w-full"
            data-testid="google-permission-cancel"
          >
            {t("permissions.identity.deny")}
          </Button>
        </div>
      </div>
    </div>
  );
}
