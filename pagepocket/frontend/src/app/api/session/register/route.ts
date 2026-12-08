import { NextRequest, NextResponse } from "next/server";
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

  // Uniform outcome (fix-register-user-enumeration D7): the gateway answers
  // 202 + a constant message for new AND existing emails and issues no
  // tokens, so no session cookies are set here.
  const data = (await res.json().catch(() => ({}))) as { message?: string };
  return NextResponse.json(
    { ok: true, ...(data.message ? { message: data.message } : {}) },
    { status: 202 },
  );
}
