import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { NextRequest } from "next/server";

process.env.NEXT_PUBLIC_API_BASE_URL ||= "http://localhost:8090/api/v1";
process.env.NEXT_PUBLIC_MARKETING_SITE_URL ||= "http://localhost:3000";
process.env.COOKIE_SECRET ||= "test-cookie-secret";

const { POST } = await import("./route");

const fetchMock = vi.fn();
beforeEach(() => vi.stubGlobal("fetch", fetchMock));
afterEach(() => {
  vi.unstubAllGlobals();
  fetchMock.mockReset();
});

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

function post(cookie = "__Host-pp_access=a.b.c; __Host-pp_refresh=r-old") {
  return POST(
    new NextRequest("http://localhost:3000/api/session/password", {
      method: "POST",
      headers: {
        origin: "http://localhost:3000",
        "content-type": "application/json",
        cookie,
      },
      body: JSON.stringify({
        current_password: "old-pass-1",
        new_password: "new-pass-12",
      }),
    }),
  );
}

describe("POST /api/session/password", () => {
  it("success replaces BOTH cookies with the fresh pair", async () => {
    fetchMock.mockResolvedValueOnce(
      json({ access_token: "new.a.t", refresh_token: "r-new", expires_at: 1 }),
    );
    const res = await post();
    expect(res.status).toBe(200);
    const cookies = res.headers.getSetCookie().join("\n");
    expect(cookies).toContain("__Host-pp_access=new.a.t");
    expect(cookies).toContain("__Host-pp_refresh=r-new");
  });

  it("wrong current password: 400 inline error, session cookies untouched", async () => {
    fetchMock.mockResolvedValueOnce(
      json({ detail: { detail: "Current password is incorrect" } }, 400),
    );
    const res = await post();
    expect(res.status).toBe(400);
    expect((await res.json()).error).toBe("Current password is incorrect");
    expect(res.headers.getSetCookie()).toEqual([]);
  });

  it("stale access token: one silent refresh, then the call is retried", async () => {
    fetchMock
      .mockResolvedValueOnce(json({}, 401))
      .mockResolvedValueOnce(
        json({ access_token: "fresh.a.t", refresh_token: "r-mid" }),
      )
      .mockResolvedValueOnce(
        json({
          access_token: "pw.a.t",
          refresh_token: "r-final",
          expires_at: 1,
        }),
      );
    const res = await post();
    expect(res.status).toBe(200);
    expect(fetchMock.mock.calls[2]![1].headers.Authorization).toBe(
      "Bearer fresh.a.t",
    );
    expect(res.headers.getSetCookie().join("\n")).toContain(
      "__Host-pp_refresh=r-final",
    );
  });

  it("dead session: 401 and cookies cleared", async () => {
    fetchMock
      .mockResolvedValueOnce(json({}, 401))
      .mockResolvedValueOnce(json({}, 401));
    const res = await post();
    expect(res.status).toBe(401);
    expect(res.headers.getSetCookie().join("\n")).toContain("Max-Age=0");
  });
});
