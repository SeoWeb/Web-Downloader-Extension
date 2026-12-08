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

  // Google-reported failure (user cancelled, provider hiccup, ...). The
  // cancelled case gets a friendlier message; everything else stays generic.
  const googleError = params.get("error");
  if (googleError) {
    return finish(
      googleError === "access_denied"
        ? "/login?error=google_cancelled"
        : "/login?error=google",
    );
  }

  const code = params.get("code");
  const state = params.get("state");
  const oauthState = decodeGoogleOAuthState(
    request.cookies.get(GOOGLE_OAUTH_COOKIE)?.value,
  );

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
      }),
    });
  } catch {
    return finish("/login?error=google");
  }

  if (!res.ok) {
    // Do not leak gateway detail (invalid code, unverified email, ...) —
    // the generic message keeps attackers blind.
    return finish("/login?error=google");
  }

  const data = (await res.json().catch(() => null)) as {
    access_token?: string;
    refresh_token?: string;
    password_login_removed?: boolean;
  } | null;
  if (!data?.access_token) {
    return finish("/login?error=google");
  }

  const response = finish(validateRedirect(oauthState.redirect));
  setAuthCookies(response.cookies, {
    access: data.access_token,
    ...(data.refresh_token ? { refresh: data.refresh_token } : {}),
  });
  if (data.password_login_removed === true) {
    // One-time UI notice (pre-account-takeover guard removed a password login).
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
