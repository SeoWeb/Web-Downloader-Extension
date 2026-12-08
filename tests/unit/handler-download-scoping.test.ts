/**
 * Per-download scoping of the file handlers' RequestQueue fetches
 * (correctness round).
 *
 * Before the fix the handlers never set `downloadId` on their enqueued
 * requests (a TODO), so `requestQueue.clearDownload(downloadId)` — the
 * scoped teardown concurrent downloads rely on — matched NOTHING. They also
 * ignored the download's stop signal, and linked pages never fed the
 * per-download failure tally.
 *
 * Verifies:
 * - every handler (images, js, documents, css incl. @import and url()
 *   background images) tags its requests with the downloadId and the page
 *   documentUrl;
 * - an aborted stop signal enqueues nothing and settles as failures;
 * - with the REAL RequestQueue, clearDownload(A) settles download A's
 *   queued fetches while a concurrent download B's stay queued;
 * - linked-page asset fetches feed the per-download failure tally and carry
 *   the stop signal.
 */

import { afterEach, describe, expect, it, vi } from "vitest";
import type { IStorageAdapter } from "../../src/background/storage/storage-adapter";
import type { RequestResult } from "../../src/types/queue";
import { requestQueue } from "../../src/utils/RequestQueue";
import { addImageFiles } from "../../src/background/fileHandlers/images";
import { addJsFiles } from "../../src/background/fileHandlers/js";
import { addDocumentFiles } from "../../src/background/fileHandlers/documents";
import { addCssFiles } from "../../src/background/fileHandlers/css";
import * as fileHandlers from "../../src/background/fileHandlers";
import { LinkedPageScraper } from "../../src/background/linked-page-scraper";
import { AssetRegistry } from "../../src/background/asset-registry";
import { createDownloadContext } from "../../src/background/download-state";

function storage(): IStorageAdapter {
  return {
    addFile: vi.fn(async () => {}),
    getFile: vi.fn(async () => null),
    getAllFiles: vi.fn(async () => []),
    clear: vi.fn(async () => {}),
  } as unknown as IStorageAdapter;
}

function textResult(url: string, body: string, type: string): RequestResult {
  const bytes = new TextEncoder().encode(body);
  const headers = { "content-type": type };
  return {
    requestId: "r",
    url,
    snapshot: {
      ok: true,
      status: 200,
      statusText: "OK",
      headers,
      contentType: type,
      type: "default",
      bytes,
      text: body,
    },
    type: "default",
    duration: 1,
    size: bytes.byteLength,
    fromCache: false,
    get response() {
      return new Response(bytes, { headers });
    },
  } as unknown as RequestResult;
}

const PAGE = "https://site.example.com/page.html";

afterEach(() => {
  vi.restoreAllMocks();
});

describe("handlers tag every fetch with downloadId + documentUrl", () => {
  it("images / js / documents / css (+@import, +url() images)", async () => {
    const seen: any[] = [];
    vi.spyOn(requestQueue, "enqueue").mockImplementation(async (req: any) => {
      seen.push(req);
      if (req.url.endsWith("main.css")) {
        req.onComplete(
          textResult(
            req.url,
            '@import "nested.css"; body{background:url(bg.png)}',
            "text/css",
          ),
        );
      } else if (req.url.endsWith(".css")) {
        req.onComplete(textResult(req.url, "p{}", "text/css"));
      } else {
        req.onError(new Error("404"));
      }
      return "id";
    });
    const opts = { documentUrl: PAGE };

    await addImageFiles(["a.png"], storage(), PAGE, vi.fn(), "dl-1", opts);
    await addJsFiles(["a.js"], storage(), PAGE, vi.fn(), "dl-1", opts);
    await addDocumentFiles(["a.pdf"], storage(), PAGE, vi.fn(), "dl-1", opts);
    await addCssFiles(["main.css"], storage(), PAGE, vi.fn(), "dl-1", opts);

    const urls = seen.map((r) => r.url);
    expect(urls).toEqual(
      expect.arrayContaining([
        "https://site.example.com/a.png",
        "https://site.example.com/a.js",
        "https://site.example.com/a.pdf",
        "https://site.example.com/main.css",
        "https://site.example.com/nested.css",
        "https://site.example.com/bg.png",
      ]),
    );
    for (const req of seen) {
      expect(req.downloadId).toBe("dl-1");
      // The PAGE document (not the stylesheet) scopes every fetch.
      expect(req.documentUrl).toBe(PAGE);
    }
  });

  it("an aborted stop signal enqueues nothing; resources settle as failures", async () => {
    const enqueue = vi.spyOn(requestQueue, "enqueue");
    const stop = new AbortController();
    stop.abort();
    const tally: Record<string, number> = {};

    await addImageFiles(["a.png", "b.png"], storage(), PAGE, vi.fn(), "dl-2", {
      documentUrl: PAGE,
      signal: stop.signal,
      failureTally: tally,
    });

    expect(enqueue).not.toHaveBeenCalled();
    expect(tally.images).toBe(2);
  });
});

