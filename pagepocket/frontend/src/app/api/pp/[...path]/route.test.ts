import { describe, it, expect, vi, beforeAll, afterEach } from "vitest";
import { webcrypto } from "node:crypto";
import { NextRequest } from "next/server";

// env.ts parses process.env at import time — seed before importing the route.
process.env.NEXT_PUBLIC_API_BASE_URL ||= "http://localhost:8090/api/v1";
process.env.NEXT_PUBLIC_MARKETING_SITE_URL ||= "http://localhost:3000";
process.env.COOKIE_SECRET ||= "test-cookie-secret";
// Signed asset tokens (fix E) are ON for this suite; the OFF cases toggle
// process.env per test (the route resolves the config per request).
process.env.ASSET_TOKEN_SECRET ||= "test-asset-secret";

// jsdom may not expose WebCrypto — mintAssetToken needs crypto.subtle.
if (!globalThis.crypto?.subtle) {
  vi.stubGlobal("crypto", webcrypto);
}

const { GET, POST, DELETE } = await import("./route");
const { mintAssetToken } = await import("@/lib/asset-token");

const API_BASE = "http://localhost:8090/api/v1";
const fetchMock = vi.fn();

beforeAll(() => {
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  fetchMock.mockReset();
});

function base64url(payload: object): string {
  return btoa(JSON.stringify(payload))
    .replace(/\+/g, "-")
    .replace(/\//g, "_")
    .replace(/=+$/, "");
}

function makeAccessToken(
  sub: string,
  exp = Math.floor(Date.now() / 1000) + 3600,
): string {
  return `${base64url({ alg: "none" })}.${base64url({ sub, ver: 1, exp })}.sig`;
}

function callGet(path: string[], cookie?: string) {
  const request = new NextRequest(
    `http://localhost:3000/api/pp/${path.join("/")}`,
    { ...(cookie ? { headers: { cookie } } : {}) },
  );
  return GET(request, { params: Promise.resolve({ path }) });
}

function callApi(
  method: string,
  path: string[],
  init?: {
    body?: string;
    contentType?: string;
    cookie?: string;
    headers?: Record<string, string>;
  },
) {
  // Same-origin by default (the CSRF guard rejects unsafe methods without
  // a matching Origin); tests override `origin` explicitly.
  const headers: Record<string, string> = {
    origin: "http://localhost:3000",
    ...init?.headers,
  };
  if (init?.contentType) headers["content-type"] = init.contentType;
  if (init?.cookie) headers["cookie"] = init.cookie;
  const request = new NextRequest(
    `http://localhost:3000/api/pp/${path.join("/")}`,
    {
      method,
      headers,
      ...(init?.body !== undefined ? { body: init.body } : {}),
    },
  );
  const handler = method === "POST" ? POST : method === "DELETE" ? DELETE : GET;
  return handler(request, { params: Promise.resolve({ path }) });
}

function gatewayResponse(body: string, headers: Record<string, string>) {
  return new Response(body, { status: 200, headers });
}

function streamResponse(body: string, headers: Record<string, string>) {
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(new TextEncoder().encode(body));
      controller.close();
    },
  });
  return new Response(stream, { status: 200, headers });
}

describe("GET /api/pp/archive/*/f/* — archived-html-serving headers", () => {
  it("HTML file: sandbox CSP, nosniff, pinned utf-8 type, no-referrer", async () => {
    fetchMock.mockResolvedValue(
      gatewayResponse("<p>hi</p>", {
        "Content-Type": "text/html; charset=utf-8",
      }),
    );

    const res = await callGet(["archive", "page-1", "f", "index.html"]);

    expect(res.status).toBe(200);
    expect(res.headers.get("content-security-policy")).toBe(
      "sandbox allow-popups allow-forms",
    );
    expect(res.headers.get("content-security-policy")).not.toContain(
      "allow-same-origin",
    );
    expect(res.headers.get("x-content-type-options")).toBe("nosniff");
    expect(res.headers.get("content-type")).toBe("text/html; charset=utf-8");
    expect(res.headers.get("referrer-policy")).toBe("no-referrer");
    expect(await res.text()).toBe("<p>hi</p>");
  });

  it("non-HTML asset: sandbox CSP + nosniff, stored content type, no referrer-policy", async () => {
    fetchMock.mockResolvedValue(
      gatewayResponse("png-bytes", { "Content-Type": "image/png" }),
    );

    const res = await callGet(["archive", "page-1", "f", "assets", "logo.png"]);

    expect(res.headers.get("content-security-policy")).toBe(
      "sandbox allow-popups allow-forms",
    );
    expect(res.headers.get("x-content-type-options")).toBe("nosniff");
    expect(res.headers.get("content-type")).toBe("image/png");
    expect(res.headers.get("referrer-policy")).toBeNull();
  });

  it("pins the content type from the file path when the gateway sends none", async () => {
    const response = gatewayResponse("<p>hi</p>", {});
    response.headers.delete("content-type"); // undici would default it
    fetchMock.mockResolvedValue(response);

    const res = await callGet(["archive", "page-1", "f", "index.html"]);

    expect(res.headers.get("content-type")).toBe("text/html; charset=utf-8");
    expect(res.headers.get("content-security-policy")).toBe(
      "sandbox allow-popups allow-forms",
    );
  });

  it("non-file API routes are proxied without the sandbox header set", async () => {
    fetchMock.mockResolvedValue(
      gatewayResponse("[]", { "Content-Type": "application/json" }),
    );

    const res = await callGet(["library", "collections"]);

    expect(res.status).toBe(200);
    expect(res.headers.get("content-security-policy")).toBeNull();
    expect(res.headers.get("referrer-policy")).toBeNull();
    expect(res.headers.get("content-type")).toBe("application/json");
  });
});

