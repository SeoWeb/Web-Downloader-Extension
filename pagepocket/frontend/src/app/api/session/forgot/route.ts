import { NextRequest, NextResponse } from "next/server";
import { API_GATEWAY_URL } from "@/lib/env";
import { forwardedClientIpHeadersFrom } from "@/lib/api/client-ip";
import { rejectCrossSiteRequest } from "@/lib/api/csrf";

const API_BASE = API_GATEWAY_URL;

/**
 * Forgot password (server-side BFF route, like /api/session/register): the
 * gateway answers 202 with a constant message for known AND unknown emails
 * (anti-enumeration) and issues no tokens, so no session cookies are
 * involved here either.
 */
export async function POST(request: NextRequest) {
  const crossSite = rejectCrossSiteRequest(request);
  if (crossSite) return crossSite;

  const body = (await request.json().catch(() => null)) as {
    email?: unknown;
  } | null;
  if (typeof body?.email !== "string" || body.email.length === 0) {
    return NextResponse.json({ error: "Invalid request" }, { status: 400 });
  }

  let res: Response;
  try {
    res = await fetch(`${API_BASE}/auth/password/forgot`, {
      method: "POST",
      cache: "no-store",
      headers: {
        "Content-Type": "application/json",
        ...forwardedClientIpHeadersFrom(request.headers),
      },
      body: JSON.stringify({ email: body.email }),
    });
  } catch {
    return NextResponse.json(
      { error: "Network error — please try again" },
      { status: 503 },
    );
  }

  if (!res.ok) {
    // Validation errors (malformed email) pass through; the uniform 202 is
    // handled below.
    const data = await res.json().catch(() => ({}));
    return NextResponse.json(data, { status: res.status });
  }

  const data = (await res.json().catch(() => ({}))) as { message?: string };
  return NextResponse.json(
    { ok: true, ...(data.message ? { message: data.message } : {}) },
    { status: 202 },
  );
}
