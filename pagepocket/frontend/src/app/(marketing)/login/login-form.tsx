"use client";

import { useState } from "react";
import { useSearchParams } from "next/navigation";
import { validateRedirect } from "@/lib/auth/redirect";
import { GoogleButton } from "@/components/marketing/google-button";

/** Callback-reported Google outcomes (easier-auth D9) → form-banner text. */
const GOOGLE_ERRORS: Record<string, string> = {
  google: "Google sign-in failed. Please try again.",
  google_cancelled: "Google sign-in was cancelled.",
};

/**
 * Google-only sign-in (google-only-auth): the password form is gone —
 * Google is the one and only sign-in method, so no divider and no second
 * path below it. Owners of pre-existing password accounts redeem the
 * one-time migration link they were sent (/migrate).
 */
export default function LoginForm({
  googleEnabled,
}: {
  googleEnabled: boolean;
}) {
  const searchParams = useSearchParams();
  const [serverError] = useState<string | null>(
    () => GOOGLE_ERRORS[searchParams.get("error") ?? ""] ?? null,
  );

  // Thread the post-login target into the server-side OAuth start route so
  // Google sign-in lands where password login used to.
  // Sanitized here too (the start route re-validates — defense in depth).
  const redirectParam = searchParams.get("redirect");
  const googleHref = redirectParam
    ? `/api/auth/google/start?redirect=${encodeURIComponent(validateRedirect(redirectParam))}`
    : "/api/auth/google/start";

  return (
    <div className="flex min-h-[calc(100vh-8rem)] items-center justify-center px-4">
      <div className="w-full max-w-sm space-y-6">
        <div className="text-center">
          <h1 className="text-2xl font-semibold">Sign in</h1>
          <p className="text-muted-foreground mt-2 text-sm">
            Welcome back to PagePocket
          </p>
        </div>

        {serverError && (
          <p className="text-destructive text-center text-sm">{serverError}</p>
        )}

        {googleEnabled && <GoogleButton href={googleHref} />}

        <p className="text-muted-foreground text-center text-xs">
          Password sign-in has been discontinued. Continue with Google. Using an
          old password account? Open the migration link you were sent.
        </p>
      </div>
    </div>
  );
}
