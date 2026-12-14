import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { NextRequest } from "next/server";

process.env.NEXT_PUBLIC_API_BASE_URL ||= "http://localhost:8090/api/v1";
process.env.NEXT_PUBLIC_MARKETING_SITE_URL ||= "http://localhost:3000";
process.env.COOKIE_SECRET ||= "test-cookie-secret";

const route = await import("./route");
const { GET, DELETE } = route;

const fetchMock = vi.fn();
beforeEach(() => vi.stubGlobal("fetch", fetchMock));
afterEach(() => {
  vi.unstubAllGlobals();
  fetchMock.mockReset();
});

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function b64(obj: object) {
  return Buffer.from(JSON.stringify(obj)).toString("base64url");
}

/** A structurally valid JWT that a local atob() decode would accept. */
const FORGED = `${b64({ alg: "none" })}.${b64({ sub: "victim", exp: 9999999999 })}.sig`;

function get(cookie?: string) {
  return GET(
    new NextRequest("http://localhost:3000/api/session", {
      ...(cookie ? { headers: { cookie } } : {}),
    }),
  );
}

function del(cookie?: string) {
  return DELETE(
    new NextRequest("http://localhost:3000/api/session", {
      method: "DELETE",
      headers: {
        origin: "http://localhost:3000",
        ...(cookie ? { cookie } : {}),
      },
    }),
  );
}

describe("GET /api/session — verified status", () => {
  it("reports true only when the gateway verifies the access token", async () => {
    fetchMock.mockResolvedValueOnce(json({ authenticated: true }));
    const res = await get(`__Host-pp_access=${FORGED}`);
    expect(await res.json()).toEqual({ authenticated: true });
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(String(url)).toMatch(/\/auth\/session$/);
    expect(init.headers.Authorization).toBe(`Bearer ${FORGED}`);
  });

  it("a forged/replayed cookie the gateway rejects is NOT authenticated", async () => {
    fetchMock.mockResolvedValueOnce(json({ authenticated: false }));
    const res = await get(`__Host-pp_access=${FORGED}`);
    expect(await res.json()).toEqual({ authenticated: false });
  });

  it("never trusts the payload when the gateway is unreachable", async () => {
    fetchMock.mockRejectedValueOnce(new Error("down"));
    const res = await get(`__Host-pp_access=${FORGED}`);
    expect(await res.json()).toEqual({ authenticated: false });
  });

  it("no cookies: false without any gateway call", async () => {
    const res = await get();
    expect(await res.json()).toEqual({ authenticated: false });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("expired access + live refresh: one refresh resolves true and re-sets cookies", async () => {
    fetchMock
      .mockResolvedValueOnce(json({ authenticated: false }))
      .mockResolvedValueOnce(
        json({ access_token: "new.a.t", refresh_token: "r-new" }),
      );
    const res = await get(
      `__Host-pp_access=${FORGED}; __Host-pp_refresh=r-old`,
    );
    expect(await res.json()).toEqual({ authenticated: true });
    const cookies = res.headers.getSetCookie().join("\n");
    expect(cookies).toContain("__Host-pp_access=new.a.t");
    expect(cookies).toContain("__Host-pp_refresh=r-new");
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("dead refresh: false and cookies cleared", async () => {
    fetchMock.mockResolvedValueOnce(json({}, 401));
    const res = await get(`__Host-pp_refresh=r-dead`);
    expect(await res.json()).toEqual({ authenticated: false });
    expect(res.headers.getSetCookie().join("\n")).toContain("Max-Age=0");
  });
});

describe("POST /api/session — removed (google-only-auth)", () => {
  it("exports no POST handler: password sign-in has no BFF route", () => {
    expect((route as { POST?: unknown }).POST).toBeUndefined();
  });
});

describe("DELETE /api/session — revocation", () => {
  it("revokes via the refresh cookie even without an access token", async () => {
    fetchMock.mockResolvedValueOnce(json({ success: true }));
    const res = await del("__Host-pp_refresh=r-live");
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ ok: true, revoked: true });
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(String(url)).toMatch(/\/auth\/logout$/);
    expect(JSON.parse(init.body)).toEqual({ refresh_token: "r-live" });
    expect(init.headers.Authorization).toBeUndefined();
    const cookies = res.headers.getSetCookie().join("\n");
    expect(cookies).toContain("__Host-pp_access=;");
    expect(cookies).toContain("__Host-pp_refresh=;");
  });

  it("attaches the bearer when available", async () => {
    fetchMock.mockResolvedValueOnce(json({ success: true }));
    await del("__Host-pp_access=a.b.c; __Host-pp_refresh=r");
    expect(fetchMock.mock.calls[0]![1].headers.Authorization).toBe(
      "Bearer a.b.c",
    );
  });

  it("gateway failure still clears cookies and answers a definite 200", async () => {
    fetchMock.mockRejectedValueOnce(new Error("network"));
    const res = await del("__Host-pp_refresh=r");
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ ok: true, revoked: false });
    expect(res.headers.getSetCookie().join("\n")).toContain("Max-Age=0");
  });

  it("gateway 5xx never becomes a raw 5xx", async () => {
    fetchMock.mockResolvedValueOnce(json({}, 503));
    const res = await del("__Host-pp_refresh=r");
    expect(res.status).toBe(200);
    expect((await res.json()).revoked).toBe(false);
  });

  it("no cookies: success without a revocation call", async () => {
    const res = await del();
    expect(res.status).toBe(200);
    expect(fetchMock).not.toHaveBeenCalled();
  });
});
