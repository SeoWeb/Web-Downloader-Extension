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

function post(token = "tok-123", newPassword = "brand-new-pass") {
  return POST(
    new NextRequest("http://localhost:3000/api/session/reset", {
      method: "POST",
      headers: {
        origin: "http://localhost:3000",
        "content-type": "application/json",
      },
      body: JSON.stringify({ token, new_password: newPassword }),
    }),
  );
}

describe("POST /api/session/reset", () => {
  it("forwards the token and new password and answers ok", async () => {
    fetchMock.mockResolvedValueOnce(new Response("{}", { status: 200 }));
    const res = await post();
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ ok: true });
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe("http://localhost:8090/api/v1/auth/password/reset");
    expect(JSON.parse(init.body)).toEqual({
      token: "tok-123",
      new_password: "brand-new-pass",
    });
  });

  it("never sets cookies (the caller signs in fresh afterwards)", async () => {
    fetchMock.mockResolvedValueOnce(new Response("{}", { status: 200 }));
    expect((await post()).headers.getSetCookie()).toEqual([]);
  });

  it("passes the generic dead-token error through as 400", async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          detail: {
            detail: "This reset link is invalid or has expired",
            api_version: "v1",
          },
        }),
        { status: 400 },
      ),
    );
    const res = await post("expired");
    expect(res.status).toBe(400);
    const body = await res.json();
    expect(body.error).toBe("This reset link is invalid or has expired");
  });

  it("rejects a missing token or password locally", async () => {
    const res = await POST(
      new NextRequest("http://localhost:3000/api/session/reset", {
        method: "POST",
        headers: {
          origin: "http://localhost:3000",
          "content-type": "application/json",
        },
        body: JSON.stringify({ token: "tok-123" }),
      }),
    );
    expect(res.status).toBe(400);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("maps gateway unavailability to 503", async () => {
    fetchMock.mockRejectedValueOnce(new TypeError("fetch failed"));
    expect((await post()).status).toBe(503);
  });
});
