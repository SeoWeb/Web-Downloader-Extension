/**
 * PagePocket storage-full handling (extension side):
 * pre-flight decision, fail-open, post-failure server handling per
 * cloud_error_code with/without fallback_zip, reducer/routing/watchdog
 * consistency, and i18n parity of the new keys.
 */

import { readdirSync, readFileSync } from "fs";
import { join } from "path";
import {
  decideCloudPreflight,
  classifyCloudFailureKey,
  cloudFailurePush,
  cloudFallbackPush,
  isCloudFailureTerminalKey,
  normalizeCloudErrorCode,
  type CloudErrorCode,
} from "../../src/common/cloud-failure";
import { runCloudPreflight } from "../../src/sidepanel/utils/cloudPreflight";
import {
  applyServerModeMessage,
  initialServerModeState,
} from "../../src/sidepanel/server-mode-state";
import { messageClassForPanelKey } from "../../src/sidepanel/utils/downloadRouting";
import { isPhaseSilentTerminalKey } from "../../src/sidepanel/utils/downloadWatchdog";
import { ServerDownloadHandler } from "../../src/background/server-download";
import {
  ServerClient,
  type SessionStatusResponse,
} from "../../src/background/server-client";

const GB = 1024 ** 3;

describe("decideCloudPreflight", () => {
  const base = {
    usedBytes: 100,
    storageLimitBytes: 500 * 1024 * 1024,
    pagesThisMonth: 3,
    pageLimitMonthly: 50,
  };

  it("proceeds with room left", () => {
    expect(decideCloudPreflight(base)).toEqual({ block: false });
  });

  it("blocks when storage is full (used >= max)", () => {
    expect(
      decideCloudPreflight({ ...base, usedBytes: base.storageLimitBytes }),
    ).toEqual({ block: true, reason: "storage_full" });
    expect(
      decideCloudPreflight({
        ...base,
        usedBytes: 10 * GB,
        storageLimitBytes: 10 * GB,
      }),
    ).toEqual({ block: true, reason: "storage_full" });
  });

  it("blocks when monthly pages are exhausted", () => {
    expect(decideCloudPreflight({ ...base, pagesThisMonth: 50 })).toEqual({
      block: true,
      reason: "page_quota",
    });
  });

  it("storage_full wins over page_quota", () => {
    expect(
      decideCloudPreflight({
        ...base,
        usedBytes: base.storageLimitBytes,
        pagesThisMonth: 99,
      }),
    ).toEqual({ block: true, reason: "storage_full" });
  });

  it("treats missing / non-positive limits as unknown (never blocks)", () => {
    expect(decideCloudPreflight(null)).toEqual({ block: false });
    expect(
      decideCloudPreflight({
        usedBytes: 5,
        storageLimitBytes: null,
        pagesThisMonth: null,
        pageLimitMonthly: null,
      }),
    ).toEqual({ block: false });
    expect(
      decideCloudPreflight({
        ...base,
        storageLimitBytes: 0,
        pageLimitMonthly: 0,
      }),
    ).toEqual({ block: false });
  });
});

describe("runCloudPreflight (panel, fail-open)", () => {
  it("passes through an explicit block", async () => {
    const send = vi
      .fn()
      .mockResolvedValue({ block: true, reason: "page_quota" });
    expect(await runCloudPreflight(send, 7)).toEqual({
      block: true,
      reason: "page_quota",
    });
    expect(send).toHaveBeenCalledWith("PAGEPOCKET_PREFLIGHT", { tabId: 7 });
  });

  it.each([
    ["rejection", () => Promise.reject(new Error("net"))],
    ["null reply", () => Promise.resolve(null)],
    ["garbage reply", () => Promise.resolve({ block: true, reason: "x" })],
    ["explicit proceed", () => Promise.resolve({ block: false })],
  ])("proceeds on %s", async (_n, impl) => {
    expect(await runCloudPreflight(vi.fn(impl), 1)).toEqual({ block: false });
  });
});

describe("cloud failure keys / reducer / routing / watchdog", () => {
  const codes: CloudErrorCode[] = [
    "storage_full",
    "page_quota",
    "upload_failed",
  ];

  it("terminal pushes move the phase out of armed states and carry the notice", () => {
    for (const code of codes) {
      const { key, options } = cloudFailurePush(code, "boom");
      const next = applyServerModeMessage(
        { ...initialServerModeState, phase: "assembling" },
        key,
        options,
      );
      expect(next.phase, key).toBe("failed");
      expect(next.cloudNotice).toEqual({
        code,
        fallback: false,
        error: "boom",
      });
      expect(isCloudFailureTerminalKey(key)).toBe(true);
      expect(messageClassForPanelKey(key)).toBe("terminal");
      // phase moves, so the silent-key set must NOT also list it
      expect(isPhaseSilentTerminalKey(key)).toBe(false);
    }
  });

  it("fallback pushes keep the phase and only record the notice", () => {
    for (const code of codes) {
      const { key, options } = cloudFallbackPush(code, "x");
      const next = applyServerModeMessage(
        { ...initialServerModeState, phase: "assembling" },
        key,
        options,
      );
      expect(next.phase).toBe("assembling");
      expect(next.cloudNotice).toEqual({ code, fallback: true, error: "x" });
      expect(isCloudFailureTerminalKey(key)).toBe(false);
      expect(classifyCloudFailureKey(key)).toEqual({ code, fallback: true });
    }
  });

  it("normalizes unknown codes to upload_failed", () => {
    expect(normalizeCloudErrorCode("weird")).toBe("upload_failed");
    expect(normalizeCloudErrorCode(null)).toBe("upload_failed");
    expect(normalizeCloudErrorCode("page_quota")).toBe("page_quota");
  });
});

