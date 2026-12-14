import { redirect } from "next/navigation";

/**
 * Google-only auth (google-only-auth): password registration is gone.
 * Old /register links (marketing CTAs, bookmarks) land on the sign-in
 * page — Google sign-in covers both sign-in and sign-up.
 */
export default function RegisterPage() {
  redirect("/login");
}
