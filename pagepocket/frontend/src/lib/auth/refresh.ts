import { createHash } from "node:crypto";
import type { NextRequest } from "next/server";
import { API_GATEWAY_URL } from "@/lib/env";
import { forwardedClientIpHeadersFrom } from "@/lib/api/client-ip";

const API_BASE = API_GATEWAY_URL;

export type RefreshOutcome =
  | { kind: "ok"; accessToken: string; refreshToken?: string }
  | { kind: "unauthorized" }
  | { kind: "unavailable" };

/**
 * Refresh single-flight, keyed by a SHA-256 hash of the caller's OWN
 * refresh cookie value. Never keyed by anything derived from the
 * (unverified) access token: a forged access cookie carrying a victim's `sub`
 * must not be able to join — and receive the rotated cookies of — the
 * victim's refresh. Requests without a refresh cookie never join a shared
 * refresh at all. Shared by /api/pp and GET /api/session so the two can never
 * race the same rotating refresh token (a second use trips reuse detection
 * and revokes the whole session).
 */
const refreshPromises = new Map<string, Promise<RefreshOutcome>>();

function refreshFlightKey(refreshToken: string): string {
  return createHash("sha256").update(refreshToken).digest("hex");
}

/**
 * Single-flight refresh primitive (pagepocket-frontend-auth "Silent Token
 * Refresh"). Returns a definite outcome and NEVER throws, so single-flight
 * waiters are not poisoned by an unhandled rejection: network failures,
 * non-JSON bodies, and gateway 5xx map to `unavailable`; a 401 maps to
 * `unauthorized`.
 */
async function refreshTokens(
  request: NextRequest,
  refreshToken: string,
): Promise<RefreshOutcome> {
  let response: Response;
  try {
    response = await fetch(`${API_BASE}/auth/refresh`, {
      method: "POST",
      cache: "no-store",
      headers: {
        "Content-Type": "application/json",
        ...forwardedClientIpHeadersFrom(request.headers),
      },
      body: JSON.stringify({ refresh_token: refreshToken }),
    });
  } catch {
    return { kind: "unavailable" };
  }

  if (response.status === 401) return { kind: "unauthorized" };
  if (!response.ok) return { kind: "unavailable" };

  try {
    const tokens = (await response.json()) as {
      access_token?: string;
      refresh_token?: string;
    };
    if (!tokens.access_token) return { kind: "unavailable" };
    return {
      kind: "ok",
      accessToken: tokens.access_token,
      ...(tokens.refresh_token ? { refreshToken: tokens.refresh_token } : {}),
    };
  } catch {
    return { kind: "unavailable" };
  }
}

export async function singleFlightRefresh(
  request: NextRequest,
  refreshToken: string,
): Promise<RefreshOutcome> {
  const flightKey = refreshFlightKey(refreshToken);
  let refreshPromise = refreshPromises.get(flightKey);
  if (!refreshPromise) {
    refreshPromise = refreshTokens(request, refreshToken);
    refreshPromises.set(flightKey, refreshPromise);
  }
  try {
    return await refreshPromise;
  } finally {
    if (refreshPromises.get(flightKey) === refreshPromise) {
      refreshPromises.delete(flightKey);
    }
  }
}
