import { redirect } from "next/navigation";

/**
 * Google-only auth (google-only-auth): the password-reset flow is gone.
 * In-flight reset emails land here; /login (Google sign-in) is the sane
 * destination, with the muted note about migration links for old accounts.
 */
export default function ResetPasswordPage() {
  redirect("/login");
}