describe("private caching of cookie-authenticated files", () => {
  it("downgrades public/immutable to private, preserving max-age", async () => {
    fetchMock.mockResolvedValue(
      gatewayResponse("png", {
        "Content-Type": "image/png",
        "Cache-Control": "public, immutable, max-age=31536000",
      }),
    );

    const res = await callGet(["archive", "page-1", "f", "assets", "logo.png"]);

    expect(res.headers.get("cache-control")).toBe("private, max-age=31536000");
  });

  it("never leaves public or immutable on a file response (already-private kept)", async () => {
    fetchMock.mockResolvedValue(
      gatewayResponse("png", {
        "Content-Type": "image/png",
        "Cache-Control": "immutable, max-age=60",
      }),
    );

    const res = await callGet(["archive", "page-1", "f", "assets", "logo.png"]);

    const cc = res.headers.get("cache-control") ?? "";
    expect(cc).toContain("private");
    expect(cc).not.toContain("public");
    expect(cc).not.toContain("immutable");
    expect(cc).toContain("max-age=60");
  });

  it("sets private when the gateway sends no cache-control on a file", async () => {
    fetchMock.mockResolvedValue(
      gatewayResponse("<p>hi</p>", {
        "Content-Type": "text/html; charset=utf-8",
      }),
    );

    const res = await callGet(["archive", "page-1", "f", "index.html"]);

    expect(res.headers.get("cache-control")).toBe("private");
  });

  it("non-file JSON responses keep their upstream cache-control unchanged", async () => {
    fetchMock.mockResolvedValue(
      gatewayResponse("[]", { "Content-Type": "application/json" }),
    );

    const res = await callGet(["library", "collections"]);

    expect(res.headers.get("cache-control")).toBeNull();
  });
});

describe("opaque-origin viewer CORS (Origin echo on file responses)", () => {
  it("file response with Origin: null echoes ACAO null + credentials + Vary", async () => {
    fetchMock.mockResolvedValue(
      gatewayResponse("png-bytes", { "Content-Type": "image/png" }),
    );

    const res = await callApi(
      "GET",
      ["archive", "page-1", "f", "assets", "font.woff2"],
      {
        headers: { origin: "null" },
      },
    );

    expect(res.status).toBe(200);
    expect(res.headers.get("access-control-allow-origin")).toBe("null");
    expect(res.headers.get("access-control-allow-credentials")).toBe("true");
    expect(res.headers.get("vary")).toBe("Origin");
  });

  it("file response with a real Origin echoes it verbatim", async () => {
    fetchMock.mockResolvedValue(
      gatewayResponse("<p>hi</p>", {
        "Content-Type": "text/html; charset=utf-8",
      }),
    );

    const res = await callApi("GET", ["archive", "page-1", "f", "index.html"], {
      headers: { origin: "https://app.pagepocket.app" },
    });

    expect(res.headers.get("access-control-allow-origin")).toBe(
      "https://app.pagepocket.app",
    );
    expect(res.headers.get("access-control-allow-credentials")).toBe("true");
  });

  it("non-file JSON API response with Origin gains NO ACAO", async () => {
    fetchMock.mockResolvedValue(
      gatewayResponse("[]", { "Content-Type": "application/json" }),
    );

    const res = await callApi("GET", ["library", "collections"], {
      headers: { origin: "https://evil.example" },
    });

    expect(res.status).toBe(200);
    expect(res.headers.get("access-control-allow-origin")).toBeNull();
    expect(res.headers.get("access-control-allow-credentials")).toBeNull();
    expect(res.headers.get("vary")).toBeNull();
  });

  it("file response without Origin gains no CORS headers at all", async () => {
    fetchMock.mockResolvedValue(
      gatewayResponse("png-bytes", { "Content-Type": "image/png" }),
    );

    const res = await callGet(["archive", "page-1", "f", "assets", "logo.png"]);

    expect(res.headers.get("access-control-allow-origin")).toBeNull();
    expect(res.headers.get("access-control-allow-credentials")).toBeNull();
    expect(res.headers.get("vary")).toBeNull();
  });
});

