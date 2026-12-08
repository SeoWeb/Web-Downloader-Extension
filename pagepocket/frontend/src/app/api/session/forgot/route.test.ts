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

function post(email = "a@b.co") {
  return POST(
    new NextRequest("http://localhost:3000/api/session/forgot", {
      method: "POST",
      headers: {
        origin: "http://localhost:3000",
        "content-type": "application/json",
      },
      body: JSON.stringify({ email }),
    }),
  );
}

describe("POST /api/session/forgot", () => {
  it("answers 202 with a constant body and never sets cookies", async () => {
    const gateway = () =>
      new Response(
        JSON.stringify({
          message:
            "If that address exists, we've sent password reset instructions.",
        }),
        { status: 202 },
      );
    fetchMock.mockResolvedValueOnce(gateway()).mockResolvedValueOnce(gateway());
    const first = await post("known@example.com");
    const second = await post("unknown@example.com");
    expect(first.status).toBe(202);
    expect(await first.json()).toEqual(await second.json());
    expect(first.headers.getSetCookie()).toEqual([]);
  });

  it("forwards the email to the gateway", async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ message: "m" }), { status: 202 }),
    );
    await post("a@b.co");
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe("http://localhost:8090/api/v1/auth/password/forgot");
    expect(JSON.parse(init.body)).toEqual({ email: "a@b.co" });
  });

  it("passes validation errors through", async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ detail: "Invalid email" }), {
        status: 400,
      }),
    );
    expect((await post()).status).toBe(400);
  });

  it("rejects a missing email locally", async () => {
    const res = await POST(
      new NextRequest("http://localhost:3000/api/session/forgot", {
        method: "POST",
        headers: {
          origin: "http://localhost:3000",
          "content-type": "application/json",
        },
        body: JSON.stringify({}),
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
