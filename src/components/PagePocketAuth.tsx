import { classifyError, localizeError } from "../common/error-codes";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { Cloud, Loader2, AlertCircle } from "lucide-react";
import { CheckedState } from "@radix-ui/react-checkbox";
import { usePagePocket } from "../hooks/usePagePocket";
import { PagePocketAuthError } from "../background/pagepocket-client";
import { GoogleSignInError } from "../background/google-auth";
import { IS_GOOGLE_SIGN_IN_AVAILABLE } from "../common/pagepocket-mode";
import { Checkbox } from "./Checkbox";
import { GooglePermissionModal } from "./GooglePermissionModal";
import {
  hasIdentityPermission,
  requestIdentityPermission,
} from "../common/permissions";

/** Google brand "G" (Identity guidelines) — no icon package carries it. */
function GoogleIcon() {
  return (
    <svg viewBox="0 0 48 48" className="w-4 h-4" aria-hidden="true">
      <path
        fill="#EA4335"
        d="M24 9.5c3.54 0 6.71 1.22 9.21 3.6l6.85-6.85C35.9 2.38 30.47 0 24 0 14.62 0 6.51 5.38 2.56 13.22l7.98 6.19C12.43 13.72 17.74 9.5 24 9.5z"
      />
      <path
        fill="#4285F4"
        d="M46.98 24.55c0-1.57-.15-3.09-.38-4.55H24v9.02h12.94c-.58 2.96-2.26 5.48-4.78 7.18l7.73 6c4.51-4.18 7.09-10.36 7.09-17.65z"
      />
      <path
        fill="#FBBC05"
        d="M10.53 28.59c-.48-1.45-.76-2.99-.76-4.59s.27-3.14.76-4.59l-7.98-6.19C.92 16.46 0 20.12 0 24c0 3.88.92 7.54 2.56 10.78l7.97-6.19z"
      />
      <path
        fill="#34A853"
        d="M24 48c6.48 0 11.93-2.13 15.89-5.81l-7.73-6c-2.15 1.45-4.92 2.3-8.16 2.3-6.26 0-11.57-4.22-13.47-9.91l-7.98 6.19C6.51 42.62 14.62 48 24 48z"
      />
    </svg>
  );
}

/**
 * Mapped (translated) auth error; unknown classes — and a plain 401
 * ("authFailed"), which during sign-in means the Google exchange was
 * rejected — use the sign-in-specific fallback key.
 */
function authErrorText(
  t: (key: string) => string,
  err: unknown,
  fallbackKey: string,
): string {
  const code = classifyError(err);
  return code === "unknown" || code === "authFailed"
    ? t(fallbackKey)
    : localizeError(t, err);
}