describe("route allow-list and traversal rejection", () => {
  it("rejects decoded dot-dot escapes with 400 and never proxies", async () => {
    const res = await callGet(["api", "v1", "archive", "..", "..", "docs"]);

    expect(res.status).toBe(400);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("rejects encoded dot-segment variants with 400", async () => {
    for (const escape of ["%2e%2e", "%2E%2E", "%2e%2f"]) {
      fetchMock.mockClear();
      const res = await callGet([
        "api",
        "v1",
        "archive",
        escape,
        escape,
        "docs",
      ]);
      expect(res.status).toBe(400);
      expect(fetchMock).not.toHaveBeenCalled();
    }
  });

  it("rejects segments that decode into separators (encoded slashes)", async () => {
    const res = await callGet([
      "archive",
      "pages%2F..%2F..%2Fdocs",
      "f",
      "x.html",
    ]);

    expect(res.status).toBe(400);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("rejects composed paths outside the allowed route families (docs, openapi.json)", async () => {
    for (const path of [
      ["docs"],
      ["openapi.json"],
      ["health"],
      ["v1", "auth", "login"],
    ]) {
      fetchMock.mockClear();
      const res = await callGet(path);
      expect(res.status).toBe(400);
      expect(fetchMock).not.toHaveBeenCalled();
    }
  });

  it("forwards legitimate routes to the same normalized gateway path", async () => {
    fetchMock.mockResolvedValue(
      gatewayResponse("<p>hi</p>", {
        "Content-Type": "text/html; charset=utf-8",
      }),
    );

    const res = await callGet(["archive", "pages", "abc", "f", "index.html"]);

    expect(res.status).toBe(200);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [upstreamUrl] = fetchMock.mock.calls[0]!;
    expect(String(upstreamUrl)).toBe(
      `${API_BASE}/archive/pages/abc/f/index.html?`,
    );
  });

  it('admits the bare share family root: POST ["share"] forwards to /share', async () => {
    fetchMock.mockResolvedValue(
      gatewayResponse('{"token":"t"}', { "Content-Type": "application/json" }),
    );

    const res = await callApi("POST", ["share"], {
      body: JSON.stringify({ page_id: "p-1", is_public: true }),
      contentType: "application/json",
    });

    expect(res.status).toBe(200);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [upstreamUrl, init] = fetchMock.mock.calls[0]!;
    expect(String(upstreamUrl)).toBe(`${API_BASE}/share?`);
    expect(init!.method).toBe("POST");
  });

  it('admits the bare share family root: GET ["share"] forwards to /share', async () => {
    fetchMock.mockResolvedValue(
      gatewayResponse('{"token":"t"}', { "Content-Type": "application/json" }),
    );

    const res = await callGet(["share"]);

    expect(res.status).toBe(200);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [upstreamUrl] = fetchMock.mock.calls[0]!;
    expect(String(upstreamUrl)).toBe(`${API_BASE}/share?`);
  });

  it("still rejects same-prefix non-family paths (share -> shared)", async () => {
    const res = await callGet(["shared", "x"]);

    expect(res.status).toBe(400);
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe("conditional and media header passthrough", () => {
  it("forwards Range/Accept/If-None-Match/If-Modified-Since upstream", async () => {
    fetchMock.mockResolvedValue(
      gatewayResponse("chunk", {
        "Content-Type": "application/octet-stream",
        "Content-Range": "bytes 1000-1999/5000",
      }),
    );

    const request = new NextRequest(
      "http://localhost:3000/api/pp/archive/page-1/f/video.mp4",
      {
        headers: {
          range: "bytes=1000-1999",
          accept: "*/*",
          "if-none-match": '"etag-1"',
          "if-modified-since": "Wed, 01 Jan 2025 00:00:00 GMT",
        },
      },
    );
    await GET(request, {
      params: Promise.resolve({
        path: ["archive", "page-1", "f", "video.mp4"],
      }),
    });

    const [, init] = fetchMock.mock.calls[fetchMock.mock.calls.length - 1]!;
    const upstreamHeaders = init!.headers! as Record<string, string>;
    expect(upstreamHeaders["Range"]).toBe("bytes=1000-1999");
    expect(upstreamHeaders["Accept"]).toBe("*/*");
    expect(upstreamHeaders["If-None-Match"]).toBe('"etag-1"');
    expect(upstreamHeaders["If-Modified-Since"]).toBe(
      "Wed, 01 Jan 2025 00:00:00 GMT",
    );
  });

  it("forwards the caller Content-Type instead of hardcoding application/json", async () => {
    fetchMock.mockResolvedValue(
      gatewayResponse("ok", { "Content-Type": "text/plain" }),
    );

    await callApi("POST", ["library", "collections"], {
      body: "a,b,c",
      contentType: "text/csv",
    });

    const [, init] = fetchMock.mock.calls[0]!;
    const upstreamHeaders = init!.headers! as Record<string, string>;
    expect(upstreamHeaders["Content-Type"]).toBe("text/csv");
  });

  it("passes a 206 partial-content response through untouched", async () => {
    fetchMock.mockResolvedValue(
      new Response("chunk", {
        status: 206,
        headers: {
          "Content-Type": "video/mp4",
          "Content-Range": "bytes 0-4/100",
        },
      }),
    );

    const res = await callGet(["archive", "page-1", "f", "video.mp4"]);

    expect(res.status).toBe(206);
    expect(res.headers.get("content-range")).toBe("bytes 0-4/100");
  });
});

describe("streaming body handling", () => {
  it("streams upstream response bodies without buffering", async () => {
    fetchMock.mockResolvedValue(
      streamResponse("streamed-bytes", {
        "Content-Type": "application/octet-stream",
      }),
    );

    const res = await callGet(["archive", "page-1", "f", "big.zip"]);

    expect(await res.text()).toBe("streamed-bytes");
  });

  it("forwards DELETE request bodies to the gateway", async () => {
    fetchMock.mockResolvedValue(
      gatewayResponse('{"success":true}', {
        "Content-Type": "application/json",
      }),
    );

    const res = await callApi("DELETE", ["library", "collections", "x"], {
      body: JSON.stringify({ purge: true }),
      contentType: "application/json",
    });

    expect(res.status).toBe(200);
    const [, init] = fetchMock.mock.calls[0]!;
    expect(init!.body).toBe(JSON.stringify({ purge: true }));
    expect(init!.method as string).toBe("DELETE");
  });

  it("streams non-JSON request bodies through (not buffered text)", async () => {
    fetchMock.mockResolvedValue(
      gatewayResponse("ok", { "Content-Type": "text/plain" }),
    );

    await callApi("POST", ["library", "collections"], {
      body: "raw-upload-bytes",
      contentType: "application/octet-stream",
    });

    const [, init] = fetchMock.mock.calls[0]!;
    expect(init!.body).toBeInstanceOf(ReadableStream);
  });
});

describe("refresh hardening", () => {
  const cookie = (sub: string) =>
    `__Host-pp_access=${makeAccessToken(sub)}; __Host-pp_refresh=r-old`;

  function jsonResponse(body: unknown, status: number) {
    return new Response(JSON.stringify(body), {
      status,
      headers: { "Content-Type": "application/json" },
    });
  }

  it("returns 503 (not a raw 500) when the refresh call throws", async () => {
    fetchMock.mockImplementation(async (url: string | URL) => {
      if (String(url).endsWith("/auth/refresh")) {
        throw new TypeError("fetch failed");
      }
      return jsonResponse({ detail: "expired" }, 401);
    });

    const res = await callGet(["library", "collections"], cookie("user-1"));

    expect(res.status).toBe(503);
    const body = (await res.json()) as { error: string };
    expect(body.error).toBeTruthy();
  });

  it("returns 503 when the refresh response is not JSON", async () => {
    fetchMock.mockImplementation(async (url: string | URL) => {
      if (String(url).endsWith("/auth/refresh")) {
        return new Response("<html>gateway error</html>", { status: 200 });
      }
      return jsonResponse({ detail: "expired" }, 401);
    });

    const res = await callGet(["library", "collections"], cookie("user-2"));

    expect(res.status).toBe(503);
  });

  it("signs out (401 + cleared cookies) when refresh is 401", async () => {
    fetchMock.mockImplementation(async (url: string | URL) => {
      if (String(url).endsWith("/auth/refresh")) {
        return jsonResponse({ detail: "invalid" }, 401);
      }
      return jsonResponse({ detail: "expired" }, 401);
    });

    const res = await callGet(["library", "collections"], cookie("user-3"));

    expect(res.status).toBe(401);
    const cookies = res.headers.getSetCookie().join("\n");
    expect(cookies).toContain("__Host-pp_access=;");
    expect(cookies).toContain("__Host-pp_refresh=;");
  });

  it("keeps the session (503) when refresh fails with a gateway 5xx", async () => {
    fetchMock.mockImplementation(async (url: string | URL) => {
      if (String(url).endsWith("/auth/refresh")) {
        return jsonResponse({ detail: "unavailable" }, 503);
      }
      return jsonResponse({ detail: "expired" }, 401);
    });

    const res = await callGet(["library", "collections"], cookie("user-4"));

    expect(res.status).toBe(503);
  });

  it("retries the original request once and rotates cookies when refresh succeeds", async () => {
    const newAccess = makeAccessToken("user-5");
    fetchMock.mockImplementation(async (url: string | URL) => {
      if (String(url).endsWith("/auth/refresh")) {
        return jsonResponse(
          { access_token: newAccess, refresh_token: "r-new" },
          200,
        );
      }
      if (fetchMock.mock.calls.length <= 1) {
        return jsonResponse({ detail: "expired" }, 401);
      }
      return gatewayResponse("[]", { "Content-Type": "application/json" });
    });

    const res = await callGet(["library", "collections"], cookie("user-5"));

    expect(res.status).toBe(200);
    const cookies = res.headers.getSetCookie().join("\n");
    expect(cookies).toContain("__Host-pp_access=");
    expect(cookies).toContain("__Host-pp_refresh=r-new");
  });

  it("never writes an empty pp_refresh cookie when no refresh token is rotated", async () => {
    const newAccess = makeAccessToken("user-6");
    fetchMock.mockImplementation(async (url: string | URL) => {
      if (String(url).endsWith("/auth/refresh")) {
        return jsonResponse({ access_token: newAccess }, 200);
      }
      if (fetchMock.mock.calls.length <= 1) {
        return jsonResponse({ detail: "expired" }, 401);
      }
      return gatewayResponse("[]", { "Content-Type": "application/json" });
    });

    const res = await callGet(["library", "collections"], cookie("user-6"));

    expect(res.status).toBe(200);
    const cookies = res.headers.getSetCookie().join("\n");
    expect(cookies).toContain("__Host-pp_access=");
    expect(cookies).not.toContain("__Host-pp_refresh=");
    expect(cookies).not.toContain("__Host-pp_refresh=;");
  });

  it("collapses concurrent 401s into exactly one refresh call", async () => {
    const newAccess = makeAccessToken("user-7");
    let initialCalls = 0;
    let refreshCalls = 0;
    fetchMock.mockImplementation(async (url: string | URL) => {
      if (String(url).endsWith("/auth/refresh")) {
        refreshCalls++;
        return jsonResponse(
          { access_token: newAccess, refresh_token: "r-new" },
          200,
        );
      }
      initialCalls++;
      if (initialCalls <= 2) {
        return jsonResponse({ detail: "expired" }, 401);
      }
      return gatewayResponse("[]", { "Content-Type": "application/json" });
    });

    const [a, b] = await Promise.all([
      callGet(["library", "collections"], cookie("user-7")),
      callGet(["search", "x"], cookie("user-7")),
    ]);

    expect(a.status).toBe(200);
    expect(b.status).toBe(200);
    expect(refreshCalls).toBe(1);
  });

  it("does NOT share a refresh between different refresh tokens even with the same (forged) sub", async () => {
    // Attacker forges pp_access with the victim's sub and holds their own
    // (or no valid) refresh token. They must never receive the victim's
    // rotated cookies.
    const refreshBodies: string[] = [];
    let releaseVictim!: () => void;
    const victimGate = new Promise<void>((r) => (releaseVictim = r));
    fetchMock.mockImplementation(
      async (url: string | URL, init?: RequestInit) => {
        if (String(url).endsWith("/auth/refresh")) {
          const body = String(init?.body);
          refreshBodies.push(body);
          if (body.includes("r-victim")) {
            await victimGate;
            return jsonResponse(
              {
                access_token: makeAccessToken("victim"),
                refresh_token: "r-victim-new",
              },
              200,
            );
          }
          return jsonResponse({ detail: "invalid" }, 401);
        }
        const auth = (init?.headers as Record<string, string>)?.[
          "Authorization"
        ];
        if (auth === `Bearer ${makeAccessToken("victim")}`) {
          return gatewayResponse("[]", { "Content-Type": "application/json" });
        }
        return jsonResponse({ detail: "expired" }, 401);
      },
    );

    const victimReq = callGet(
      ["library", "collections"],
      `__Host-pp_access=${makeAccessToken("victim", 1)}; __Host-pp_refresh=r-victim`,
    );
    const attackerReq = callGet(
      ["library", "collections"],
      `__Host-pp_access=${makeAccessToken("victim", 1)}; __Host-pp_refresh=r-attacker`,
    );
    // Let both requests reach the refresh step before releasing the victim.
    await new Promise((r) => setTimeout(r, 10));
    releaseVictim();
    const [victim, attacker] = await Promise.all([victimReq, attackerReq]);

    expect(refreshBodies).toHaveLength(2);
    expect(victim.status).toBe(200);
    expect(victim.headers.getSetCookie().join("\n")).toContain(
      "__Host-pp_refresh=r-victim-new",
    );
    expect(attacker.status).toBe(401);
    const attackerCookies = attacker.headers.getSetCookie().join("\n");
    expect(attackerCookies).not.toContain("r-victim-new");
    expect(attackerCookies).toContain("__Host-pp_refresh=;");
  });

  it("requests without a refresh cookie never join a shared refresh", async () => {
    let releaseVictim!: () => void;
    const victimGate = new Promise<void>((r) => (releaseVictim = r));
    let refreshCalls = 0;
    fetchMock.mockImplementation(
      async (url: string | URL, init?: RequestInit) => {
        if (String(url).endsWith("/auth/refresh")) {
          refreshCalls++;
          await victimGate;
          return jsonResponse(
            {
              access_token: makeAccessToken("victim"),
              refresh_token: "r-victim-new",
            },
            200,
          );
        }
        const auth = (init?.headers as Record<string, string>)?.[
          "Authorization"
        ];
        if (auth === `Bearer ${makeAccessToken("victim")}`) {
          return gatewayResponse("[]", { "Content-Type": "application/json" });
        }
        return jsonResponse({ detail: "expired" }, 401);
      },
    );

    const victimReq = callGet(
      ["library", "collections"],
      `__Host-pp_access=${makeAccessToken("victim", 1)}; __Host-pp_refresh=r-victim`,
    );
    // Cookieless and forged-sub-without-refresh callers.
    const anonReq = callGet(["library", "collections"]);
    const forgedReq = callGet(
      ["library", "collections"],
      `__Host-pp_access=${makeAccessToken("victim", 1)}`,
    );
    await new Promise((r) => setTimeout(r, 10));
    releaseVictim();
    const [victim, anon, forged] = await Promise.all([
      victimReq,
      anonReq,
      forgedReq,
    ]);

    expect(refreshCalls).toBe(1);
    expect(victim.status).toBe(200);
    for (const res of [anon, forged]) {
      expect(res.status).toBe(401);
      expect(res.headers.getSetCookie().join("\n")).not.toContain(
        "r-victim-new",
      );
    }
  });

  it("two different refresh tokens refresh concurrently and each gets its own cookies", async () => {
    fetchMock.mockImplementation(
      async (url: string | URL, init?: RequestInit) => {
        if (String(url).endsWith("/auth/refresh")) {
          const { refresh_token } = JSON.parse(String(init?.body)) as {
            refresh_token: string;
          };
          await new Promise((r) => setTimeout(r, 5));
          return jsonResponse(
            {
              access_token: makeAccessToken(`u-${refresh_token}`),
              refresh_token: `${refresh_token}-new`,
            },
            200,
          );
        }
        const auth = (init?.headers as Record<string, string>)?.[
          "Authorization"
        ];
        if (auth?.includes(base64url({ alg: "none" })) && auth.length > 0) {
          const sub = JSON.parse(atob(auth.split(".")[1]!)) as { sub: string };
          if (sub.sub.startsWith("u-")) {
            return gatewayResponse("[]", {
              "Content-Type": "application/json",
            });
          }
        }
        return jsonResponse({ detail: "expired" }, 401);
      },
    );

    const [a, b] = await Promise.all([
      callGet(
        ["library", "collections"],
        "__Host-pp_access=x.y.z; __Host-pp_refresh=ra",
      ),
      callGet(
        ["library", "collections"],
        "__Host-pp_access=x.y.z; __Host-pp_refresh=rb",
      ),
    ]);
    expect(a.status).toBe(200);
    expect(b.status).toBe(200);
    expect(a.headers.getSetCookie().join("\n")).toContain(
      "__Host-pp_refresh=ra-new",
    );
    expect(a.headers.getSetCookie().join("\n")).not.toContain("rb-new");
    expect(b.headers.getSetCookie().join("\n")).toContain(
      "__Host-pp_refresh=rb-new",
    );
    expect(b.headers.getSetCookie().join("\n")).not.toContain("ra-new");
  });

  it("forwards only the trusted last X-Forwarded-For hop to the gateway", async () => {
    fetchMock.mockResolvedValue(
      gatewayResponse("[]", { "Content-Type": "application/json" }),
    );

    const request = new NextRequest(
      "http://localhost:3000/api/pp/library/collections",
      {
        headers: {
          "x-forwarded-for": "203.0.113.7, 10.0.0.2",
        },
      },
    );
    await GET(request, {
      params: Promise.resolve({ path: ["library", "collections"] }),
    });

    const [, init] = fetchMock.mock.calls[0]!;
    const upstreamHeaders = init!.headers! as Record<string, string>;
    expect(upstreamHeaders["X-Forwarded-For"]).toBe("10.0.0.2");
  });
});

describe("signed asset tokens (fix E — credential-less viewer loads)", () => {
  const ASSET_SECRET = "test-asset-secret";
  const cookieFor = (sub: string) => `__Host-pp_access=${makeAccessToken(sub)}`;

  function expectedToken(pageId: string, userId: string) {
    return mintAssetToken({
      secret: ASSET_SECRET,
      pageId,
      userId,
      ver: 1,
      ttlSeconds: 604800,
    });
  }

  it("injects <base href='./at/{token}/'> after <head> of the served HTML — relative refs stay untouched", async () => {
    const pageId = "p-1";
    // Realistic stored HTML (prod finding): RELATIVE asset refs, inline
    // <style> url(), modulepreload with crossorigin, and NO <base> tag.
    const html = [
      `<!doctype html><html lang="en"><head><meta charset="utf-8">`,
      `<link rel="modulepreload" href="./_app/entry.B_c7_SPs.js" crossorigin="">`,
      `<link rel="stylesheet" href="./styles/entry.B_c7_SPs.css">`,
      `<style>.i{mask:url("./images/day-cloudy.svg")}</style>`,
      `</head><body><img src="./images/x.svg">`,
      `<img src="/api/pp/archive/pages/p-2/f/other.png">`,
      `<a href="/api/sc/tok/f/index.html">share</a></body></html>`,
    ].join("");
    fetchMock.mockResolvedValue(
      gatewayResponse(html, { "Content-Type": "text/html; charset=utf-8" }),
    );

    const res = await callGet(
      ["archive", "pages", pageId, "f", "index.html"],
      cookieFor("user-e1"),
    );
    const body = await res.text();

    const token = await expectedToken(pageId, "user-e1");
    // The base element lands immediately after <head>, before every ref.
    expect(body).toContain(
      `<head><base href="./at/${token}/"><meta charset="utf-8">`,
    );
    // …and resolves to the tokenized f-route the gateway accepts.
    expect(
      new URL(
        `./at/${token}/`,
        "https://x.test/api/pp/archive/pages/p-1/f/index.html",
      ).pathname,
    ).toBe(`/api/pp/archive/pages/p-1/f/at/${token}/`);
    // No asset URL is rewritten — relative refs and the inline style keep
    // their bytes; other pages' links and share URLs are never touched.
    expect(body).toContain(`href="./styles/entry.B_c7_SPs.css"`);
    expect(body).toContain(`mask:url("./images/day-cloudy.svg")`);
    expect(body).toContain("/api/pp/archive/pages/p-2/f/other.png");
    expect(body).toContain("/api/sc/tok/f/index.html");
    expect(body).not.toContain("/at/at/");
    expect(body.match(/at\//g)).toHaveLength(1);
    // The upstream request URL is untouched — the injection is response-only.
    expect(String(fetchMock.mock.calls[0]![0])).toBe(
      `${API_BASE}/archive/pages/${pageId}/f/index.html?`,
    );
  });

  it("retokenizes an existing <base href> that points at this page's f-route", async () => {
    const prefix = "/api/pp/archive/pages/p-1/f/";
    fetchMock.mockResolvedValue(
      gatewayResponse(
        `<html><head><base href="${prefix}"></head><body><img src="./x.png"></body></html>`,
        { "Content-Type": "text/html; charset=utf-8" },
      ),
    );

    const res = await callGet(
      ["archive", "pages", "p-1", "f", "index.html"],
      cookieFor("user-e1b"),
    );

    const token = await expectedToken("p-1", "user-e1b");
    expect(await res.text()).toContain(`<base href="${prefix}at/${token}/">`);
  });

  it("rewritten HTML carries Cache-Control: private, no-cache and keeps the sandbox headers", async () => {
    fetchMock.mockResolvedValue(
      gatewayResponse(
        `<html><head><title>t</title></head><body><img src="./i.png"></body></html>`,
        {
          "Content-Type": "text/html; charset=utf-8",
          "Cache-Control": "public, max-age=3600",
        },
      ),
    );

    const res = await callGet(
      ["archive", "pages", "p-1", "f", "index.html"],
      cookieFor("user-e2"),
    );

    expect(res.headers.get("cache-control")).toBe("private, no-cache");
    expect(res.headers.get("content-security-policy")).toBe(
      "sandbox allow-popups allow-forms",
    );
    expect(res.headers.get("access-control-allow-origin")).toBeNull();
  });

  it("mints the same token for repeated views within the bucket", async () => {
    // A fresh Response per call — mockResolvedValue would replay one consumed
    // body for every repeat view.
    fetchMock.mockImplementation(() =>
      gatewayResponse(
        `<html><head></head><body><img src="./i.png"></body></html>`,
        { "Content-Type": "text/html" },
      ),
    );
    const extract = (body: string) =>
      /<base href="\.\/at\/([^"]+)">/.exec(body)?.[1];

    const a = await callGet(
      ["archive", "pages", "p-1", "f", "index.html"],
      cookieFor("user-e3"),
    );
    const b = await callGet(
      ["archive", "pages", "p-1", "f", "index.html"],
      cookieFor("user-e3"),
    );

    const tokenA = extract(await a.text());
    expect(tokenA).toBeTruthy();
    expect(extract(await b.text())).toBe(tokenA);
    // A different user viewing the same page gets a different token.
    const other = await callGet(
      ["archive", "pages", "p-1", "f", "index.html"],
      cookieFor("user-e3b"),
    );
    expect(extract(await other.text())).not.toBe(tokenA);
  });

  it("is idempotent — an already-tokenized base href is left untouched (no /at/at/)", async () => {
    const html = `<html><head><base href="/api/pp/archive/pages/p-1/f/at/abc.def/"></head><body><img src="./x.png"></body></html>`;
    fetchMock.mockResolvedValue(
      gatewayResponse(html, { "Content-Type": "text/html; charset=utf-8" }),
    );

    const res = await callGet(
      ["archive", "pages", "p-1", "f", "index.html"],
      cookieFor("user-e4"),
    );

    expect(await res.text()).toBe(html);
    expect(res.headers.get("cache-control")).not.toContain("no-cache");
  });

  it("leaves HTML with a base pointing elsewhere byte-identical (fail-safe, no no-cache)", async () => {
    const html = `<html><head><base href="/f/"></head><body><img src="./x.png"></body></html>`;
    fetchMock.mockResolvedValue(
      gatewayResponse(html, { "Content-Type": "text/html; charset=utf-8" }),
    );

    const res = await callGet(
      ["archive", "pages", "p-1", "f", "index.html"],
      cookieFor("user-e4b"),
    );

    expect(await res.text()).toBe(html);
    expect(res.headers.get("cache-control")).not.toContain("no-cache");
  });

  it("never rewrites css/js/img bytes — they keep the privatized cache-control", async () => {
    fetchMock.mockResolvedValue(
      gatewayResponse("body{color:red}", {
        "Content-Type": "text/css; charset=utf-8",
        "Cache-Control": "public, max-age=31536000, immutable",
      }),
    );

    const res = await callGet(
      ["archive", "pages", "p-1", "f", "at", "abc.def", "assets", "style.css"],
      cookieFor("user-e5"),
    );

    expect(await res.text()).toBe("body{color:red}");
    // privatizeCacheControl strips public/immutable, keeps max-age.
    expect(res.headers.get("cache-control")).toBe("private, max-age=31536000");
    expect(res.headers.get("content-security-policy")).toBe(
      "sandbox allow-popups allow-forms",
    );
  });

  it("feature OFF (secret unset or empty) serves HTML byte-identical to today", async () => {
    const html = '<img src="/api/pp/archive/pages/p-1/f/i.png">';
    fetchMock.mockImplementation(() =>
      gatewayResponse(html, { "Content-Type": "text/html; charset=utf-8" }),
    );

    try {
      for (const secret of [undefined, ""]) {
        if (secret === undefined) {
          delete process.env.ASSET_TOKEN_SECRET;
        } else {
          process.env.ASSET_TOKEN_SECRET = secret;
        }
        const res = await callGet(
          ["archive", "pages", "p-1", "f", "index.html"],
          cookieFor("user-e6"),
        );
        expect(await res.text()).toBe(html);
        expect(res.headers.get("cache-control")).toBe("private");
      }
    } finally {
      process.env.ASSET_TOKEN_SECRET = ASSET_SECRET;
    }
  });

  it("serves HTML untouched without an authenticated user (nothing to bind the token to)", async () => {
    const html = '<img src="/api/pp/archive/pages/p-1/f/i.png">';
    fetchMock.mockResolvedValue(
      gatewayResponse(html, { "Content-Type": "text/html; charset=utf-8" }),
    );

    const res = await callGet(["archive", "pages", "p-1", "f", "index.html"]);

    expect(await res.text()).toBe(html);
    expect(res.headers.get("cache-control")).toBe("private");
  });

  it("classifies /archive/pages/{id}/f/* as a file route (sandbox + opaque-origin CORS + private)", async () => {
    fetchMock.mockResolvedValue(
      gatewayResponse("png-bytes", { "Content-Type": "image/png" }),
    );

    const res = await callApi(
      "GET",
      ["archive", "pages", "p-1", "f", "assets", "logo.png"],
      { headers: { origin: "null" } },
    );

    expect(res.headers.get("access-control-allow-origin")).toBe("null");
    expect(res.headers.get("access-control-allow-credentials")).toBe("true");
    expect(res.headers.get("vary")).toBe("Origin");
    expect(res.headers.get("content-security-policy")).toBe(
      "sandbox allow-popups allow-forms",
    );
    expect(res.headers.get("cache-control")).toBe("private");
  });
});

describe("CSRF origin check on unsafe methods", () => {
  it("rejects a cross-site POST with 403 without calling the gateway", async () => {
    const res = await callApi("POST", ["library", "collections"], {
      body: "{}",
      contentType: "application/json",
      cookie: `__Host-pp_access=${makeAccessToken("u")}`,
      headers: { origin: "https://evil.example" },
    });
    expect(res.status).toBe(403);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("rejects a DELETE with Origin: null", async () => {
    const res = await callApi("DELETE", ["library", "collections", "1"], {
      headers: { origin: "null" },
    });
    expect(res.status).toBe(403);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("accepts a same-origin POST", async () => {
    fetchMock.mockResolvedValue(
      gatewayResponse("{}", { "Content-Type": "application/json" }),
    );
    const res = await callApi("POST", ["library", "collections"], {
      body: "{}",
      contentType: "application/json",
    });
    expect(res.status).toBe(200);
  });

  it("leaves GET untouched even with a foreign Origin (sandboxed viewer)", async () => {
    fetchMock.mockResolvedValue(
      gatewayResponse("[]", { "Content-Type": "application/json" }),
    );
    const res = await callApi("GET", ["library", "collections"], {
      headers: { origin: "https://evil.example" },
    });
    expect(res.status).toBe(200);
  });
});
