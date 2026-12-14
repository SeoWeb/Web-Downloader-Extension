import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { NextRequest } from "next/server";

// env.ts parses process.env at import time — seed before importing the route.
process.env.NEXT_PUBLIC_API_BASE_URL ||= "http://localhost:8090/api/v1";
process.env.NEXT_PUBLIC_MARKETING_SITE_URL ||= "http://localhost:3000";
process.env.COOKIE_SECRET ||= "test-cookie-secret";

const fetchMock = vi.fn();

beforeEach(() => {
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

const { POST } = await import("./route");

const GATEWAY_URL = "http://localhost:8090/api/v1/account/pro/redeem";

function callPost(
  body: string,
  headers: Record<string, string> = {
    "Content-Type": "application/json",
  },
): Promise<Response> {
  return POST(
    new NextRequest("http://localhost:3000/api/v1/account/pro/redeem", {
      method: "POST",
      headers,
      body,
    }),
  );
}

function jsonResponse(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("POST /api/v1/account/pro/redeem (pro-gift-links)", () => {
  it("proxies the token to the gateway and passes the success body through raw", async () => {
    const success = {
      plan: "pro",
      plan_expires_at: "2027-01-13T12:34:56+00:00",
      user_email: "someone@example.com",
    };
    fetchMock.mockResolvedValueOnce(jsonResponse(200, success));

    const response = await callPost(JSON.stringify({ token: "tok_valid" }));
    const body = await response.json();

    expect(response.status).toBe(200);
    expect(body).toEqual(success);

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe(GATEWAY_URL);
    expect(init?.method).toBe("POST");
    expect(init?.cache).toBe("no-store");
    expect(init?.headers["Content-Type"]).toBe("application/json");
    // Body forwarded verbatim.
    expect(init?.body).toBe(JSON.stringify({ token: "tok_valid" }));
  });

  it("forwards one trusted client IP (single-entry X-Forwarded-For)", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse(200, { plan: "pro" }));

    await callPost(
      JSON.stringify({ token: "tok_valid" }),
      // Inbound attacker-controlled chain must NOT survive verbatim.
      {
        "Content-Type": "application/json",
        "X-Real-IP": "203.0.113.7",
        "X-Forwarded-For": "1.2.3.4, 203.0.113.7",
      },
    );

    expect(fetchMock.mock.calls[0]?.[1]?.headers["X-Forwarded-For"]).toBe(
      "203.0.113.7",
    );
    // The raw CF header is never re-forwarded (client-ip.ts).
    expect(
      fetchMock.mock.calls[0]?.[1]?.headers["CF-Connecting-IP"],
    ).toBeUndefined();
  });

  it("passes the gateway's constant 400 detail through untouched", async () => {
    const dead = {
      detail: {
        detail: "pro grant link is invalid or expired",
        api_version: "v1",
      },
    };
    fetchMock.mockResolvedValueOnce(jsonResponse(400, dead));

    const response = await callPost(JSON.stringify({ token: "tok_spent" }));

    expect(response.status).toBe(400);
    expect(await response.json()).toEqual(dead);
  });

  it("never forwards the session upstream (token-credentialed, not session-credentialed)", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse(200, { plan: "pro" }));

    await callPost(JSON.stringify({ token: "tok_valid" }), {
      "Content-Type": "application/json",
      Authorization: "Bearer attacker.jwt.value",
      Cookie: "pp_access=stolen; pp_refresh=stolen",
    });

    const headers = fetchMock.mock.calls[0]?.[1]?.headers as Record<
      string,
      string
    >;
    expect(headers["Authorization"]).toBeUndefined();
    expect(headers["Cookie"]).toBeUndefined();
  });
});