describe("waitForDownload — cloud failure handling", () => {
  let download: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    download = vi.fn((_o: unknown, cb: (id: number) => void) => cb(42));
    (globalThis.chrome as any).downloads = { download };
    (globalThis.chrome as any).runtime = {
      ...(globalThis.chrome as any).runtime,
      lastError: undefined,
    };
  });
  afterEach(() => vi.restoreAllMocks());

  function status(over: Partial<SessionStatusResponse>): SessionStatusResponse {
    return {
      id: "s",
      status: "ready",
      url: "https://example.com/page",
      html_chunks: 1,
      resources_discovered: 1,
      resources_received: 1,
      total_size: 1,
      assembly_phase: null,
      assembly_progress_pct: 100,
      assembly_elapsed_seconds: null,
      download_url:
        "https://test-server.example.com/api/v1/sessions/s/download",
      output_type: null,
      output_size: null,
      error_message: null,
      api_version: "v1",
      cloud_status: "failed",
      ...over,
    } as SessionStatusResponse;
  }

  async function run(s: SessionStatusResponse) {
    const client = new ServerClient();
    vi.spyOn(client, "getSessionStatus").mockResolvedValue(s);
    const handler = new ServerDownloadHandler(client);
    return handler.waitForDownload("s", "https://example.com/page", false);
  }

  for (const code of ["storage_full", "page_quota", "upload_failed"] as const) {
    it(`${code} WITH fallback_zip downloads the ZIP and tags the result`, async () => {
      const r = await run(
        status({
          cloud_error: "msg",
          cloud_error_code: code,
          fallback_zip: true,
        }),
      );
      expect(download).toHaveBeenCalledTimes(1);
      expect(r.downloadId).toBe(42);
      expect(r.downloadUrl).toContain("/download");
      expect(r.cloudError).toBeUndefined();
      expect(r.cloudFallback).toEqual({ code, error: "msg" });
    });

    it(`${code} WITHOUT fallback_zip returns the specific error and downloads nothing`, async () => {
      const r = await run(
        status({
          cloud_error: "msg",
          cloud_error_code: code,
          fallback_zip: false,
          download_url: null,
        }),
      );
      expect(download).not.toHaveBeenCalled();
      expect(r.downloadUrl).toBe("");
      expect(r.cloudError).toBe("msg");
      expect(r.cloudErrorCode).toBe(code);
      expect(r.cloudFallback).toBeUndefined();
    });
  }

  it("fallback_zip=true but no URL degrades to the plain error", async () => {
    const r = await run(
      status({ cloud_error: "m", fallback_zip: true, download_url: null }),
    );
    expect(r.cloudError).toBe("m");
    expect(r.cloudErrorCode).toBe("upload_failed");
  });

  it("older server (no code) maps to upload_failed", async () => {
    const r = await run(status({ cloud_error: "old", download_url: null }));
    expect(r.cloudErrorCode).toBe("upload_failed");
  });
});

describe("i18n parity for storage-full keys", () => {
  const dir = join(__dirname, "..", "..", "src", "i18n", "locales");
  const KEYS = [
    "pagepocketStorageFull",
    "pagepocketPageQuota",
    "pagepocketUploadError",
    "pagepocketFallbackStorageFull",
    "pagepocketFallbackPageQuota",
    "pagepocketFallbackUploadFailed",
    "pagepocketManageStorage",
    "pagepocketDownloadZipInstead",
    "pagepocketCannotSaveTitle",
  ];
  const load = (f: string) =>
    JSON.parse(readFileSync(join(dir, f), "utf-8")).translation.status;
  const en = load("en.json");

  it("every locale defines all keys, translated, with {{error}} preserved", () => {
    const files = readdirSync(dir).filter((f) => f.endsWith(".json"));
    expect(files.length).toBe(45);
    for (const f of files) {
      const st = load(f);
      for (const k of KEYS) {
        expect(typeof st[k], `${f}:${k}`).toBe("string");
        expect(st[k].length, `${f}:${k}`).toBeGreaterThan(0);
        if (f !== "en.json") expect(st[k], `${f}:${k}`).not.toBe(en[k]);
        expect(st[k].includes("{{error}}"), `${f}:${k}`).toBe(
          k === "pagepocketUploadError",
        );
      }
    }
  });
});
