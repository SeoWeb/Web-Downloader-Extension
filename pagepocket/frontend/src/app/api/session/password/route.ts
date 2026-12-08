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

/**
 * Change password (server-side-session-revocation D6). Dedicated BFF route —
 * not the /api/pp proxy — because success rotates EVERY token server-side:
 * the fresh pair in the response must replace the cookies or this device
 * would be signed out with everyone else. A wrong current password is a 400
 * (never 401), so the session survives a form typo.
 */
export async function POST(request: NextRequest) {
  const crossSite = rejectCrossSiteRequest(request);
  if (crossSite) return crossSite;

  const body = (await request.json().catch(() => null)) as {
    current_password?: unknown;
    new_password?: unknown;
  } | null;
  if (
    typeof body?.current_password !== "string" ||
    typeof body?.new_password !== "string"
  ) {
    return NextResponse.json({ error: "Invalid request" }, { status: 400 });
  }
  const payload = JSON.stringify({
    current_password: body.current_password,
    new_password: body.new_password,
  });

  let accessToken = request.cookies.get(PP_ACCESS_COOKIE)?.value;
  const refreshToken = request.cookies.get(PP_REFRESH_COOKIE)?.value;
  let rotated: { access: string; refresh?: string } | null = null;

  const call = (token: string | undefined) =>
    fetch(`${API_BASE}/auth/password`, {
      method: "POST",
      cache: "no-store",
      headers: {
        "Content-Type": "application/json",
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
        ...forwardedClientIpHeadersFrom(request.headers),
      },
      body: payload,
    });

  let res: Response;
  try {
    res = await call(accessToken);
    if (res.status === 401 && refreshToken) {
      const outcome = await singleFlightRefresh(request, refreshToken);
      if (outcome.kind === "ok") {
        accessToken = outcome.accessToken;
        rotated = {
          access: outcome.accessToken,
          ...(outcome.refreshToken ? { refresh: outcome.refreshToken } : {}),
        };
        res = await call(accessToken);
      }
    }
  } catch {
    return NextResponse.json(
      { error: "Network error — please try again" },
      { status: 503 },
    );
  }

  if (res.status === 401) {
    const response = NextResponse.json(
      { error: "Session expired" },
      { status: 401 },
    );
    clearAuthCookies(response.cookies);
    return response;
  }

  if (!res.ok) {
    const data = (await res.json().catch(() => ({}))) as {
      detail?: { detail?: string } | string;
    };
    const detail =
      typeof data.detail === "string" ? data.detail : data.detail?.detail;
    const response = NextResponse.json(
      { error: detail ?? "Could not change password" },
      { status: res.status >= 500 ? 503 : res.status },
    );
    if (rotated) setAuthCookies(response.cookies, rotated);
    return response;
  }

  const data = (await res.json()) as {
    access_token: string;
    refresh_token?: string;
  };
  const response = NextResponse.json({ ok: true });
  setAuthCookies(response.cookies, {
    access: data.access_token,
    ...(data.refresh_token ? { refresh: data.refresh_token } : {}),
  });
  return response;
}
