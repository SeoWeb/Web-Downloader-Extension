import { NextRequest, NextResponse } from "next/server";
import { setAuthCookies } from "@/lib/auth/cookies";
import { API_GATEWAY_URL } from "@/lib/env";
import { forwardedClientIpHeadersFrom } from "@/lib/api/client-ip";
import { rejectCrossSiteRequest } from "@/lib/api/csrf";

const API_BASE = API_GATEWAY_URL;

export async function POST(request: NextRequest) {
  const crossSite = rejectCrossSiteRequest(request);
  if (crossSite) return crossSite;
  const body = await request.json();

  const res = await fetch(`${API_BASE}/auth/register`, {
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
    return NextResponse.json(data, { status: res.status });
  }

  const data = await res.json();
  const response = NextResponse.json({ ok: true });

  setAuthCookies(response.cookies, {
    access: data.access_token,
    refresh: data.refresh_token,
  });

  return response;
}
