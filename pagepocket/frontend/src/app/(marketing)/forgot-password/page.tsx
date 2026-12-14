import { redirect } from "next/navigation";

/**
 * Google-only auth (google-only-auth): the password-reset flow is gone.
 * Old /forgot-password links (bookmarks, stale emails) land on the
 * sign-in page — Google sign-in covers sign-in and sign-up, and password
 * accounts convert via /migrate. (a9048be's message promised this
 * redirect; the stub itself was missed — old links 404'd instead.)
 */
export default function ForgotPasswordPage() {
  redirect("/login");
}
