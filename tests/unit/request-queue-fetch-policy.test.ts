/**
 * Fetch security policy for page-chosen resource URLs (RequestQueue):
 * - only http(s) is fetched
 * - loopback/private/link-local/CGNAT/ULA hosts and intranet names are
 *   refused unless the archived document is itself on such a host
 * - cookies only for the archived document's own origin/site; otherwise and
 *   without a documentUrl, credentials: "omit"
 * - a credentialed response that ended off-site is re-requested cookieless;
 *   redirects ending on a
 *   private host are refused; credentialed bodies never enter the dedup cache
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  RequestQueue,
  getFetchPolicyViolation,
  isPrivateOrInternalHost,
  shouldSendCredentials,
} from "../../src/utils/RequestQueue";
import { policyFetch } from "../../src/utils/policyFetch";
import { DomainLimiterFactory } from "../../src/utils/DomainLimiter";
import {
  RequestPriority,
  RequestQueueError,
  RequestResult,
  ResourceType,
} from "../../src/types/queue";

const ROBOTS_OK = "User-agent: *\nAllow: /\n";

const hostOf = (url: string) => new URL(url).hostname;

describe("isPrivateOrInternalHost", () => {
  it.each([
    "http://127.0.0.1/",
    "http://127.1/", // shorthand, canonicalized by URL
    "http://2130706433/", // decimal loopback
    "http://0x7f000001/",
    "http://10.1.2.3/",
    "http://172.16.0.1/",
    "http://172.31.255.255/",
    "http://192.168.1.1/",
    "http://169.254.169.254/",
    "http://100.64.0.1/",
    "http://0.0.0.0/",
    "http://[::1]/",
    "http://[::]/",
    "http://[fd00::1]/",
    "http://[fe80::1]/",
    "http://[::ffff:192.168.0.1]/",
    "http://[::ffff:127.0.0.1]/",
    "http://localhost/",
    "http://localhost./",
    "http://foo.localhost/",
    "http://printer.local/",
    "http://wiki.corp.internal/",
    "http://router/",
  ])("treats %s as private", (url) => {
    expect(isPrivateOrInternalHost(hostOf(url))).toBe(true);
  });

  it.each([
    "https://example.com/",
    "https://8.8.8.8/",
    "https://172.32.0.1/",
    "https://100.128.0.1/",
    "https://[2606:4700::1111]/",
    "https://[::ffff:8.8.8.8]/",
  ])("treats %s as public", (url) => {
    expect(isPrivateOrInternalHost(hostOf(url))).toBe(false);
  });
});

describe("getFetchPolicyViolation", () => {
  it.each([
    "file:///etc/passwd",
    "ftp://example.com/x",
    "chrome://settings",
    "chrome-extension://abc/x.js",
    "filesystem:https://example.com/temporary/x",
    "data:text/plain,hi",
    "not a url",
  ])("refuses non-http(s) URL %s", (url) => {
    expect(getFetchPolicyViolation(url, "https://example.com/")).not.toBeNull();
  });

  it("refuses private hosts for a public page and without a document", () => {
    expect(
      getFetchPolicyViolation(
        "http://192.168.1.1/admin",
        "https://evil.example/",
      ),
    ).not.toBeNull();
    expect(getFetchPolicyViolation("http://localhost:8080/x")).not.toBeNull();
  });

  it("allows private hosts when the archived page is itself on the intranet", () => {
    expect(
      getFetchPolicyViolation(
        "http://192.168.1.5/logo.png",
        "http://192.168.1.5/index.html",
      ),
    ).toBeNull();
    expect(
      getFetchPolicyViolation(
        "http://cdn.corp.internal/a.css",
        "http://wiki.corp.internal/page",
      ),
    ).toBeNull();
  });

  it("allows public hosts", () => {
    expect(getFetchPolicyViolation("https://cdn.example.net/a.png")).toBeNull();
  });
});

describe("shouldSendCredentials", () => {
  const doc = "https://www.example.com/page.html";

  it("sends cookies same-origin and to the document's own site", () => {
    expect(shouldSendCredentials("https://www.example.com/a.png", doc)).toBe(
      true,
    );
    expect(shouldSendCredentials("https://static.example.com/a.png", doc)).toBe(
      true,
    );
    expect(shouldSendCredentials("https://example.com/a.png", doc)).toBe(true);
  });

  it("omits cookies cross-site, on downgrade, and without a document", () => {
    expect(shouldSendCredentials("https://mail.google.com/x", doc)).toBe(false);
    expect(shouldSendCredentials("https://example.com.evil.io/x", doc)).toBe(
      false,
    );
    expect(shouldSendCredentials("http://static.example.com/x", doc)).toBe(
      false,
    );
    expect(shouldSendCredentials("https://www.example.com/a.png")).toBe(false);
    // Sibling subdomains of a shared host are not "same site".
    expect(
      shouldSendCredentials(
        "https://victim.github.io/x",
        "https://attacker.github.io/",
      ),
    ).toBe(false);
  });
});

describe("RequestQueue fetch policy", () => {
  type FetchHandler = (
    url: string,
    init: RequestInit,
  ) => Response | Promise<Response>;

  const stubFetch = (handler: FetchHandler) => {
    const fetchMock = vi.fn(
      async (url: string | URL | Request, init?: RequestInit) =>
        handler(String(url), (init ?? {}) as RequestInit),
    );
    vi.stubGlobal("fetch", fetchMock);
    return fetchMock;
  };

  const assetCallsOf = (
    fetchMock: ReturnType<typeof vi.fn>,
  ): Array<[string, RequestInit]> =>
    fetchMock.mock.calls.filter(
      (call: unknown[]) => !String(call[0]).includes("/robots.txt"),
    ) as Array<[string, RequestInit]>;

  const createQueue = () =>
    new RequestQueue({
      throttling: {
        requestTimeout: 5000,
        maxRetries: 0,
        maxConcurrentRequests: 4,
      },
    });

  const enqueue = (
    queue: RequestQueue,
    url: string,
    documentUrl?: string,
  ): Promise<
    { ok: true; result: RequestResult } | { ok: false; error: Error }
  > =>
    new Promise((resolve) => {
      queue
        .enqueue({
          url,
          resourceType: ResourceType.IMAGE,
          priority: RequestPriority.NORMAL,
          domain: "",
          dependencies: [],
          retryCount: 0,
          estimatedSize: 0,
          documentUrl,
          onComplete: (result) => resolve({ ok: true, result }),
          onError: (error) => resolve({ ok: false, error }),
        })
        .catch((error: Error) => resolve({ ok: false, error }));
    });

  beforeEach(() => {
    vi.useFakeTimers();
    DomainLimiterFactory.resetAll();
    vi.spyOn(console, "warn").mockImplementation(() => {});
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    DomainLimiterFactory.resetAll();
  });

  it("fetches a cross-site resource cookieless", async () => {
    const fetchMock = stubFetch((url) =>
      url.includes("/robots.txt")
        ? new Response(ROBOTS_OK)
        : new Response("DATA", { status: 200 }),
    );
    const outcome = enqueue(
      createQueue(),
      "https://mail.other.test/inbox.png",
      "https://evil.test/page.html",
    );
    await vi.advanceTimersByTimeAsync(50);
    expect((await outcome).ok).toBe(true);
    const calls = assetCallsOf(fetchMock);
    expect(calls).toHaveLength(1);
    expect(calls[0][1].credentials).toBe("omit");
  });

  it("defaults to cookieless when no documentUrl is supplied", async () => {
    const fetchMock = stubFetch((url) =>
      url.includes("/robots.txt")
        ? new Response(ROBOTS_OK)
        : new Response("DATA", { status: 200 }),
    );
    const outcome = enqueue(createQueue(), "https://cdn.test/a.png");
    await vi.advanceTimersByTimeAsync(50);
    expect((await outcome).ok).toBe(true);
    expect(assetCallsOf(fetchMock)[0][1].credentials).toBe("omit");
  });

  it("does not cookieless-retry a 4xx that was already cookieless", async () => {
    const fetchMock = stubFetch((url) =>
      url.includes("/robots.txt")
        ? new Response(ROBOTS_OK)
        : new Response("nope", { status: 404 }),
    );
    const outcome = enqueue(createQueue(), "https://cdn.test/a.png");
    await vi.advanceTimersByTimeAsync(50);
    const settled = await outcome;
    expect(settled.ok).toBe(false);
    expect(assetCallsOf(fetchMock)).toHaveLength(1);
  });

  it("refuses an intranet resource for a public page without fetching", async () => {
    const fetchMock = stubFetch(() => new Response("ROUTER-ADMIN"));
    const outcome = enqueue(
      createQueue(),
      "http://192.168.1.1/admin/config.png",
      "https://evil.test/page.html",
    );
    await vi.advanceTimersByTimeAsync(50);
    const settled = await outcome;
    expect(settled.ok).toBe(false);
    if (!settled.ok) {
      expect((settled.error as RequestQueueError).category).toBe("blocked");
    }
    // Not even a robots.txt probe reaches the private host.
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("refuses a file: URL without fetching", async () => {
    const fetchMock = stubFetch(() => new Response("SECRET"));
    const outcome = enqueue(
      createQueue(),
      "file:///etc/passwd",
      "https://evil.test/page.html",
    );
    await vi.advanceTimersByTimeAsync(50);
    expect((await outcome).ok).toBe(false);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("refuses a public URL that redirects into a private host", async () => {
    stubFetch((url) => {
      if (url.includes("/robots.txt")) return new Response(ROBOTS_OK);
      const res = new Response("ROUTER-ADMIN", { status: 200 });
      Object.defineProperty(res, "url", { value: "http://192.168.1.1/admin" });
      return res;
    });
    const outcome = enqueue(
      createQueue(),
      "https://redirector.test/r.png",
      "https://evil.test/page.html",
    );
    await vi.advanceTimersByTimeAsync(50);
    const settled = await outcome;
    expect(settled.ok).toBe(false);
    if (!settled.ok) {
      expect((settled.error as RequestQueueError).category).toBe("blocked");
    }
  });

  it("re-requests a credentialed response that redirected off-site cookieless", async () => {
    const fetchMock = stubFetch((url) => {
      if (url.includes("/robots.txt")) return new Response(ROBOTS_OK);
      const res = new Response("DATA", { status: 200 });
      Object.defineProperty(res, "url", {
        value: "https://cdn.other.test/a.png",
      });
      return res;
    });
    const outcome = enqueue(
      createQueue(),
      "https://site.test/a.png",
      "https://site.test/page.html",
    );
    await vi.advanceTimersByTimeAsync(50);
    expect((await outcome).ok).toBe(true);
    const calls = assetCallsOf(fetchMock);
    expect(calls).toHaveLength(2);
    expect(calls[0][1].credentials).toBe("include");
    expect(calls[0][1].redirect).toBe("follow");
    expect(calls[1][1].credentials).toBe("omit");
    expect(calls[1][1].redirect).toBe("follow");
  });

  it("caller fetchOptions cannot force credentials", async () => {
    const fetchMock = stubFetch((url) =>
      url.includes("/robots.txt")
        ? new Response(ROBOTS_OK)
        : new Response("DATA", { status: 200 }),
    );
    const queue = createQueue();
    const outcome = new Promise((resolve) => {
      void queue.enqueue({
        url: "https://third.test/a.png",
        resourceType: ResourceType.IMAGE,
        priority: RequestPriority.NORMAL,
        domain: "",
        dependencies: [],
        retryCount: 0,
        estimatedSize: 0,
        fetchOptions: { credentials: "include" },
        onComplete: resolve,
        onError: resolve,
      });
    });
    await vi.advanceTimersByTimeAsync(50);
    await outcome;
    expect(assetCallsOf(fetchMock)[0][1].credentials).toBe("omit");
  });

  it("never serves a credentialed body from the dedup cache", async () => {
    const fetchMock = stubFetch((url, init) =>
      url.includes("/robots.txt")
        ? new Response(ROBOTS_OK)
        : new Response(init.credentials === "include" ? "PRIVATE" : "PUBLIC"),
    );
    const queue = createQueue();
    const first = enqueue(
      queue,
      "https://site.test/me.png",
      "https://site.test/page.html",
    );
    await vi.advanceTimersByTimeAsync(50);
    const a = await first;
    expect(a.ok && (await a.result.response.text())).toBe("PRIVATE");

    const second = enqueue(
      queue,
      "https://site.test/me.png",
      "https://evil.test/page.html",
    );
    await vi.advanceTimersByTimeAsync(50);
    const b = await second;
    expect(b.ok && (await b.result.response.text())).toBe("PUBLIC");
    expect(assetCallsOf(fetchMock)).toHaveLength(2);
  });

  it("fetches a redirected same-site asset exactly once", async () => {
    const fetchMock = stubFetch((url, init) => {
      if (url.includes("/robots.txt")) return new Response(ROBOTS_OK);
      expect(init.redirect).toBe("follow");
      expect(init.credentials).toBe("include");
      const res = new Response("FINAL", { status: 200 });
      Object.defineProperty(res, "url", { value: "https://site.test/b.png" });
      return res;
    });
    const outcome = enqueue(
      createQueue(),
      "https://site.test/a.png",
      "https://site.test/page.html",
    );
    await vi.advanceTimersByTimeAsync(50);
    const settled = await outcome;
    expect(settled.ok).toBe(true);
    if (settled.ok) {
      expect(await settled.result.response.text()).toBe("FINAL");
    }
    expect(assetCallsOf(fetchMock)).toHaveLength(1);
  });
});

// -----------------------------------------------------------------------------
// policyFetch — shared fetch policy (design D9)
//
// An MV3 service worker cannot inspect redirect hops (redirect:"manual" is
// always opaque), so policyFetch issues ONE redirect:"follow" request and
// validates the FINAL URL, discarding a disallowed response unread.
// -----------------------------------------------------------------------------
describe("policyFetch redirects", () => {
  const withUrl = (body: string, url: string): Response => {
    const res = new Response(body, { status: 200 });
    Object.defineProperty(res, "url", { value: url });
    return res;
  };

  const callsOf = (fetchMock: ReturnType<typeof vi.fn>) =>
    fetchMock.mock.calls as Array<[string, RequestInit]>;

  it("fetches once with redirect:follow for a redirected same-site asset", async () => {
    const doc = "https://www.site.test/page.html";
    const fetchMock = vi.fn(async () =>
      withUrl("FINAL", "https://www.site.test/assets/b.png"),
    );
    vi.stubGlobal("fetch", fetchMock);

    const { response, usedCredentials } = await policyFetch(
      "https://www.site.test/a.png",
      { documentUrl: doc },
    );
    expect(await response.text()).toBe("FINAL");
    expect(usedCredentials).toBe(true);
    const calls = callsOf(fetchMock);
    expect(calls).toHaveLength(1);
    expect(calls[0][1].redirect).toBe("follow");
    expect(calls[0][1].credentials).toBe("include");
  });

  it("uses cookieless follow for a cross-site initial URL", async () => {
    const fetchMock = vi.fn(async () =>
      withUrl("FINAL", "https://cdn.other.test/final.png"),
    );
    vi.stubGlobal("fetch", fetchMock);

    const { response, usedCredentials } = await policyFetch(
      "https://redirector.test/a.png",
      { documentUrl: "https://evil.test/page.html" },
    );
    expect(await response.text()).toBe("FINAL");
    expect(usedCredentials).toBe(false);
    const calls = callsOf(fetchMock);
    expect(calls).toHaveLength(1);
    expect(calls[0][1].credentials).toBe("omit");
    expect(calls[0][1].redirect).toBe("follow");
  });

  it("drops a credentialed response that ended off-site and re-requests cookieless", async () => {
    const fetchMock = vi.fn(async () =>
      withUrl("X", "https://cdn.other.test/b.png"),
    );
    vi.stubGlobal("fetch", fetchMock);

    const { usedCredentials } = await policyFetch("https://site.test/a.png", {
      documentUrl: "https://site.test/page.html",
    });
    expect(usedCredentials).toBe(false);
    const calls = callsOf(fetchMock);
    expect(calls.map(([, i]) => i.credentials)).toEqual(["include", "omit"]);
  });

  it("retries once cookieless when a credentialed request fails at network/CORS level", async () => {
    const fetchMock = vi
      .fn()
      .mockRejectedValueOnce(new TypeError("Failed to fetch"))
      .mockResolvedValueOnce(new Response("OK", { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);

    const { usedCredentials } = await policyFetch("https://site.test/a.png", {
      documentUrl: "https://site.test/page.html",
    });
    expect(usedCredentials).toBe(false);
    expect(callsOf(fetchMock).map(([, i]) => i.credentials)).toEqual([
      "include",
      "omit",
    ]);
  });

  it("never retries an aborted request", async () => {
    const fetchMock = vi
      .fn()
      .mockRejectedValue(new DOMException("aborted", "AbortError"));
    vi.stubGlobal("fetch", fetchMock);

    await expect(
      policyFetch("https://site.test/a.png", {
        documentUrl: "https://site.test/page.html",
      }),
    ).rejects.toMatchObject({ name: "AbortError" });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("refuses a chain whose final URL is a private host and discards the response", async () => {
    const res = withUrl("ROUTER-ADMIN", "http://192.168.1.1/admin");
    const cancel = vi.spyOn(res.body as ReadableStream, "cancel");
    const fetchMock = vi.fn(async () => res);
    vi.stubGlobal("fetch", fetchMock);

    await expect(
      policyFetch("https://redirector.test/a.png", {
        documentUrl: "https://evil.test/page.html",
      }),
    ).rejects.toMatchObject({ category: "blocked" });
    // One request only (no double fetch); the response was cancelled unread.
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(cancel).toHaveBeenCalled();
  });

  it("refuses the initial URL without fetching when it violates policy", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);

    await expect(
      policyFetch("file:///etc/passwd", {
        documentUrl: "https://example.com/page",
      }),
    ).rejects.toMatchObject({ category: "blocked" });
    await expect(
      policyFetch("http://127.0.0.1:8080/x", {
        documentUrl: "https://example.com/page",
      }),
    ).rejects.toMatchObject({ category: "blocked" });
    expect(fetchMock).not.toHaveBeenCalled();
  });
});