export function PagePocketAuth() {
  const { t } = useTranslation();
  const { googleLogin, isAuthLoading, setCloudStorageEnabled } =
    usePagePocket();

  // easier-auth D2: "Keep me signed in" is pre-checked — the user must
  // actively opt out to get the old session-only (cleared on browser
  // restart) behavior. It feeds the Google flow's refresh-token
  // persistence (googleLogin → saveAuth).
  const [keepSignedIn, setKeepSignedIn] = useState(true);
  const [error, setError] = useState<string | null>(null);
  // Optional `identity` permission: the explainer modal is shown only when
  // the user picks Google sign-in and the permission is not granted yet.
  const [showIdentityModal, setShowIdentityModal] = useState(false);

  // Shown after the permission is declined (modal "Not now" or Chrome's own
  // prompt). The modal is closed by then, so the retry path is the
  // "Continue with Google" button → modal "Allow"; both labels are
  // interpolated from their own keys so the text always matches the UI.
  const identityDeniedText = () =>
    t("permissions.identity.denied", {
      continueLabel: t("filter.cloudContinueWithGoogle"),
      allowLabel: t("permissions.identity.grant"),
    });

  const handleKeepSignedInChange = (checked: CheckedState) => {
    setKeepSignedIn(checked === true);
  };

  // easier-auth D4/D7 (task 3.5): the store runs launchWebAuthFlow +
  // POST /api/v1/auth/google; typed GoogleSignInError codes map to
  // friendly, localized messages — never raw provider errors.
  const runGoogleSignIn = async () => {
    try {
      await googleLogin(keepSignedIn);
    } catch (err) {
      // Permission revoked between the panel check and the background
      // flow (or never granted): answer with the explainer modal instead
      // of a generic failure.
      if (
        err instanceof GoogleSignInError &&
        err.code === "permission_required"
      ) {
        setShowIdentityModal(true);
        return;
      }
      // (google-sign-in-via-background) Panel-side diagnosis: the typed code
      // (or the raw failure if it is not a GoogleSignInError) lands in the
      // panel console alongside the background's own [GoogleSignIn] warn.
      console.warn(
        "[GoogleSignIn] failed:",
        (err as { code?: string } | null)?.code ?? err,
      );
      if (err instanceof GoogleSignInError) {
        setError(
          err.code === "cancelled"
            ? t("filter.cloudGoogleCancelled")
            : t("filter.cloudGoogleFailed"),
        );
      } else if (err instanceof PagePocketAuthError) {
        setError(authErrorText(t, err, "filter.cloudGoogleFailed"));
      } else {
        setError(t("filter.cloudGoogleFailed"));
      }
    }
  };

  // `identity` is an OPTIONAL manifest permission (so a store update never
  // triggers Chrome's "new permissions" re-approval). Checked on every
  // click — not cached — so a grant/revoke in chrome://extensions is
  // always honoured without onAdded/onRemoved bookkeeping.
  const handleGoogleSignIn = async () => {
    setError(null);
    if (await hasIdentityPermission()) {
      await runGoogleSignIn();
    } else {
      setShowIdentityModal(true);
    }
  };

  // Modal "Allow" click: chrome.permissions.request() must be the FIRST
  // call in the handler (user gesture; side panel context, never the
  // service worker). Only after the grant does the background flow start.
  const handleAllowIdentity = () => {
    const request = requestIdentityPermission();
    setShowIdentityModal(false);
    void request.then((granted) => {
      if (granted) {
        void runGoogleSignIn();
      } else {
        setError(identityDeniedText());
      }
    });
  };

  const handleCancelIdentity = () => {
    setShowIdentityModal(false);
    setError(identityDeniedText());
  };

  return (
    <div className="animate-fade-in space-y-4">
      {showIdentityModal && (
        <GooglePermissionModal
          onAllow={handleAllowIdentity}
          onCancel={handleCancelIdentity}
        />
      )}

      {/* Header */}
      <div className="flex items-center gap-3 mb-2">
        <Cloud className="w-6 h-6 text-indigo-500" />
        <h2 className="text-lg font-semibold text-slate-900">PagePocket</h2>
      </div>

      {/* Error display */}
      {error && (
        <div className="flex items-start gap-2 p-3 bg-red-50 border border-red-100 rounded-lg text-sm text-red-700">
          <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
          <span>{error}</span>
        </div>
      )}

      {/* (google-only-auth) Google sign-in is the single auth action — the
          email+password login/register forms are gone (the server rejects
          them). Rendered only when VITE_GOOGLE_CLIENT_ID was set at build
          time. */}
      {IS_GOOGLE_SIGN_IN_AVAILABLE && (
        <>
          <button
            type="button"
            onClick={handleGoogleSignIn}
            disabled={isAuthLoading}
            className="w-full flex items-center justify-center gap-2 py-2.5 bg-white text-slate-700 text-sm font-medium rounded-lg border border-slate-200 hover:bg-slate-50 disabled:opacity-50 disabled:cursor-not-allowed transition-colors cursor-pointer"
          >
            {isAuthLoading ? (
              <Loader2 className="w-4 h-4 animate-spin" />
            ) : (
              <GoogleIcon />
            )}
            {t("filter.cloudContinueWithGoogle")}
          </button>

          {/* easier-auth D2: opt-in persistence for the Google flow's
              refresh token (pre-checked) */}
          <div className="flex items-center gap-2 px-1">
            <Checkbox
              id="keepSignedIn"
              checked={keepSignedIn}
              onCheckedChange={handleKeepSignedInChange}
            />
            <label
              htmlFor="keepSignedIn"
              className="text-xs text-slate-600 cursor-pointer select-none"
            >
              {t("filter.cloudKeepSignedIn")}
            </label>
          </div>
        </>
      )}

      {/* (google-only-auth) Stale-client note: old password accounts are
          pointed at the web app's migration flow. */}
      <p className="text-xs text-center text-slate-400 select-none">
        {t("filter.cloudGoogleOnlyNote")}
      </p>

      {/* (extension-upgrade-cloud-mode-ux D1 / task 1.3) The auth form is
          opt-out-able: leaving it turns the cloud toggle off so the
          download form returns — signing in is never a lockout. */}
      <button
        type="button"
        onClick={() => setCloudStorageEnabled(false)}
        className="w-full py-2.5 text-sm font-medium text-slate-600 rounded-lg border border-slate-200 hover:bg-slate-50 hover:text-slate-800 transition-colors cursor-pointer"
      >
        {t("pagepocketAuth.continueWithout")}
      </button>
    </div>
  );
}
