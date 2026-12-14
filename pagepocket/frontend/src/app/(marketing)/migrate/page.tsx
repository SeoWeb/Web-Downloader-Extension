import { GoogleButton } from "@/components/marketing/google-button";

/**
 * Migration-link redemption (google-only-auth). Existing password-created
 * users open a one-time migration link (?token=…), click "Continue with
 * Google", and the backend converts their account — attaches the Google
 * identity, switches the email to the Google email when it differs, clears
 * the password — and signs them in. Mirrors the reset-password page
 * structure: a minimal, centered marketing card, never any app chrome.
 */

/**
 * Known gateway `detail` strings (fixed contract) → friendly copy. The
 * callback forwards the raw detail in ?error=; ONLY these known strings are
 * ever rendered — anything unknown falls through to the generic message so
 * technical text can never reach the screen.
 */
const MIGRATION_ERRORS: Record<string, string> = {
  "migration link is invalid or expired":
    "This link is invalid or has expired — ask PagePocket support for a new one.",
  "google account is already linked to another account":
    "This Google account is already used by another PagePocket account.",
  "that email is already in use":
    "Your Google email is already on another PagePocket account — contact support.",
  "account is already linked to a different Google account":
    "This account is already linked to a different Google account.",
};

const GENERIC_MIGRATION_ERROR = "Something went wrong. Please contact support.";

/** A missing/mangled token renders like an expired link — same guidance. */
const INVALID_LINK_ERROR =
  MIGRATION_ERRORS["migration link is invalid or expired"];

type MigrateSearchParams = {
  token?: string | string[];
  error?: string | string[];
};

function firstParam(value: string | string[] | undefined): string | null {
  if (Array.isArray(value)) return value[0] ?? null;
  return value ?? null;
}

export default async function MigratePage({
  searchParams,
}: {
  searchParams: Promise<MigrateSearchParams>;
}) {
  const params = await searchParams;
  const token = firstParam(params.token)?.trim() || null;
  const errorDetail = firstParam(params.error)?.trim() || null;

  // Error card: no/empty token, or the callback reported a failure.
  // Known gateway details map to their friendly copy; a bare missing
  // token reads as an expired link; everything else stays generic.
  if (!token || errorDetail) {
    const friendly = errorDetail
      ? (MIGRATION_ERRORS[errorDetail] ?? GENERIC_MIGRATION_ERROR)
      : INVALID_LINK_ERROR;
    return (
      <div className="flex min-h-[calc(100vh-8rem)] items-center justify-center px-4">
        <div className="w-full max-w-sm space-y-4 text-center">
          <h1 className="text-xl font-semibold">Link not valid</h1>
          <p className="text-muted-foreground text-sm">{friendly}</p>
        </div>
      </div>
    );
  }

  // Valid token → explanation card with the primary conversion action.
  // The OAuth dance carries the token through to the gateway; on success
  // the user is signed in with their account converted.
  const startHref = `/api/auth/google/start?token=${encodeURIComponent(token)}&redirect=${encodeURIComponent("/app")}`;
  return (
    <div className="flex min-h-[calc(100vh-8rem)] items-center justify-center px-4">
      <div className="w-full max-w-sm space-y-6">
        <div className="text-center">
          <h1 className="text-2xl font-semibold">Switch to Google sign-in</h1>
          <p className="text-muted-foreground mt-2 text-sm">
            Your account keeps all its data. If your sign-in email differs from
            your Google email, it will be updated to your Google email.
          </p>
        </div>

        <GoogleButton href={startHref} />
      </div>
    </div>
  );
}