describe("clearDownload is scoped per download (real RequestQueue)", () => {
  it("purging download A settles A's fetches while concurrent download B's stay queued", async () => {
    // Keep everything QUEUED: the scheduler never starts a request.
    requestQueue.pause();
    try {
      const tallyA: Record<string, number> = {};
      let bSettled = false;
      const a = addImageFiles(
        ["https://cdn-a.example.com/1.png", "https://cdn-a.example.com/2.png"],
        storage(),
        PAGE,
        vi.fn(),
        "download-A",
        { documentUrl: PAGE, failureTally: tallyA },
      );
      const b = addImageFiles(
        ["https://cdn-b.example.com/1.png"],
        storage(),
        PAGE,
        vi.fn(),
        "download-B",
        { documentUrl: PAGE },
      ).then(() => {
        bSettled = true;
      });

      await new Promise((r) => setTimeout(r, 10));
      requestQueue.clearDownload("download-A");
      await a;
      expect(tallyA.images).toBe(2);

      await new Promise((r) => setTimeout(r, 10));
      expect(bSettled).toBe(false);

      requestQueue.clearDownload("download-B");
      await b;
      expect(bSettled).toBe(true);
    } finally {
      requestQueue.resume();
    }
  });
});

describe("linked-page assets feed the per-download failure tally (item 3)", () => {
  it("passes the context's failureTally and stop signal to every handler", async () => {
    const calls: any[] = [];
    for (const name of [
      "addCssFiles",
      "addJsFiles",
      "addImageFiles",
      "addDocumentFiles",
    ] as const) {
      vi.spyOn(fileHandlers, name).mockImplementation(
        async (...args: any[]) => {
          calls.push(args[5]);
          // Each handler records one failure under its own category.
          const category = {
            addCssFiles: "css",
            addJsFiles: "js",
            addImageFiles: "images",
            addDocumentFiles: "documents",
          }[name] as "css" | "js" | "images" | "documents";
          args[5].failureTally[category] = 1;
          return new Map();
        },
      );
    }
    const context = createDownloadContext({
      tabUrl: PAGE,
      abortController: new AbortController(),
    });
    const scraper = new LinkedPageScraper(new AssetRegistry(), {});

    await (scraper as any).downloadAssets(
      {
        css: ["s.css"],
        js: ["s.js"],
        images: ["i.png"],
        documents: ["d.pdf"],
      },
      storage(),
      "https://site.example.com/linked.html",
      vi.fn(),
      context,
    );

    expect(calls).toHaveLength(4);
    for (const options of calls) {
      // A per-category private tally (settled exactly once into the
      // context's tally after the wait), never undefined.
      expect(options.failureTally).toBeDefined();
      expect(options.signal).toBe(context.abortController.signal);
      expect(options.documentUrl).toBe("https://site.example.com/linked.html");
    }
    expect(context.failureTally).toEqual({
      css: 1,
      js: 1,
      images: 1,
      documents: 1,
    });
  });
});
