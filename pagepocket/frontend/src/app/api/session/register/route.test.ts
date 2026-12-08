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

function post() {
  return POST(
    new NextRequest("http://localhost:3000/api/session/register", {
      method: "POST",
      headers: {
        origin: "http://localhost:3000",
        "content-type": "application/json",
      },
      body: JSON.stringify({
        name: "A",
        email: "a@b.co",
        password: "secret-123",
      }),
    }),
  );
}

describe("POST /api/session/register", () => {
  it("answers identically for any 202 and never sets cookies", async () => {
    const gateway = () =>
      new Response(JSON.stringify({ message: "generic" }), { status: 202 });
    fetchMock.mockResolvedValueOnce(gateway()).mockResolvedValueOnce(gateway());
    const first = await post();
    const second = await post();
    expect(first.status).toBe(202);
    expect(await first.json()).toEqual(await second.json());
    expect(first.headers.getSetCookie()).toEqual([]);
  });

  it("passes validation errors through", async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ detail: "Invalid email" }), {
        status: 400,
      }),
    );
    expect((await post()).status).toBe(400);
  });
});
