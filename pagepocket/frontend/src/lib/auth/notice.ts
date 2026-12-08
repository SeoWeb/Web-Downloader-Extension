/**
 * One-time post-sign-in notice, carried by a short-lived, JS-readable cookie
 * (the value is a fixed non-sensitive token). A cookie — not a query param —
 * so it survives the onboarding auto-redirect and is trivially read-once.
 */
export const PP_NOTICE_COOKIE = "pp_notice";
export const NOTICE_PASSWORD_LOGIN_REMOVED = "password_login_removed";
export const NOTICE_MAX_AGE_SECONDS = 120;

/** Read and delete the notice cookie in the browser. Returns the value. */
export function consumeNoticeCookie(
  doc: Pick<Document, "cookie">,
): string | null {
  const match = doc.cookie
    .split("; ")
    .find((part) => part.startsWith(`${PP_NOTICE_COOKIE}=`));
  if (!match) return null;
  doc.cookie = `${PP_NOTICE_COOKIE}=; Path=/; Max-Age=0; SameSite=Lax`;
  return decodeURIComponent(match.slice(PP_NOTICE_COOKIE.length + 1));
}
