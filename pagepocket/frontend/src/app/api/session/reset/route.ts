import { NextRequest, NextResponse } from "next/server";
import { API_GATEWAY_URL } from "@/lib/env";
import { forwardedClientIpHeadersFrom } from "@/lib/api/client-ip";
import { rejectCrossSiteRequest } from "@/lib/api/csrf";

const API_BASE = API_GATEWAY_URL;

/**
 * Complete a password reset (forgot-password flow). Public BFF route: the
 * caller authenticates with the emailed token, never a session. Success
 * rotates the password server-side and revokes every existing session, so
 * no cookies are set — the user signs in fresh afterwards. An invalid,
 * expired or already-used token is a 400 with a generic message (never a
 * 401, which the UI treats as "sign out").
 */
export async function POST(request: NextRequest) {
  const crossSite = rejectCrossSiteRequest(request);
  if (crossSite) return crossSite;

  const body = (await request.json().catch(() => null)) as {
    token?: unknown;
    new_password?: unknown;
  } | null;
  if (
    typeof body?.token !== "string" ||
    typeof body?.new_password !== "string"
  ) {
    return NextResponse.json({ error: "Invalid request" }, { status: 400 });
  }

  let res: Response;
  try {
    res = await fetch(`${API_BASE}/auth/password/reset`, {
      method: "POST",
      cache: "no-store",
      headers: {
        "Content-Type": "application/json",
        ...forwardedClientIpHeadersFrom(request.headers),
      },
      body: JSON.stringify({
        token: body.token,
        new_password: body.new_password,
      }),
    });
  } catch {
    return NextResponse.json(
      { error: "Network error — please try again" },
      { status: 503 },
    );
  }

  if (!res.ok) {
    const data = (await res.json().catch(() => ({}))) as {
      detail?: { detail?: string } | string;
    };
    const detail =
      typeof data.detail === "string" ? data.detail : data.detail?.detail;
    return NextResponse.json(
      { error: detail ?? "Could not reset password" },
      { status: res.status >= 500 ? 503 : res.status },
    );
  }

  return NextResponse.json({ ok: true });
}
