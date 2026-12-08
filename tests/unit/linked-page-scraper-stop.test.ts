/**
 * Linked-page asset-wait bounds (extension-auth-and-queue-reliability,
 * tasks 4.4 / 8.13 — download-lifecycle-reliability spec).
 *
 * The linked-page scraper used to await its four asset-category handlers
 * SEQUENTIALLY and UNGUARDED: a handler whose promises never settle (a
 * stalled request queue, an unforeseen defect) held the whole crawl
 * hostage, and a user Stop had to wait on the same dangling promises.
 *
 * Now all gated categories run concurrently behind ONE bounded wait
 * (allSettledWithBound — 30 s per remaining resource, capped at 30 min,
 * the same calculus as download-core's main-page category wait):
 *
 * - (task 8.13) Stop during image retry backoff: the RequestQueue settles
 *   the download's retry-pending requests as cancelled (clearDownload, wired
 *   to the download's abort signal exactly like download-core's stop
 *   listener), the image wait resolves PROMPTLY (never waiting out the
 *   per-resource timeout or the safety bound), and the dropped assets are
 *   recorded as failed via the per-download failure tally.
 *
 * - "Linked-page asset wait has a safety bound": a never-settling image
 *   handler releases at the bound, its remaining assets are recorded as
 *   failed, and the crawl continues with the categories that did settle.
 *
 * Seam notes (mirrors handler-download-scoping.test.ts): the REAL handlers
 * and REAL RequestQueue singleton are driven with a stubbed global fetch
 * (503 → queue-level detached retry backoff); downloadAssets is invoked
 * directly (private, same as the scoping test) so no tab navigation mocks
 * are needed. DomainLimiterFactory.resetAll() clears per-domain robots.txt
 * probes between tests.
 */

import { afterEach, describe, expect, it, vi } from "vitest";
import type { IStorageAdapter } from "../../src/background/storage/storage-adapter";
import { requestQueue } from "../../src/utils/RequestQueue";
import { DomainLimiterFactory } from "../../src/utils/DomainLimiter";
import * as fileHandlers from "../../src/background/fileHandlers";
import { LinkedPageScraper } from "../../src/background/linked-page-scraper";
import { AssetRegistry } from "../../src/background/asset-registry";
import { createDownloadContext } from "../../src/background/download-state";

const ROBOTS_OK = "User-agent: *\nAllow: /\n";

const PAGE = "https://linked.example.com/page.html";

function storage(): IStorageAdapter {
  return {
    addFile: vi.fn(async () => {}),
    getFile: vi.fn(async () => null),
    getAllFiles: vi.fn(async () => []),
    clear: vi.fn(async () => {}),
  } as unknown as IStorageAdapter;
}

/** Non-robots fetch calls (robots.txt probes are per-domain background noise). */
function assetCallsOf(fetchMock: ReturnType<typeof vi.fn>): string[] {
  return fetchMock.mock.calls
    .map((call: unknown[]) => String(call[0]))
    .filter((url) => !url.includes("/robots.txt"));
}

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  DomainLimiterFactory.resetAll();
  // The queue singleton is per-test-file; drain whatever a test left behind.
  requestQueue.clear();
});

