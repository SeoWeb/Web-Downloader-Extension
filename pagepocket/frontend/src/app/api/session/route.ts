import { NextRequest, NextResponse } from "next/server";
import {
  setAuthCookies,
  clearAuthCookies,
  PP_ACCESS_COOKIE,
  PP_REFRESH_COOKIE,
} from "@/lib/auth/cookies";
import { singleFlightRefresh } from "@/lib/auth/refresh";
import { API_GATEWAY_URL } from "@/lib/env";
import { forwardedClientIpHeadersFrom } from "@/lib/api/client-ip";
import { rejectCrossSiteRequest } from "@/lib/api/csrf";

const API_BASE = API_GATEWAY_URL;

export async function POST(request: NextRequest) {
  const crossSite = rejectCrossSiteRequest(request);
  if (crossSite) return crossSite;
  const body = await request.json();

  const res = await fetch(`${API_BASE}/auth/login`, {
    method: "POST",
    cache: "no-store",
    headers: {
      "Content-Type": "application/json",
      ...forwardedClientIpHeadersFrom(request.headers),
    },
    body: JSON.stringify(body),
  });

  if (!res.ok) {
    const data = await res.json().catch(() => ({}));
    const retryAfter = Number(res.headers.get("retry-after"));
    return NextResponse.json(
      res.status === 429 && retryAfter > 0
        ? { ...data, retry_after: retryAfter }
        : data,
      { status: res.status },
    );
  }

  const data = await res.json();
  const response = NextResponse.json({ ok: true });

  setAuthCookies(response.cookies, {
    access: data.access_token,
    refresh: data.refresh_token,
  });

  return response;
}

/** Ask the gateway (the authoritative verifier) about an access token. */
async function gatewayVerifiesSession(
  request: NextRequest,
  accessToken: string,
): Promise<boolean> {
  try {
    const res = await fetch(`${API_BASE}/auth/session`, {
      method: "GET",
      cache: "no-store",
      headers: {
        Authorization: `Bearer ${accessToken}`,
        ...forwardedClientIpHeadersFrom(request.headers),
      },
    });
    if (!res.ok) return false;
    const data = (await res.json().catch(() => null)) as {
      authenticated?: unknown;
    } | null;
    return data?.authenticated === true;
  } catch {
    return false;
  }
}

export async function GET(request: NextRequest) {
  // Auth probe for statically rendered pages. NEVER decodes the JWT locally:
  // signature, expiry and token version are verified by the gateway. When the
  // access token is stale but a refresh cookie exists, exactly one silent
  // refresh (the shared single-flight primitive) resolves the real state.
  const accessToken = request.cookies.get(PP_ACCESS_COOKIE)?.value;
  const refreshToken = request.cookies.get(PP_REFRESH_COOKIE)?.value;

  if (accessToken && (await gatewayVerifiesSession(request, accessToken))) {
    return NextResponse.json({ authenticated: true });
  }

  if (refreshToken) {
    const outcome = await singleFlightRefresh(request, refreshToken);
    if (outcome.kind === "ok") {
      const response = NextResponse.json({ authenticated: true });
      setAuthCookies(response.cookies, {
        access: outcome.accessToken,
        ...(outcome.refreshToken ? { refresh: outcome.refreshToken } : {}),
      });
      return response;
    }
    if (outcome.kind === "unauthorized") {
      // Definitively dead session: drop the cookies.
      const response = NextResponse.json({ authenticated: false });
      clearAuthCookies(response.cookies);
      return response;
    }
  }

  return NextResponse.json({ authenticated: false });
}

export async function DELETE(request: NextRequest) {
  const crossSite = rejectCrossSiteRequest(request);
  if (crossSite) return crossSite;
  const accessToken = request.cookies.get(PP_ACCESS_COOKIE)?.value;
  const refreshToken = request.cookies.get(PP_REFRESH_COOKIE)?.value;

  // The refresh cookie is the revocation credential, so logout still revokes
  // server-side when the 1 h access token has expired; the bearer is attached
  // when available. No cookies at all: nothing to revoke.
  let revoked = false;
  if (accessToken || refreshToken) {
    try {
      const res = await fetch(`${API_BASE}/auth/logout`, {
        method: "POST",
        cache: "no-store",
        headers: {
          "Content-Type": "application/json",
          ...(accessToken ? { Authorization: `Bearer ${accessToken}` } : {}),
          ...forwardedClientIpHeadersFrom(request.headers),
        },
        body: JSON.stringify(
          refreshToken ? { refresh_token: refreshToken } : {},
        ),
      });
      revoked = res.ok;
    } catch {
      revoked = false;
    }
  }

  // Cookies are cleared unconditionally and the browser always gets a
  // definite 200: the session must end locally even when gateway-side
  // revocation failed; `revoked` tells the UI which happened.
  const response = NextResponse.json({
    ok: true,
    revoked: revoked || !(accessToken || refreshToken),
  });
  clearAuthCookies(response.cookies);
  return response;
}
