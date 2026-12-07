/**
 * Unit tests for RequestQueue fetch hardening.
 *
 * Covers OpenSpec tasks 2.1–2.5 of "stabilize-extension-downloads-and-ux":
 * - 2.1: dedup cache stores a readable snapshot; two consumers both succeed;
 *   bodies above 5MB bypass the cache and re-fetch
 * - 2.2: requestTimeout enforced via composite abort; timeouts categorized;
 *   download-cancel aborts immediately
 * - 2.3: primary fetch uses credentials "include"; one cookieless retry on 4xx
 * - 2.4 (foundation): opaque responses flagged on the result, body never read
 * - 2.5: fair scheduling across rate-limited domains; availability wait
 *   instead of a 10ms busy-spin
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { RequestQueue } from "../../src/utils/RequestQueue";
import { DomainLimiterFactory } from "../../src/utils/DomainLimiter";
import { memoryManager } from "../../src/utils/MemoryManager";
import { MemoryPressureLevel } from "../../src/utils/memoryLimits";
import {
  MAX_DEDUP_CACHE_BODY_SIZE,
  RequestPriority,
  RequestQueueError,
  RequestResult,
  ResourceType,
} from "../../src/types/queue";

const ROBOTS_OK = "User-agent: *\nAllow: /\n";

type FetchHandler = (
  url: string,
  init: RequestInit,
) => Response | Promise<Response>;

describe("RequestQueue", () => {
  let warnSpy: ReturnType<typeof vi.spyOn>;

  const stubFetch = (handler: FetchHandler) => {
    const fetchMock = vi.fn(
      async (url: string | URL | Request, init?: RequestInit) =>
        handler(String(url), (init ?? {}) as RequestInit),
    );
    vi.stubGlobal("fetch", fetchMock);
    return fetchMock;
  };

  const createQueue = (
    overrides: {
      requestTimeout?: number;
      maxRetries?: number;
      maxConcurrentRequests?: number;
    } = {},
  ): RequestQueue =>
    new RequestQueue({
      throttling: {
        requestTimeout: overrides.requestTimeout ?? 5000,
        maxRetries: overrides.maxRetries ?? 0,
        maxConcurrentRequests: overrides.maxConcurrentRequests ?? 4,
      },
    });

  const enqueueAsset = (
    queue: RequestQueue,
    url: string,
    resourceType: ResourceType = ResourceType.IMAGE,
    downloadId?: string,
    documentUrl?: string,
  ): {
    result: Promise<RequestResult>;
    failure: Promise<Error>;
    id: Promise<string>;
  } => {
    let resolveResult!: (result: RequestResult) => void;
    let resolveFailure!: (error: Error) => void;
    const result = new Promise<RequestResult>((resolve) => {
      resolveResult = resolve;
    });
    const failure = new Promise<Error>((resolve) => {
      resolveFailure = resolve;
    });

    const id = queue.enqueue({
      url,
      resourceType,
      priority: RequestPriority.NORMAL,
      domain: "",
      dependencies: [],
      retryCount: 0,
      estimatedSize: 0,
      downloadId,
      documentUrl,
      onComplete: (completed) => resolveResult(completed),
      onError: (error) => resolveFailure(error),
    });

    return { result, failure, id };
  };

  const assetCallsOf = (
    fetchMock: ReturnType<typeof vi.fn>,
  ): Array<[string, RequestInit]> =>
    fetchMock.mock.calls.filter(
      (call: unknown[]) => !String(call[0]).includes("/robots.txt"),
    );

  beforeEach(() => {
    vi.useFakeTimers();
    DomainLimiterFactory.resetAll();
    warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {});
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    DomainLimiterFactory.resetAll();
    warnSpy.mockRestore();
  });

  // -------------------------------------------------------------------------
  // Task 2.1 — consumable dedup cache
  // -------------------------------------------------------------------------

  it("serves two consumers of the same URL with independently readable bodies", async () => {
    const fetchMock = stubFetch((url) => {
      if (url.includes("/robots.txt")) {
        return new Response(ROBOTS_OK, { status: 200 });
      }
      return new Response("PNG-BYTES", {
        status: 200,
        headers: { "Content-Type": "image/png" },
      });
    });

    const queue = createQueue();
    const first = enqueueAsset(queue, "https://cdn.test/img.png");
    await first.id;
    await vi.advanceTimersByTimeAsync(50);
    const r1 = await first.result;

    // Second reference within the TTL is served from the cached snapshot.
    const second = enqueueAsset(queue, "https://cdn.test/img.png");
    await second.id;
    const r2 = await second.result;

    // Both consumers read the body independently — with the old cache
    // (sharing one Response) the second read threw "body already consumed".
    await expect(r1.response.text()).resolves.toBe("PNG-BYTES");
    await expect(r2.response.text()).resolves.toBe("PNG-BYTES");

    expect(Array.from(r1.snapshot.bytes!)).toEqual(
      Array.from(r2.snapshot.bytes!),
    );
    expect(r1.snapshot.contentType).toBe("image/png");
    expect(r1.response.headers.get("Content-Type")).toBe("image/png");
    expect(typeof r1.type).toBe("string");

    // Exactly one network fetch for the asset (robots.txt excluded).
    expect(assetCallsOf(fetchMock)).toHaveLength(1);
  });

  it("bypasses the dedup cache and re-fetches bodies above 5MB", async () => {
    const big = new Uint8Array(MAX_DEDUP_CACHE_BODY_SIZE + 1);
    const fetchMock = stubFetch((url) => {
      if (url.includes("/robots.txt")) {
        return new Response(ROBOTS_OK, { status: 200 });
      }
      return new Response(big, {
        status: 200,
        headers: { "Content-Type": "application/octet-stream" },
      });
    });

    const queue = createQueue();

    const first = enqueueAsset(queue, "https://cdn.test/big.bin");
    await vi.advanceTimersByTimeAsync(100);
    const r1 = await first.result;
    expect(r1.size).toBe(big.byteLength);

    const second = enqueueAsset(queue, "https://cdn.test/big.bin");
    await second.id;
    await vi.advanceTimersByTimeAsync(100);
    const r2 = await second.result;

    // Not cached → the URL was fetched twice; both results are complete.
    expect(assetCallsOf(fetchMock)).toHaveLength(2);
    expect(r2.size).toBe(big.byteLength);
    expect(queue.getStats().completed).toBe(2);
  });

  // -------------------------------------------------------------------------
  // Task 2.2 — fetch timeout enforcement
  // -------------------------------------------------------------------------

  const hungFetchHandler: FetchHandler = (url, init) => {
    if (url.includes("/robots.txt")) {
      return new Response(ROBOTS_OK, { status: 200 });
    }
    return new Promise<Response>((_resolve, reject) => {
      const signal = init.signal as AbortSignal;
      if (signal.aborted) {
        reject(signal.reason ?? new DOMException("Aborted", "AbortError"));
        return;
      }
      signal.addEventListener(
        "abort",
        () =>
          reject(signal.reason ?? new DOMException("Aborted", "AbortError")),
        { once: true },
      );
    });
  };

  it("aborts a hung fetch after requestTimeout and releases the queue slot", async () => {
    stubFetch(hungFetchHandler);
    const releaseSpy = vi.spyOn(memoryManager, "releaseResource");

    const queue = createQueue({ requestTimeout: 1000 });
    const { result, failure, id } = enqueueAsset(
      queue,
      "https://hung.test/a.png",
    );
    const requestId = await id;

    await vi.advanceTimersByTimeAsync(50);
    expect(queue.getActiveRequests()).toHaveLength(1);

    await vi.advanceTimersByTimeAsync(1000);

    const error = await failure;
    expect(error).toBeInstanceOf(RequestQueueError);
    expect((error as RequestQueueError).category).toBe("timeout");
    expect(error.message).toContain("timed out");

    // Slot released, failure recorded, allocation released in `finally`.
    expect(queue.getActiveRequests()).toHaveLength(0);
    expect(queue.getStats().failed).toBe(1);
    expect(releaseSpy).toHaveBeenCalledWith(requestId);

    // No phantom retry after the failure (maxRetries: 0).
    await vi.advanceTimersByTimeAsync(5000);
    expect(queue.getStats().failed).toBe(1);
  });

  it("aborts immediately on download cancel, independent of the timeout", async () => {
    stubFetch(hungFetchHandler);

    const queue = createQueue({ requestTimeout: 10_000 });
    const { failure, id } = enqueueAsset(queue, "https://hung.test/b.png");
    const requestId = await id;

    await vi.advanceTimersByTimeAsync(50);
    expect(queue.getActiveRequests()).toHaveLength(1);

    expect(queue.cancelRequest(requestId)).toBe(true);

    // Settles via the abort signal — without advancing to the 10s timeout.
    const error = await failure;
    expect(error).toBeInstanceOf(RequestQueueError);
    expect((error as RequestQueueError).category).toBe("cancelled");
    expect(queue.getActiveRequests()).toHaveLength(0);

    // The timeout timer was cleaned up — no late second failure.
    await vi.advanceTimersByTimeAsync(15_000);
    expect(queue.getStats().failed).toBe(1);
  });

  // -------------------------------------------------------------------------
  // Task 2.3 — credentialed fetches
  // -------------------------------------------------------------------------

  it("fetches with credentials include and retries once with omit on 4xx", async () => {
    let assetCalls = 0;
    const fetchMock = stubFetch((url) => {
      if (url.includes("/robots.txt")) {
        return new Response(ROBOTS_OK, { status: 200 });
      }
      assetCalls++;
      if (assetCalls === 1) {
        return new Response("forbidden", { status: 403 });
      }
      return new Response("SECRET-ASSET", {
        status: 200,
        headers: { "Content-Type": "image/png" },
      });
    });

    const queue = createQueue();
    const { result } = enqueueAsset(
      queue,
      "https://private.test/asset.png",
      ResourceType.IMAGE,
      undefined,
      "https://private.test/page.html",
    );
    await vi.advanceTimersByTimeAsync(50);
    const completed = await result;

    await expect(completed.response.text()).resolves.toBe("SECRET-ASSET");

    const calls = assetCallsOf(fetchMock);
    expect(calls).toHaveLength(2);
    expect(calls[0][1].credentials).toBe("include");
    expect(calls[1][1].credentials).toBe("omit");
    expect(calls[0][1].method).toBe("GET");
    expect(calls[1][0]).toBe(calls[0][0]);
  });

  it("uses a single credentialed request when the first fetch succeeds", async () => {
    const fetchMock = stubFetch((url) => {
      if (url.includes("/robots.txt")) {
        return new Response(ROBOTS_OK, { status: 200 });
      }
      return new Response("DATA", { status: 200 });
    });

    const queue = createQueue();
    const { result } = enqueueAsset(
      queue,
      "https://ok.test/asset.png",
      ResourceType.IMAGE,
      undefined,
      "https://ok.test/page.html",
    );
    await vi.advanceTimersByTimeAsync(50);
    await result;

    const calls = assetCallsOf(fetchMock);
    expect(calls).toHaveLength(1);
    expect(calls[0][1].credentials).toBe("include");
  });

  it("does not cookieless-retry non-4xx failures", async () => {
    const fetchMock = stubFetch((url) => {
      if (url.includes("/robots.txt")) {
        return new Response(ROBOTS_OK, { status: 200 });
      }
      return new Response("nope", { status: 500 });
    });

    const queue = createQueue();
    // Documents get no fallback at all — isolates the cookieless-retry rule.
    const { failure } = enqueueAsset(
      queue,
      "https://broken.test/asset.pdf",
      ResourceType.DOCUMENT,
    );
    await vi.advanceTimersByTimeAsync(50);

    const error = await failure;
    expect((error as RequestQueueError).category).toBe("http");
    expect((error as RequestQueueError).status).toBe(500);
    expect(assetCallsOf(fetchMock)).toHaveLength(1);
  });

  // -------------------------------------------------------------------------
  // Task 2.4 (foundation) — opaque response flag
  // -------------------------------------------------------------------------

  it("flags opaque no-cors responses instead of reading their bodies", async () => {
    stubFetch((url, init) => {
      if (url.includes("/robots.txt")) {
        return new Response(ROBOTS_OK, { status: 200 });
      }
      if (init.mode === "no-cors") {
        // Simulated opaque response: status 0, unreadable body.
        return {
          type: "opaque",
          status: 0,
          ok: false,
          headers: new Headers(),
          arrayBuffer: async () => {
            throw new TypeError("Failed to fetch");
          },
        } as unknown as Response;
      }
      // Credentialed CORS attempt fails at the network level.
      throw new TypeError("Failed to fetch");
    });

    const queue = createQueue();
    const { result } = enqueueAsset(
      queue,
      "https://cross.test/pic.png",
      ResourceType.IMAGE,
    );
    await vi.advanceTimersByTimeAsync(50);

    const completed = await result;
    expect(completed.type).toBe("opaque");
    expect(completed.snapshot.type).toBe("opaque");
    expect(completed.snapshot.bytes).toBeNull();
    expect(completed.size).toBe(0);
  });

  it("does not attempt the no-cors fallback for text resources", async () => {
    const fetchMock = stubFetch((url) => {
      if (url.includes("/robots.txt")) {
        return new Response(ROBOTS_OK, { status: 200 });
      }
      throw new TypeError("Failed to fetch");
    });

    const queue = createQueue();
    const { failure } = enqueueAsset(
      queue,
      "https://cross.test/style.css",
      ResourceType.CSS,
    );
    await vi.advanceTimersByTimeAsync(50);

    const error = await failure;
    expect((error as RequestQueueError).category).toBe("network");
    expect(assetCallsOf(fetchMock)).toHaveLength(1);
  });

  // -------------------------------------------------------------------------
  // Task 2.5 — fair scheduling across rate-limited domains
  // -------------------------------------------------------------------------

  it("starts ready requests from other domains while the head domain is rate-limited", async () => {
    stubFetch((url) => {
      if (url.includes("/robots.txt")) {
        return new Response(ROBOTS_OK, { status: 200 });
      }
      return new Response("DATA", { status: 200 });
    });

    // Saturate the slow domain's 1 req/s budget before queueing.
    const slowLimiter = DomainLimiterFactory.getLimiter("slow.test", 1);
    slowLimiter.startRequest();

    const queue = createQueue({ maxConcurrentRequests: 4 });
    const slow = enqueueAsset(queue, "https://slow.test/a.png");
    const fast = enqueueAsset(queue, "https://fast.test/b.png");
    const slowId = await slow.id;
    await fast.id;

    await vi.advanceTimersByTimeAsync(100);

    // The fast-domain request completed while the slow domain cools down.
    const fastResult = await fast.result;
    expect(fastResult.snapshot.status).toBe(200);

    // The slow-domain request has not started yet.
    expect(queue.getQueuedRequests().map((r) => r.id)).toContain(slowId);
    expect(queue.getStats().completed).toBe(1);

    // Once the cooldown expires, the slow request starts and completes too.
    await vi.advanceTimersByTimeAsync(1200);
    const slowResult = await slow.result;
    expect(slowResult.snapshot.status).toBe(200);
    expect(queue.getQueuedRequests().map((r) => r.id)).not.toContain(slowId);
  });

  it("waits on the nearest limiter availability instead of busy-spinning", async () => {
    stubFetch((url) => {
      if (url.includes("/robots.txt")) {
        return new Response(ROBOTS_OK, { status: 200 });
      }
      return new Response("DATA", { status: 200 });
    });

    const slowLimiter = DomainLimiterFactory.getLimiter("slow.test", 1);
    slowLimiter.startRequest();

    const queue = createQueue({ maxConcurrentRequests: 4 });
    const a = enqueueAsset(queue, "https://slow.test/1.png");
    const b = enqueueAsset(queue, "https://slow.test/2.png");
    await a.id;
    await b.id;

    // Initial settle: both requests are limiter-blocked, one long wait is armed.
    await vi.advanceTimersByTimeAsync(100);

    const processSpy = vi.fn();
    const originalProcess = (
      queue as unknown as { processQueue: () => Promise<void> }
    ).processQueue.bind(queue);
    (queue as unknown as { processQueue: () => Promise<void> }).processQueue =
      () => {
        processSpy();
        return originalProcess();
      };

    const setTimeoutSpy = vi.spyOn(globalThis, "setTimeout");

    // Inside the cooldown window the queue must stay idle: no 10ms polling.
    await vi.advanceTimersByTimeAsync(800);
    expect(processSpy).not.toHaveBeenCalled();
    const tickCalls = setTimeoutSpy.mock.calls.filter(
      (call) => Number(call[1]) === 10,
    );
    expect(tickCalls).toHaveLength(0);

    // Availability fires, both requests start and complete.
    await vi.advanceTimersByTimeAsync(1500);
    await a.result;
    await b.result;
    expect(processSpy).toHaveBeenCalled();
    expect(queue.getStats().completed).toBe(2);

    setTimeoutSpy.mockRestore();
  });

  // -------------------------------------------------------------------------
  // Concurrent-downloads / D7 — per-download scoping of queue teardown
  // -------------------------------------------------------------------------

  const queuedIdsOf = (queue: RequestQueue): string[] =>
    queue.getQueuedRequests().map((r) => r.id);

  it("clearDownload purges only that download's pending and dedup-visible state", async () => {
    const fetchMock = stubFetch(() => new Response("DATA", { status: 200 }));

    const queue = createQueue();

    // Download B completes one asset — its result lands in the dedup cache.
    const cached = enqueueAsset(
      queue,
      "https://cache.test/x.png",
      ResourceType.IMAGE,
      "download-B",
    );
    await vi.advanceTimersByTimeAsync(50);
    await cached.result;
    const fetchesAfterCache = assetCallsOf(fetchMock).length;
    expect(fetchesAfterCache).toBe(1);

    // Both domains saturated → both downloads keep requests pending/deferred.
    DomainLimiterFactory.getLimiter("dl-a.test", 1).startRequest();
    DomainLimiterFactory.getLimiter("dl-b.test", 1).startRequest();

    const a = enqueueAsset(
      queue,
      "https://dl-a.test/a.png",
      ResourceType.IMAGE,
      "download-A",
    );
    const b = enqueueAsset(
      queue,
      "https://dl-b.test/b.png",
      ResourceType.IMAGE,
      "download-B",
    );
    await a.id;
    await b.id;
    await vi.advanceTimersByTimeAsync(50);

    // Simulated concurrency: A and B each hold queued state.
    expect(queuedIdsOf(queue)).toContain(await a.id);
    expect(queuedIdsOf(queue)).toContain(await b.id);

    // Download A finishes while B is still running — scoped teardown only.
    queue.clearDownload("download-A");

    // A's queued request is purged and its awaiting handler SETTLES
    // (a dropped-but-never-settled promise is what hung the peer tab in E2E).
    const aError = await a.failure;
    expect(aError).toBeInstanceOf(RequestQueueError);
    expect((aError as RequestQueueError).category).toBe("cancelled");
    expect(queuedIdsOf(queue)).not.toContain(await a.id);

    // B's pending/deferred state survived the peer teardown...
    expect(queuedIdsOf(queue)).toContain(await b.id);

    // ...and B's dedup cache entry is still served without a new fetch.
    const cachedAgain = enqueueAsset(
      queue,
      "https://cache.test/x.png",
      ResourceType.IMAGE,
      "download-B",
    );
    await cachedAgain.id;
    const r2 = await cachedAgain.result;
    await expect(r2.response.text()).resolves.toBe("DATA");
    expect(assetCallsOf(fetchMock).length).toBe(fetchesAfterCache);

    // B still completes normally once its cooldown expires.
    await vi.advanceTimersByTimeAsync(1200);
    const bResult = await b.result;
    expect(bResult.snapshot.status).toBe(200);
    expect(queuedIdsOf(queue)).not.toContain(await b.id);
  });

  it("clearDownload cancels that download's detached retry timers (no orphan fetch)", async () => {
    const fetchedUrls: string[] = [];
    stubFetch((url) => {
      if (url.includes("/robots.txt")) {
        return new Response(ROBOTS_OK, { status: 200 });
      }
      fetchedUrls.push(String(url));
      if (String(url).includes("flaky")) {
        return new Response("boom", { status: 500 });
      }
      return new Response("DATA", { status: 200 });
    });

    // Saturate B's domain so its request stays queued.
    DomainLimiterFactory.getLimiter("dl-b.test", 1).startRequest();

    const queue = createQueue({ maxRetries: 2 });
    const a = enqueueAsset(
      queue,
      "https://flaky.test/a.png",
      ResourceType.IMAGE,
      "download-A",
    );
    const b = enqueueAsset(
      queue,
      "https://dl-b.test/b.png",
      ResourceType.IMAGE,
      "download-B",
    );
    await a.id;
    await b.id;

    // First attempt fails → a detached retry is scheduled (1s backoff).
    await vi.advanceTimersByTimeAsync(100);
    expect(fetchedUrls.filter((u) => u.includes("flaky"))).toHaveLength(1);

    // Download A finishes before the retry fires.
    queue.clearDownload("download-A");

    // The retry timer was cancelled: no orphan re-fetch of A's request,
    // even after sweeping every backoff window.
    await vi.advanceTimersByTimeAsync(10_000);
    expect(fetchedUrls.filter((u) => u.includes("flaky"))).toHaveLength(1);

    // B's queued request was untouched and completes after its cooldown.
    const bResult = await b.result;
    expect(bResult.snapshot.status).toBe(200);
  });

  it("clear() (full teardown) cancels ALL pending detached retries", async () => {
    let attempts = 0;
    stubFetch((url) => {
      if (url.includes("/robots.txt")) {
        return new Response(ROBOTS_OK, { status: 200 });
      }
      attempts++;
      return new Response("boom", { status: 500 });
    });

    const queue = createQueue({ maxRetries: 2 });
    enqueueAsset(queue, "https://flaky.test/x.png");
    await vi.advanceTimersByTimeAsync(100);
    expect(attempts).toBe(1); // attempt 1 failed, retry armed at +1s

    // Last download finishes → global teardown.
    queue.clear();

    await vi.advanceTimersByTimeAsync(15_000);
    // The retry never re-enqueued after teardown.
    expect(attempts).toBe(1);
    expect(queue.getQueuedRequests()).toHaveLength(0);
  });

  it("clear() settles dropped queued requests instead of leaving them pending", async () => {
    stubFetch(() => new Response("DATA", { status: 200 }));

    // Saturate the domain so the request stays queued when cleared.
    DomainLimiterFactory.getLimiter("dl-a.test", 1).startRequest();

    const queue = createQueue();
    const a = enqueueAsset(
      queue,
      "https://dl-a.test/a.png",
      ResourceType.IMAGE,
      "download-A",
    );
    await a.id;
    await vi.advanceTimersByTimeAsync(50);
    expect(queuedIdsOf(queue)).toContain(await a.id);

    queue.clear();
    // The awaiting handler resolves — no eternal hang (the tab-A E2E hang).
    const aError = await a.failure;
    expect((aError as RequestQueueError).category).toBe("cancelled");
  });

  // -------------------------------------------------------------------------
  // Minor fix A — timeout failures are terminal (no detached retry)
  // -------------------------------------------------------------------------

  it("does not schedule a detached retry after a timeout failure", async () => {
    const fetchMock = stubFetch(hungFetchHandler);

    const queue = createQueue({ requestTimeout: 1000, maxRetries: 3 });
    const { failure } = enqueueAsset(queue, "https://hung.test/slow.png");
    await vi.advanceTimersByTimeAsync(50);

    await vi.advanceTimersByTimeAsync(1000);
    const error = await failure;
    expect(error).toBeInstanceOf(RequestQueueError);
    expect((error as RequestQueueError).category).toBe("timeout");

    // Sweep the entire backoff window: a timeout must not re-enqueue — the
    // download has already finalized with the asset failed, and a late retry
    // would be an orphan fetch whose result is never uploaded.
    await vi.advanceTimersByTimeAsync(20_000);
    expect(queue.getStats().failed).toBe(1);
    expect(queue.getQueuedRequests()).toHaveLength(0);
    expect(assetCallsOf(fetchMock)).toHaveLength(1);
  });

  // -------------------------------------------------------------------------
  // Minor fix B — definitive 4xx caps at credentialed + cookieless attempt
  // -------------------------------------------------------------------------

  it("caps a 404/410 image at 2 extension fetches (no no-cors fallback)", async () => {
    const fetchMock = stubFetch((url, init) => {
      if (url.includes("/robots.txt")) {
        return new Response(ROBOTS_OK, { status: 200 });
      }
      if (String(url).includes("410")) {
        return new Response("gone", { status: 410 });
      }
      return new Response("not found", { status: 404 });
    });

    const queue = createQueue({ maxRetries: 0 });
    const notFound = enqueueAsset(
      queue,
      "https://missing.test/img404.png",
      ResourceType.IMAGE,
      undefined,
      "https://missing.test/page.html",
    );
    const gone = enqueueAsset(
      queue,
      "https://missing.test/img410.png",
      ResourceType.IMAGE,
      undefined,
      "https://missing.test/page.html",
    );
    await vi.advanceTimersByTimeAsync(50);

    const err404 = await notFound.failure;
    expect((err404 as RequestQueueError).category).toBe("http");
    expect((err404 as RequestQueueError).status).toBe(404);

    const err410 = await gone.failure;
    expect((err410 as RequestQueueError).category).toBe("http");
    expect((err410 as RequestQueueError).status).toBe(410);

    // Exactly credentialed (include) → cookieless (omit) per URL — the third
    // extension fetch (no-cors fallback) must NOT fire on definitive 4xx.
    const calls = assetCallsOf(fetchMock);
    expect(calls).toHaveLength(4);

    const callsForUrl = (target: string) =>
      calls.filter(([u]) => String(u) === target);
    for (const target of [
      "https://missing.test/img404.png",
      "https://missing.test/img410.png",
    ]) {
      const perUrl = callsForUrl(target);
      expect(perUrl).toHaveLength(2);
      expect(perUrl[0][1].credentials).toBe("include");
      expect(perUrl[1][1].credentials).toBe("omit");
      expect(perUrl[0][1].mode).toBe("cors");
      expect(perUrl[1][1].mode).toBe("cors");
    }
    expect(
      fetchMock.mock.calls.filter(
        (c) => (c[1] as RequestInit).mode === "no-cors",
      ),
    ).toHaveLength(0);
  });

  // -------------------------------------------------------------------------
  // Task 1.5 / design D1 — the download.ts pressure-callback contract.
  // Resume must happen on ANY delivered level below CRITICAL: the manager
  // delivers only high-zone boundary levels, so the transition leaving the
  // high zone (critical → medium) delivers MEDIUM — the old resume-only-
  // on-LOW contract waited for a delivery the discipline never sends and
  // the queue stayed paused forever. The tests drive the REAL callback
  // download.ts registers on the singletons.
  // -------------------------------------------------------------------------

  describe("memory-pressure pause/resume contract (download.ts wiring)", () => {
    let deliverPressure: (level: MemoryPressureLevel) => void;
    let queueSingleton: RequestQueue;

    beforeAll(async () => {
      // download.ts registers its listeners at import time — give the module
      // graph the chrome surfaces it touches at load (setup.cjs only
      // provides chrome.storage.local).
      const chromeAny = globalThis.chrome as unknown as Record<string, any>;
      chromeAny.downloads = {
        onChanged: { addListener: () => {} },
        onErased: { addListener: () => {} },
        search: async () => [],
      };
      chromeAny.alarms = {
        onAlarm: { addListener: () => {} },
        create: () => {},
      };
      chromeAny.runtime = {
        ...(chromeAny.runtime ?? {}),
        onInstalled: { addListener: () => {} },
        onSuspend: { addListener: () => {} },
        connect: () => ({
          onMessage: { addListener: () => {} },
          postMessage: () => {},
          disconnect: () => {},
        }),
      };
      chromeAny.tabs = { onRemoved: { addListener: () => {} } };

      const [{ memoryManager }, { requestQueue }] = await Promise.all([
        import("../../src/utils/MemoryManager"),
        import("../../src/utils/RequestQueue"),
      ]);
      // Importing download.ts registers the REAL pressure callback on the
      // singleton memory manager.
      await import("../../src/background/download");

      queueSingleton = requestQueue;
      const callbacks = (
        memoryManager as unknown as {
          memoryPressureCallbacks: Array<(level: MemoryPressureLevel) => void>;
        }
      ).memoryPressureCallbacks;
      expect(callbacks.length).toBeGreaterThan(0);
      deliverPressure = callbacks[callbacks.length - 1];
    });

    beforeEach(() => {
      // The tests share the singleton queue: drop anything a previous test
      // (or a hung pre-fix delivery) left behind, including the paused flag
      // — each contract test starts from an idle, running queue.
      queueSingleton.clear();
      queueSingleton.resume();
    });

    it("resumes on a MEDIUM boundary delivery after CRITICAL (no LOW dependency)", async () => {
      const fetchMock = stubFetch((url) => {
        if (url.includes("/robots.txt")) {
          return new Response(ROBOTS_OK, { status: 200 });
        }
        return new Response("DATA", { status: 200 });
      });

      const asset = enqueueAsset(queueSingleton, "https://pressure.test/a.png");
      await asset.id;

      // CRITICAL delivery pauses processing before the request even starts.
      deliverPressure(MemoryPressureLevel.CRITICAL);
      await vi.advanceTimersByTimeAsync(200);
      expect(assetCallsOf(fetchMock)).toHaveLength(0);
      expect(queuedIdsOf(queueSingleton)).toContain(await asset.id);

      // The boundary transition leaving the high zone delivers MEDIUM —
      // under the old contract this delivery was ignored and the queued
      // request stayed pending forever (the download hang).
      deliverPressure(MemoryPressureLevel.MEDIUM);
      await vi.advanceTimersByTimeAsync(200);

      const completed = await asset.result;
      expect(completed.snapshot.status).toBe(200);
      expect(assetCallsOf(fetchMock)).toHaveLength(1);
      expect(queuedIdsOf(queueSingleton)).not.toContain(await asset.id);
    });

    it("still resumes on a LOW delivery after CRITICAL (backwards-compatible path)", async () => {
      const fetchMock = stubFetch((url) => {
        if (url.includes("/robots.txt")) {
          return new Response(ROBOTS_OK, { status: 200 });
        }
        return new Response("DATA", { status: 200 });
      });

      const asset = enqueueAsset(
        queueSingleton,
        "https://pressure-low.test/b.png",
      );
      await asset.id;

      deliverPressure(MemoryPressureLevel.CRITICAL);
      await vi.advanceTimersByTimeAsync(200);
      expect(assetCallsOf(fetchMock)).toHaveLength(0);

      deliverPressure(MemoryPressureLevel.LOW);
      await vi.advanceTimersByTimeAsync(200);

      const completed = await asset.result;
      expect(completed.snapshot.status).toBe(200);
      expect(assetCallsOf(fetchMock)).toHaveLength(1);
    });
  });

  // -------------------------------------------------------------------------
  // Queue-reliability cluster (extension-auth-and-queue-reliability, §4/§5/§8)
  // Design D5 — teardown settles retry-pending requests; D6 — body-read
  // aborts are terminal; D7 — dedup lookup is a single atomic read.
  // -------------------------------------------------------------------------

  describe("teardown settles retry-pending requests (D5)", () => {
    interface TrackedAsset {
      id: Promise<string>;
      result: Promise<RequestResult>;
      failure: Promise<Error>;
      /** onComplete + onError invocation count — must stay at exactly 1. */
      readonly settlementCount: number;
    }

    const enqueueTrackedAsset = (
      queue: RequestQueue,
      url: string,
      downloadId?: string,
    ): TrackedAsset => {
      let completions = 0;
      let failures = 0;
      let resolveResult!: (result: RequestResult) => void;
      let resolveFailure!: (error: Error) => void;
      const result = new Promise<RequestResult>((resolve) => {
        resolveResult = resolve;
      });
      const failure = new Promise<Error>((resolve) => {
        resolveFailure = resolve;
      });

      const id = queue.enqueue({
        url,
        resourceType: ResourceType.IMAGE,
        priority: RequestPriority.NORMAL,
        domain: "",
        dependencies: [],
        retryCount: 0,
        estimatedSize: 0,
        downloadId,
        onComplete: (completed) => {
          completions++;
          resolveResult(completed);
        },
        onError: (error) => {
          failures++;
          resolveFailure(error);
        },
      });

      return {
        id,
        result,
        failure,
        get settlementCount() {
          return completions + failures;
        },
      };
    };

    it("clearDownload settles each retry-pending request exactly once and leaves a peer download's retry intact", async () => {
      const failAttempts = new Map<string, number>();
      let bAttempts = 0;
      stubFetch((url) => {
        const target = String(url);
        if (target.includes("/robots.txt")) {
          return new Response(ROBOTS_OK, { status: 200 });
        }
        if (target.includes("b-retry")) {
          bAttempts++;
          return bAttempts === 1
            ? new Response("boom", { status: 503 })
            : new Response("RECOVERED", {
                status: 200,
                headers: { "Content-Type": "image/png" },
              });
        }
        if (target.includes("a-fail")) {
          failAttempts.set(target, (failAttempts.get(target) ?? 0) + 1);
          return new Response("boom", { status: 503 });
        }
        return new Response("DATA", { status: 200 });
      });

      const queue = createQueue({
        maxRetries: 2,
        maxConcurrentRequests: 4,
      });

      // 5 requests for download-A (2 failing with 503 into retry backoff,
      // 3 succeeding) plus 1 failing request for download-B.
      const aFail1 = enqueueTrackedAsset(
        queue,
        "https://a.test/a-fail-1.png",
        "download-A",
      );
      const aFail2 = enqueueTrackedAsset(
        queue,
        "https://a.test/a-fail-2.png",
        "download-A",
      );
      const aOk1 = enqueueTrackedAsset(
        queue,
        "https://a.test/a-ok-1.png",
        "download-A",
      );
      const aOk2 = enqueueTrackedAsset(
        queue,
        "https://a.test/a-ok-2.png",
        "download-A",
      );
      const aOk3 = enqueueTrackedAsset(
        queue,
        "https://a.test/a-ok-3.png",
        "download-A",
      );
      const bRetry = enqueueTrackedAsset(
        queue,
        "https://b.test/b-retry.png",
        "download-B",
      );
      await Promise.all([
        aFail1.id,
        aFail2.id,
        aOk1.id,
        aOk2.id,
        aOk3.id,
        bRetry.id,
      ]);

      // Attempt 1: aFail1/aFail2/bRetry failed 503 → detached retries armed
      // (~1s backoff); the freed slots let the remaining A requests finish.
      await vi.advanceTimersByTimeAsync(200);
      expect(failAttempts.get("https://a.test/a-fail-1.png")).toBe(1);
      expect(failAttempts.get("https://a.test/a-fail-2.png")).toBe(1);
      expect(bAttempts).toBe(1);
      expect(aFail1.settlementCount).toBe(0);
      expect(aFail2.settlementCount).toBe(0);
      expect(bRetry.settlementCount).toBe(0);
      await aOk1.result;
      await aOk2.result;
      await aOk3.result;

      // Download A finishes while aFail1/aFail2 sit in retry backoff.
      queue.clearDownload("download-A");

      // Both retry-pending A handlers settle promptly with `cancelled` —
      // without waiting for any backoff window.
      const [e1, e2] = await Promise.all([aFail1.failure, aFail2.failure]);
      expect(e1).toBeInstanceOf(RequestQueueError);
      expect((e1 as RequestQueueError).category).toBe("cancelled");
      expect(e2).toBeInstanceOf(RequestQueueError);
      expect((e2 as RequestQueueError).category).toBe("cancelled");
      expect(aFail1.settlementCount).toBe(1);
      expect(aFail2.settlementCount).toBe(1);

      // Sweeping every backoff window starts NO retry fetch for download A.
      await vi.advanceTimersByTimeAsync(30_000);
      expect(failAttempts.get("https://a.test/a-fail-1.png")).toBe(1);
      expect(failAttempts.get("https://a.test/a-fail-2.png")).toBe(1);

      // Download B's retry was untouched: it fires, re-fetches, and the
      // handler settles once with success.
      const bResult = await bRetry.result;
      expect(bResult.snapshot.status).toBe(200);
      expect(bAttempts).toBe(2);
      expect(bRetry.settlementCount).toBe(1);

      // The completed A requests were never re-settled by the teardown.
      expect(aOk1.settlementCount).toBe(1);
      expect(aOk2.settlementCount).toBe(1);
      expect(aOk3.settlementCount).toBe(1);
    });

    it("clear() settles ALL retry-pending requests across downloads exactly once", async () => {
      let attempts = 0;
      stubFetch((url) => {
        if (url.includes("/robots.txt")) {
          return new Response(ROBOTS_OK, { status: 200 });
        }
        attempts++;
        return new Response("boom", { status: 503 });
      });

      const queue = createQueue({ maxRetries: 3 });
      const a1 = enqueueTrackedAsset(
        queue,
        "https://a.test/f1.png",
        "download-A",
      );
      const a2 = enqueueTrackedAsset(
        queue,
        "https://a.test/f2.png",
        "download-A",
      );
      const b1 = enqueueTrackedAsset(
        queue,
        "https://b.test/f3.png",
        "download-B",
      );
      await Promise.all([a1.id, a2.id, b1.id]);

      // Attempt 1 fails for all three → all detached retries armed, no
      // handler settled yet.
      await vi.advanceTimersByTimeAsync(200);
      expect(attempts).toBe(3);
      expect(a1.settlementCount).toBe(0);
      expect(a2.settlementCount).toBe(0);
      expect(b1.settlementCount).toBe(0);

      // Last download finishes → global teardown.
      queue.clear();

      const [e1, e2, e3] = await Promise.all([
        a1.failure,
        a2.failure,
        b1.failure,
      ]);
      for (const error of [e1, e2, e3]) {
        expect(error).toBeInstanceOf(RequestQueueError);
        expect((error as RequestQueueError).category).toBe("cancelled");
      }
      expect(a1.settlementCount).toBe(1);
      expect(a2.settlementCount).toBe(1);
      expect(b1.settlementCount).toBe(1);

      // No retry re-fetch fires after the teardown (all timers cancelled).
      await vi.advanceTimersByTimeAsync(30_000);
      expect(attempts).toBe(3);
      expect(queue.getQueuedRequests()).toHaveLength(0);
    });

    it("cancelRequest settles a retry-pending request exactly once and cancels its retry", async () => {
      const fetchMock = stubFetch((url) => {
        if (url.includes("/robots.txt")) {
          return new Response(ROBOTS_OK, { status: 200 });
        }
        return new Response("boom", { status: 503 });
      });

      const queue = createQueue({ maxRetries: 2 });
      const asset = enqueueTrackedAsset(
        queue,
        "https://flaky.test/cancel-retry.png",
      );
      const requestId = await asset.id;

      // Attempt 1 fails → detached retry armed; handler still pending.
      await vi.advanceTimersByTimeAsync(200);
      expect(asset.settlementCount).toBe(0);

      expect(queue.cancelRequest(requestId)).toBe(true);
      const error = await asset.failure;
      expect(error).toBeInstanceOf(RequestQueueError);
      expect((error as RequestQueueError).category).toBe("cancelled");
      expect(asset.settlementCount).toBe(1);

      // The backoff timer is gone: sweeping every window adds no fetch.
      await vi.advanceTimersByTimeAsync(20_000);
      expect(assetCallsOf(fetchMock)).toHaveLength(1);
      expect(asset.settlementCount).toBe(1);
    });
  });

  // -------------------------------------------------------------------------
  // Design D6 — body-read aborts are terminal
  // -------------------------------------------------------------------------

  describe("body-read aborts are terminal (D6)", () => {
    /**
     * A 200 response whose body never arrives: `arrayBuffer()` rejects with
     * the composite signal's abort reason (AbortError on cancel, TimeoutError
     * on the request timeout), simulating an aborted body stream.
     */
    const bodyHangHandler: FetchHandler = (url, init) => {
      if (url.includes("/robots.txt")) {
        return new Response(ROBOTS_OK, { status: 200 });
      }
      const signal = init.signal as AbortSignal;
      return {
        ok: true,
        status: 200,
        statusText: "OK",
        type: "basic",
        headers: new Headers({ "Content-Type": "image/png" }),
        arrayBuffer: () =>
          new Promise<ArrayBuffer>((_resolve, reject) => {
            const rejectAbort = () =>
              reject(
                signal.reason ?? new DOMException("Aborted", "AbortError"),
              );
            if (signal.aborted) {
              rejectAbort();
              return;
            }
            signal.addEventListener("abort", rejectAbort, { once: true });
          }),
      } as unknown as Response;
    };

    it("settles a download-cancel abort during body read as cancelled with no retry", async () => {
      const fetchMock = stubFetch(bodyHangHandler);
      const queue = createQueue({ requestTimeout: 5000, maxRetries: 2 });
      let settlements = 0;
      let resolveFailure!: (error: Error) => void;
      const failure = new Promise<Error>((resolve) => {
        resolveFailure = resolve;
      });

      const requestId = await queue.enqueue({
        url: "https://body.test/hang.png",
        resourceType: ResourceType.IMAGE,
        priority: RequestPriority.NORMAL,
        domain: "",
        dependencies: [],
        retryCount: 0,
        estimatedSize: 0,
        onComplete: () => {
          settlements++;
        },
        onError: (error) => {
          settlements++;
          resolveFailure(error);
        },
      });

      await vi.advanceTimersByTimeAsync(50);
      expect(queue.getActiveRequests()).toHaveLength(1);

      // Abort the download while the body read is hanging.
      queue.cancelRequest(requestId);

      const error = await failure;
      expect(error).toBeInstanceOf(RequestQueueError);
      expect((error as RequestQueueError).category).toBe("cancelled");
      expect(settlements).toBe(1);

      // Terminal: no retry timer fires, no second fetch.
      await vi.advanceTimersByTimeAsync(20_000);
      expect(assetCallsOf(fetchMock)).toHaveLength(1);
      expect(settlements).toBe(1);
    });

    it("settles a timeout during body read as timeout with no retry", async () => {
      const fetchMock = stubFetch(bodyHangHandler);
      const queue = createQueue({ requestTimeout: 1000, maxRetries: 2 });
      let settlements = 0;
      let resolveFailure!: (error: Error) => void;
      const failure = new Promise<Error>((resolve) => {
        resolveFailure = resolve;
      });

      await queue.enqueue({
        url: "https://body.test/slow-body.png",
        resourceType: ResourceType.IMAGE,
        priority: RequestPriority.NORMAL,
        domain: "",
        dependencies: [],
        retryCount: 0,
        estimatedSize: 0,
        onComplete: () => {
          settlements++;
        },
        onError: (error) => {
          settlements++;
          resolveFailure(error);
        },
      });

      await vi.advanceTimersByTimeAsync(50);
      expect(queue.getActiveRequests()).toHaveLength(1);

      // The composite timeout fires mid-body-read.
      await vi.advanceTimersByTimeAsync(1000);
      const error = await failure;
      expect(error).toBeInstanceOf(RequestQueueError);
      expect((error as RequestQueueError).category).toBe("timeout");
      expect(error.message).toContain("timed out");
      expect(settlements).toBe(1);

      // Terminal: no retry timer fires, no second fetch.
      await vi.advanceTimersByTimeAsync(20_000);
      expect(assetCallsOf(fetchMock)).toHaveLength(1);
      expect(settlements).toBe(1);
    });
  });

  // -------------------------------------------------------------------------
  // Design D7 — dedup lookup is a single atomic read (TTL boundary)
  // -------------------------------------------------------------------------

  it("re-fetches and still settles when the dedup entry expired (TTL boundary)", async () => {
    const fetchMock = stubFetch((url) => {
      if (url.includes("/robots.txt")) {
        return new Response(ROBOTS_OK, { status: 200 });
      }
      return new Response("DATA", {
        status: 200,
        headers: { "Content-Type": "image/png" },
      });
    });

    const queue = createQueue();
    const first = enqueueAsset(queue, "https://ttl.test/img.png");
    await first.id;
    await vi.advanceTimersByTimeAsync(50);
    await first.result;
    expect(assetCallsOf(fetchMock)).toHaveLength(1);

    // Well within the TTL (age ≈ 30s of 60s): cache hit, no new fetch, the
    // handler settles synchronously through onComplete.
    await vi.advanceTimersByTimeAsync(30_000);
    const withinTtl = enqueueAsset(queue, "https://ttl.test/img.png");
    await withinTtl.id;
    const r2 = await withinTtl.result;
    expect(assetCallsOf(fetchMock)).toHaveLength(1);
    await expect(r2.response.text()).resolves.toBe("DATA");

    // Cross the TTL boundary (age ≈ 61s > 60s TTL): the single dedup read
    // misses, the request falls through to a normal enqueue, is fetched
    // fresh, and settles — never left pending.
    await vi.advanceTimersByTimeAsync(31_000);
    const afterTtl = enqueueAsset(queue, "https://ttl.test/img.png");
    await afterTtl.id;
    await vi.advanceTimersByTimeAsync(50);
    const r3 = await afterTtl.result;
    expect(assetCallsOf(fetchMock)).toHaveLength(2);
    await expect(r3.response.text()).resolves.toBe("DATA");
    expect(queue.getStats().completed).toBe(2);
  });
});