describe("linked-page asset waits (tasks 4.4 / 8.13)", () => {
  it("stop during image retry backoff resolves the asset wait promptly (8.13)", async () => {
    const IMAGES = 6;
    const imageUrls = Array.from(
      { length: IMAGES },
      (_, i) => `${PAGE}/img-${i}.png`,
    );

    // Every asset request 503s: failRequest → shouldRetryRequest (5xx) →
    // detached retry backoff timer (1 s, then 2 s, then 4 s). The requests
    // sit in retryTimers when Stop fires — exactly the defect scenario.
    const fetchMock = vi.fn(async (url: string | URL | Request) => {
      const target = String(url);
      if (target.includes("/robots.txt")) {
        return new Response(ROBOTS_OK, { status: 200 });
      }
      return new Response("Service Unavailable", { status: 503 });
    });
    vi.stubGlobal("fetch", fetchMock);

    const stopController = new AbortController();
    const context = createDownloadContext({
      tabId: 1,
      tabUrl: PAGE,
      abortController: stopController,
    });
    // Real stop wiring — download-core registers this exact listener shape
    // on the download's abort controller (upload queue + scoped queue purge):
    stopController.signal.addEventListener(
      "abort",
      () => requestQueue.clearDownload(context.downloadId),
      { once: true },
    );

    const scraper = new LinkedPageScraper(new AssetRegistry(), {
      maxPages: 1,
      delayBetweenPages: 0,
      pageTimeout: 5000,
      serverSessionId: "sess-stop",
      downloadImages: true,
      downloadAssets: true,
      downloadDocuments: true,
    });

    const assetWait = (scraper as any).downloadAssets(
      { css: [], js: [], images: imageUrls, documents: [] },
      storage(),
      PAGE,
      vi.fn(),
      context,
    );

    // All six images attempted once (503 → retry backoff).
    await vi.waitFor(() => {
      expect(assetCallsOf(fetchMock)).toHaveLength(IMAGES);
    });
    // Let failRequest → retryRequest schedule the detached backoff timers.
    await new Promise((resolve) => setTimeout(resolve, 50));

    const t0 = Date.now();
    // User pressed Stop → the abort listener purges the download's
    // retry-pending/queued/in-flight requests, settling each as cancelled.
    stopController.abort();
    const filenameMap = await assetWait;
    const elapsedMs = Date.now() - t0;

    // The wait resolved PROMPTLY — well within one retry-backoff cycle
    // (1 s), the 30 s per-resource timeout, and the 6 × 30 s = 180 s
    // safety bound. (Discriminators: without the queue's cancel-settlement
    // the requests only settle after exhausting retries ≈ 1 + 2 + 4 s, and
    // the spec forbids waiting the bound out when every request has been
    // settled as cancelled.)
    expect(elapsedMs).toBeLessThan(2_000);

    // Nothing downloaded, and every dropped image is accounted for in the
    // per-download tally the scrape-complete signal reports (cancelled
    // fetches are failures — "successful-enqueue counts alone look clean").
    expect(filenameMap.size).toBe(0);
    expect(context.failureTally.images).toBe(IMAGES);
  });

  it("a never-settling image handler releases at the safety bound and the crawl continues", async () => {
    vi.useFakeTimers();

    // Images stall forever (the unforeseen-defect net); css/js settle
    // normally. Documents: none queued.
    const never = new Promise<Map<string, string>>(() => {});
    vi.spyOn(fileHandlers, "addImageFiles").mockReturnValue(never);
    vi.spyOn(fileHandlers, "addCssFiles").mockResolvedValue(
      new Map([["style.css", "styles/style.css"]]),
    );
    vi.spyOn(fileHandlers, "addJsFiles").mockResolvedValue(
      new Map([["app.js", "scripts/app.js"]]),
    );

    const context = createDownloadContext({ tabUrl: PAGE });
    const scraper = new LinkedPageScraper(new AssetRegistry(), {});

    const assetWait = (scraper as any).downloadAssets(
      {
        css: ["style.css"],
        js: ["app.js"],
        images: ["a.png", "b.png"],
        documents: [],
      },
      storage(),
      PAGE,
      vi.fn(),
      context,
    );

    // Bound = 4 remaining assets × 30 s = 120 s (under the 30 min cap).
    await vi.advanceTimersByTimeAsync(120_000);
    const filenameMap = await assetWait;

    // The stalled category's remaining assets are recorded as failed…
    expect(context.failureTally.images).toBe(2);
    // …and the crawl proceeds with the categories that DID settle.
    expect(filenameMap.get("style.css")).toBe("styles/style.css");
    expect(filenameMap.get("app.js")).toBe("scripts/app.js");
    expect(filenameMap.has("a.png")).toBe(false);
    expect(filenameMap.has("b.png")).toBe(false);
  });

  it("categories run sequentially: css, then js, then images, then documents", async () => {
    const order: string[] = [];
    const gate = (name: string, ms: number) => async () => {
      order.push(`${name}:start`);
      await new Promise((r) => setTimeout(r, ms));
      order.push(`${name}:end`);
      return new Map<string, string>();
    };
    vi.spyOn(fileHandlers, "addCssFiles").mockImplementation(gate("css", 20));
    vi.spyOn(fileHandlers, "addJsFiles").mockImplementation(gate("js", 10));
    vi.spyOn(fileHandlers, "addImageFiles").mockImplementation(
      gate("images", 5),
    );
    vi.spyOn(fileHandlers, "addDocumentFiles").mockImplementation(
      gate("documents", 1),
    );

    const context = createDownloadContext({ tabUrl: PAGE });
    const scraper = new LinkedPageScraper(new AssetRegistry(), {});
    await (scraper as any).downloadAssets(
      { css: ["a.css"], js: ["a.js"], images: ["a.png"], documents: ["a.pdf"] },
      storage(),
      PAGE,
      vi.fn(),
      context,
    );

    expect(order).toEqual([
      "css:start",
      "css:end",
      "js:start",
      "js:end",
      "images:start",
      "images:end",
      "documents:start",
      "documents:end",
    ]);
  });

  it("a handler that finishes after the bound released it does not double-count its failures", async () => {
    vi.useFakeTimers();

    // The images handler records its own 2 failures into the tally it is
    // given, but only AFTER the safety bound has already released the wait.
    let finishLate!: () => void;
    vi.spyOn(fileHandlers, "addImageFiles").mockImplementation(
      (_urls, _storage, _page, _send, _id, options) =>
        new Promise<Map<string, string>>((resolve) => {
          finishLate = () => {
            options!.failureTally!.images =
              (options!.failureTally!.images ?? 0) + 2;
            resolve(new Map());
          };
        }),
    );

    const context = createDownloadContext({ tabUrl: PAGE });
    const scraper = new LinkedPageScraper(new AssetRegistry(), {});
    const assetWait = (scraper as any).downloadAssets(
      { css: [], js: [], images: ["a.png", "b.png"], documents: [] },
      storage(),
      PAGE,
      vi.fn(),
      context,
    );

    await vi.advanceTimersByTimeAsync(60_000); // bound = 2 x 30 s
    await assetWait;
    expect(context.failureTally.images).toBe(2);

    finishLate();
    await vi.advanceTimersByTimeAsync(0);
    expect(context.failureTally.images).toBe(2); // settled exactly once
  });

  it("a handler that settles in time contributes its own tally once", async () => {
    vi.spyOn(fileHandlers, "addImageFiles").mockImplementation(
      async (_urls, _storage, _page, _send, _id, options) => {
        options!.failureTally!.images = 1;
        return new Map();
      },
    );
    const context = createDownloadContext({ tabUrl: PAGE });
    const scraper = new LinkedPageScraper(new AssetRegistry(), {});
    await (scraper as any).downloadAssets(
      { css: [], js: [], images: ["a.png", "b.png"], documents: [] },
      storage(),
      PAGE,
      vi.fn(),
      context,
    );
    expect(context.failureTally.images).toBe(1);
  });
});
