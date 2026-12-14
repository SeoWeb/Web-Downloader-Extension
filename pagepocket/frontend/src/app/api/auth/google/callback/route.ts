import { NextRequest, type NextResponse } from "next/server";
import { setAuthCookies } from "@/lib/auth/cookies";
import { API_GATEWAY_URL, googleOAuthConfig } from "@/lib/env";
import { forwardedClientIpHeadersFrom } from "@/lib/api/client-ip";
import { validateRedirect } from "@/lib/auth/redirect";
import {
  NOTICE_MAX_AGE_SECONDS,
  NOTICE_PASSWORD_LOGIN_REMOVED,
  PP_NOTICE_COOKIE,
} from "@/lib/auth/notice";
import {
  GOOGLE_OAUTH_COOKIE,
  decodeGoogleOAuthState,
  googleOAuthCookieClearAttrs,
  googleOAuthRedirectUri,
  relativeRedirect,
} from "@/lib/auth/google-oauth";

/**
 * Google sign-in, step 2 (easier-auth D9). Validates state against the
 * /start cookie, exchanges the authorization code server-side at the
 * gateway (POST /auth/google — the client secret lives only there), and
 * establishes the BFF session via the same setAuthCookies path as password
 * login (/api/session). Never renders: every outcome is a redirect.
 *
 * Migration flows (google-only-auth): when the state cookie carries a
 * migrationToken (the dance was started from /migrate), the token is
 * forwarded to the gateway — which converts the matching password account
 * to Google sign-in — and every migration failure redirects back to
 * /migrate (with the gateway's `detail` for the page's friendly-error
 * mapping) instead of the ordinary /login error path.
 */
export async function GET(request: NextRequest) {
  // Every response leaves with the state cookie cleared — read-once
  // semantics (a replayed callback finds no cookie and fails state check).
  // The Location is RELATIVE: request.url shows the proxy's internal Host
  // behind nginx, so an absolute Location would send browsers to a dead
  // localhost URL (see relativeRedirect).
  function finish(target: string): NextResponse {
    const response = relativeRedirect(target);
    response.cookies.set({
      name: GOOGLE_OAUTH_COOKIE,
      value: "",
      ...googleOAuthCookieClearAttrs(),
    });
    return response;
  }

  const params = request.nextUrl.searchParams;

  const code = params.get("code");
  const state = params.get("state");
  const oauthState = decodeGoogleOAuthState(
    request.cookies.get(GOOGLE_OAUTH_COOKIE)?.value,
  );
  const migrationToken = oauthState?.migrationToken;

  // Google-reported failure (user cancelled, provider hiccup, ...). The
  // cancelled case gets a friendlier message; everything else stays generic.
  // A MIGRATION flow goes back to /migrate — with the token intact, so the
  // user can simply try Google again instead of losing the migration link.
  const googleError = params.get("error");
  if (googleError) {
    if (migrationToken) {
      return finish(`/migrate?token=${encodeURIComponent(migrationToken)}`);
    }
    return finish(
      googleError === "access_denied"
        ? "/login?error=google_cancelled"
        : "/login?error=google",
    );
  }

  // Missing cookie (expired, third-party-blocked, or forged flow) and state
  // mismatch are deliberately indistinguishable to the caller.
  if (!code || !state || !oauthState || state !== oauthState.state) {
    return finish("/login?error=google");
  }

  const redirectUri = googleOAuthRedirectUri(
    new URL(request.url).origin,
    googleOAuthConfig()?.redirectUri,
  );

  let res: Response;
  try {
    res = await fetch(`${API_GATEWAY_URL}/auth/google`, {
      method: "POST",
      cache: "no-store",
      headers: {
        "Content-Type": "application/json",
        ...forwardedClientIpHeadersFrom(request.headers),
      },
      body: JSON.stringify({
        code,
        code_verifier: oauthState.verifier,
        redirect_uri: redirectUri,
        // Only a migration dance forwards the token (contract: the gateway
        // converts the matching password account when it is present).
        ...(migrationToken ? { migration_token: migrationToken } : {}),
      }),
    });
  } catch {
    return finish(migrationToken ? "/migrate" : "/login?error=google");
  }

  if (!res.ok) {
    // Do not leak gateway detail (invalid code, unverified email, ...) —
    // the generic message keeps attackers blind. A MIGRATION flow is the
    // exception: the gateway's known `detail` strings map to friendly,
    // actionable copy on /migrate, so pass the detail through and let the
    // page's fixed mapping decide what the user sees (unknown details
    // render as a generic message — raw text is never shown).
    if (migrationToken) {
      const body = (await res.json().catch(() => null)) as {
        detail?: unknown;
      } | null;
      const detail =
        typeof body?.detail === "string" && body.detail.length > 0
          ? body.detail
          : null;
      return finish(
        detail ? `/migrate?error=${encodeURIComponent(detail)}` : "/migrate",
      );
    }
    return finish("/login?error=google");
  }

  const data = (await res.json().catch(() => null)) as {
    access_token?: string;
    refresh_token?: string;
    password_login_removed?: boolean;
  } | null;
  if (!data?.access_token) {
    return finish(migrationToken ? "/migrate" : "/login?error=google");
  }

  const response = finish(validateRedirect(oauthState.redirect));
  setAuthCookies(response.cookies, {
    access: data.access_token,
    ...(data.refresh_token ? { refresh: data.refresh_token } : {}),
  });
  if (data.password_login_removed === true) {
    // One-time UI notice (pre-account-takeover guard removed a password
    // login; on a migration flow it also covers the password → Google
    // conversion). The app's SecurityNotice banner consumes it — the
    // in-app welcome messaging, no extra ?migrated=1 machinery needed.
    response.cookies.set({
      name: PP_NOTICE_COOKIE,
      value: NOTICE_PASSWORD_LOGIN_REMOVED,
      path: "/",
      sameSite: "lax",
      secure: true,
      maxAge: NOTICE_MAX_AGE_SECONDS,
    });
  }
  return response;
}
