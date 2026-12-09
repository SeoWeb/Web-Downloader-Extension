import { describe, expect, it } from "vitest";
import {
  ERROR_CODE_KEYS,
  classifyDownloadInterrupt,
  classifyError,
  localizeError,
  localizeMessage,
} from "../../src/common/error-codes";

const t = (key: string) => key;

describe("classifyError", () => {
  it.each([
    ["createSession: 429 — session_limit_exceeded", "sessionLimit"],
    ["createSession: 400 — url_not_allowed", "urlNotAllowed"],
    ["No active server session", "noActiveSession"],
    ["session exceeds 256 MB cloud limit: 300.0 MB", "cloudSizeLimit"],
    [
      "session exceeds cloud asset limit: 300 assets (max 200)",
      "cloudAssetLimit",
    ],
    ["Cloud upload failed (UNAVAILABLE)", "cloudUploadFailed"],
    ["Archive service not configured", "cloudNotConfigured"],
    ["another push for this session is already in flight", "cloudPushInFlight"],
    ["NETWORK_FAILED", "downloadNetworkFailed"],
    ["FILE_NO_SPACE", "downloadNoSpace"],
    ["something unrelated and English", "unknown"],
  ])("%s -> %s", (text, code) => {
    expect(classifyError(text)).toBe(code);
  });

  it("uses HTTP status and the auth error name", () => {
    expect(
      classifyError({
        name: "PagePocketAuthError",
        statusCode: 401,
        message: "login: bad",
      }),
    ).toBe("invalidCredentials");
    expect(classifyError({ statusCode: 429, message: "x" })).toBe(
      "rateLimited",
    );
    expect(classifyError({ statusCode: 413, message: "x" })).toBe(
      "sessionFull",
    );
  });

  it("maps Chrome interrupt reasons", () => {
    expect(classifyDownloadInterrupt("FILE_FAILED")).toBe("downloadFileFailed");
    expect(classifyDownloadInterrupt("FILE_VIRUS_INFECTED")).toBe(
      "downloadBlocked",
    );
    expect(classifyDownloadInterrupt(undefined)).toBe("downloadInterrupted");
  });
});

describe("localize", () => {
  it("never returns raw English; unknown -> errors.unknown", () => {
    expect(localizeError(t, "boom: internal detail")).toBe("errors.unknown");
    expect(localizeError(t, "x", "noActiveSession")).toBe(
      ERROR_CODE_KEYS.noActiveSession,
    );
    expect(localizeError(t, "x", "not-a-code")).toBe("errors.unknown");
  });

  it("localizeMessage resolves options.error and drops errorCode", () => {
    expect(
      localizeMessage(t, {
        key: "status.failedWithError",
        options: { error: "raw", errorCode: "timeout" },
      }),
    ).toEqual({
      key: "status.failedWithError",
      options: { error: "errors.timeout" },
    });
    const plain = { key: "status.connected" };
    expect(localizeMessage(t, plain)).toBe(plain);
  });
});
