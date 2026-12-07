/**
 * Fetch security policy for page-chosen resource URLs (RequestQueue):
 * - only http(s) is fetched
 * - loopback/private/link-local/CGNAT/ULA hosts and intranet names are
 *   refused unless the archived document is itself on such a host
 * - cookies only for the archived document's own origin/site; otherwise and
 *   without a documentUrl, credentials: "omit"
 * - credentialed redirects are re-requested cookieless; redirects into a
 *   private host are refused; credentialed bodies never enter the dedup cache
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  RequestQueue,
  getFetchPolicyViolation,
  isPrivateOrInternalHost,
  shouldSendCredentials,
} from "../../src/utils/RequestQueue";
import { MAX_REDIRECT_HOPS, policyFetch } from "../../src/utils/policyFetch";
import { DomainLimiterFactory } from "../../src/utils/DomainLimiter";
import {
  RequestPriority,
  RequestQueueError,
  RequestResult,
  ResourceType,
} from "../../src/types/queue";

const ROBOTS_OK = "User-agent: *\nAllow: /\n";

const hostOf = (url: string) => new URL(url).hostname;

/** A manual-mode redirect response with a READABLE Location header. */
const redirectResponse = (location: string): Response =>
  new Response(null, { status: 302, headers: { Location: location } });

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

  it("re-requests a credentialed redirect cookieless", async () => {
    const fetchMock = stubFetch((url, init) => {
      if (url.includes("/robots.txt")) return new Response(ROBOTS_OK);
      if (init.redirect === "manual") {
        return {
          type: "opaqueredirect",
          status: 0,
          ok: false,
          url: "",
          headers: new Headers(),
        } as unknown as Response;
      }
      return new Response("DATA", { status: 200 });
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
    expect(calls[0][1].redirect).toBe("manual");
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

  it("follows an allowed redirect chain end-to-end for a queued asset", async () => {
    const fetchMock = stubFetch((url, init) => {
      if (url.includes("/robots.txt")) return new Response(ROBOTS_OK);
      const u = url as string;
      if (u === "https://site.test/a.png") {
        expect(init.credentials).toBe("include");
        return redirectResponse("https://cdn.other.test/b.png");
      }
      if (u === "https://cdn.other.test/b.png") {
        expect(init.credentials).toBe("omit"); // cross-site hop: cookieless
        return new Response("FINAL", { status: 200 });
      }
      throw new Error(`unexpected fetch ${u}`);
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
    const calls = assetCallsOf(fetchMock);
    expect(calls.map(([u]) => u)).toEqual([
      "https://site.test/a.png",
      "https://cdn.other.test/b.png",
    ]);
  });

  it("refuses a redirect hop onto a private host without requesting it", async () => {
    const fetchMock = stubFetch((url) => {
      if (url.includes("/robots.txt")) return new Response(ROBOTS_OK);
      if (url === "https://public.test/r.png") {
        return redirectResponse("http://192.168.1.1/admin/config.png");
      }
      throw new Error(`unexpected fetch ${url}`);
    });
    const outcome = enqueue(
      createQueue(),
      "https://public.test/r.png",
      "https://evil.test/page.html",
    );
    await vi.advanceTimersByTimeAsync(50);
    const settled = await outcome;
    expect(settled.ok).toBe(false);
    if (!settled.ok) {
      expect((settled.error as RequestQueueError).category).toBe("blocked");
    }
    // No request ever carried the private URL — only the public asset URL
    // (and its own-host robots.txt probe) were contacted.
    const calledUrls = fetchMock.mock.calls
      .map((call) => String(call[0]))
      .filter((u) => !u.includes("/robots.txt"));
    expect(calledUrls).toEqual(["https://public.test/r.png"]);
    expect(
      fetchMock.mock.calls.some((call) =>
        String(call[0]).includes("192.168.1.1"),
      ),
    ).toBe(false);
  });
});

// -----------------------------------------------------------------------------
// policyFetch — shared fetch policy with per-hop redirect validation (design D9)
//
// 6.2 conclusion encoded here: with `redirect: "manual"` an MV3 service worker
// returns an opaqueredirect (no readable Location) even with <all_urls> host
// permissions — RequestQueue.executeRequest already branched on
// `response.type === "opaqueredirect"` before policyFetch existed. So the
// ACTIVE production path is the documented D9 fallback (cookieless
// redirect:"follow" re-request + final-URL validation), tested below alongside
// the readable-Location per-hop path that the unit environment can model
// directly with real redirect responses.
// -----------------------------------------------------------------------------
describe("policyFetch redirect hops", () => {
  /** What an MV3 service worker actually returns for redirect:"manual". */
  const opaqueRedirect = (): Response =>
    ({
      type: "opaqueredirect",
      status: 0,
      ok: false,
      url: "",
      headers: new Headers(),
    }) as unknown as Response;

  const urlsFetched = (fetchMock: ReturnType<typeof vi.fn>): string[] =>
    fetchMock.mock.calls.map((call: unknown[]) => String(call[0]));

  it("never requests a redirect hop onto a private host", async () => {
    const fetchMock = vi.fn(async (url: string | URL | Request) => {
      if (String(url) === "https://public.test/r.png") {
        return redirectResponse("http://192.168.1.1/admin/config.png");
      }
      throw new Error(`unexpected fetch ${String(url)}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    await expect(
      policyFetch("https://public.test/r.png", {
        documentUrl: "https://evil.test/page.html",
      }),
    ).rejects.toMatchObject({ category: "blocked" });

    // The violating hop was validated BEFORE being requested: the spy never
    // saw the private URL at all.
    expect(urlsFetched(fetchMock)).toEqual(["https://public.test/r.png"]);
    expect(urlsFetched(fetchMock).some((u) => u.includes("192.168.1.1"))).toBe(
      false,
    );
  });

  it("follows an allowed chain and sends cookies only on same-site hops", async () => {
    const doc = "https://www.site.test/page.html";
    const fetchMock = vi.fn(async (url: string | URL | Request) => {
      const u = String(url);
      if (u === "https://www.site.test/a.png") {
        return redirectResponse("/assets/b.png"); // relative Location
      }
      if (u === "https://www.site.test/assets/b.png") {
        return redirectResponse("https://static.site.test/c.png");
      }
      if (u === "https://static.site.test/c.png") {
        return redirectResponse("https://cdn.other.test/d.png");
      }
      if (u === "https://cdn.other.test/d.png") {
        return new Response("FINAL", { status: 200 });
      }
      throw new Error(`unexpected fetch ${u}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    const { response, usedCredentials } = await policyFetch(
      "https://www.site.test/a.png",
      { documentUrl: doc },
    );
    expect(await response.text()).toBe("FINAL");
    // The final hop was cross-site, so the delivered body is cookieless.
    expect(usedCredentials).toBe(false);

    const calls = fetchMock.mock.calls as Array<[string, RequestInit]>;
    expect(calls.map(([u]) => u)).toEqual([
      "https://www.site.test/a.png",
      "https://www.site.test/assets/b.png",
      "https://static.site.test/c.png",
      "https://cdn.other.test/d.png",
    ]);
    expect(calls[0][1].credentials).toBe("include");
    expect(calls[1][1].credentials).toBe("include");
    expect(calls[2][1].credentials).toBe("include");
    expect(calls[3][1].credentials).toBe("omit"); // cross-site hop
  });

  it("bounds redirect chains at the hop limit without further requests", async () => {
    const fetchMock = vi.fn(async (url: string | URL | Request) => {
      const n = Number(new URL(String(url)).pathname.replace(/\D/g, ""));
      return redirectResponse(`https://loop.test/hop${n + 1}`);
    });
    vi.stubGlobal("fetch", fetchMock);

    await expect(policyFetch("https://loop.test/hop1")).rejects.toMatchObject({
      category: "blocked",
    });

    // Initial request + exactly MAX_REDIRECT_HOPS followed redirects; the
    // next hop of the (infinite) loop was never requested.
    expect(urlsFetched(fetchMock)).toEqual([
      "https://loop.test/hop1",
      "https://loop.test/hop2",
      "https://loop.test/hop3",
      "https://loop.test/hop4",
      "https://loop.test/hop5",
      "https://loop.test/hop6",
    ]);
    expect(urlsFetched(fetchMock)).toHaveLength(MAX_REDIRECT_HOPS + 1);
  });

  it("D9 fallback (opaqueredirect): follows cookieless and validates the final URL", async () => {
    const fetchMock = vi.fn(
      async (url: string | URL | Request, init?: RequestInit) => {
        if ((init as RequestInit).redirect === "manual") {
          return opaqueRedirect(); // MV3 service worker behaviour
        }
        const res = new Response("FINAL", { status: 200 });
        Object.defineProperty(res, "url", {
          value: "https://cdn.other.test/final.png",
        });
        return res;
      },
    );
    vi.stubGlobal("fetch", fetchMock);

    const { response, usedCredentials } = await policyFetch(
      "https://redirector.test/a.png",
      { documentUrl: "https://evil.test/page.html" },
    );
    expect(await response.text()).toBe("FINAL");
    expect(usedCredentials).toBe(false); // the fallback chain is cookieless

    const calls = fetchMock.mock.calls as Array<[string, RequestInit]>;
    expect(calls).toHaveLength(2);
    expect(calls[0][1].redirect).toBe("manual");
    expect(calls[1][1].redirect).toBe("follow");
    // Both requests went to the (already validated) initial URL only.
    expect(calls.every(([u]) => u === "https://redirector.test/a.png")).toBe(
      true,
    );
    expect(calls.every(([, i]) => i.credentials === "omit")).toBe(true);
  });

  it("D9 fallback: a chain landing on a private host is refused and never requested", async () => {
    const fetchMock = vi.fn(
      async (url: string | URL | Request, init?: RequestInit) => {
        if ((init as RequestInit).redirect === "manual") {
          return opaqueRedirect();
        }
        const res = new Response("ROUTER-ADMIN", { status: 200 });
        Object.defineProperty(res, "url", {
          value: "http://192.168.1.1/admin",
        });
        return res;
      },
    );
    vi.stubGlobal("fetch", fetchMock);

    await expect(
      policyFetch("https://redirector.test/a.png", {
        documentUrl: "https://evil.test/page.html",
      }),
    ).rejects.toMatchObject({ category: "blocked" });

    // Even in fallback mode the extension itself never requests the private
    // hop: the spy saw only the initial URL (the browser-internal follow
    // cannot be observed or prevented — the final URL assertion refuses the
    // response unread instead).
    const called = urlsFetched(fetchMock);
    expect(called.every((u) => u === "https://redirector.test/a.png")).toBe(
      true,
    );
    expect(called.some((u) => u.includes("192.168.1.1"))).toBe(false);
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
