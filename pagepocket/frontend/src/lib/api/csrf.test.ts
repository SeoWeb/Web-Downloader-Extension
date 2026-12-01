import { describe, it, expect } from "vitest";
import { isSameOriginRequest, rejectCrossSiteRequest } from "./csrf";

function req(method: string, headers: Record<string, string> = {}) {
  return {
    method,
    url: "http://internal:3000/api/session",
    headers: new Headers({ host: "app.pagepocket.app", ...headers }),
  };
}

describe("isSameOriginRequest", () => {
  it("never checks safe methods", () => {
    expect(
      isSameOriginRequest(req("GET", { origin: "https://evil.com" })),
    ).toBe(true);
    expect(isSameOriginRequest(req("HEAD"))).toBe(true);
    expect(isSameOriginRequest(req("OPTIONS"))).toBe(true);
  });

  it("accepts a matching Origin host", () => {
    expect(
      isSameOriginRequest(
        req("POST", { origin: "https://app.pagepocket.app" }),
      ),
    ).toBe(true);
  });

  it("rejects foreign, sibling-subdomain, null and malformed Origins", () => {
    for (const origin of [
      "https://evil.com",
      "https://pagepocket.app",
      "https://app.pagepocket.app.evil.com",
      "null",
      "garbage",
      "chrome-extension://abc",
    ]) {
      expect(isSameOriginRequest(req("POST", { origin }))).toBe(false);
    }
  });

  it("falls back to Sec-Fetch-Site when Origin is absent", () => {
    expect(
      isSameOriginRequest(req("DELETE", { "sec-fetch-site": "same-origin" })),
    ).toBe(true);
    expect(
      isSameOriginRequest(req("DELETE", { "sec-fetch-site": "same-site" })),
    ).toBe(false);
    expect(
      isSameOriginRequest(req("DELETE", { "sec-fetch-site": "cross-site" })),
    ).toBe(false);
    expect(
      isSameOriginRequest(req("DELETE", { "sec-fetch-site": "none" })),
    ).toBe(false);
  });

  it("falls back to the Referer origin when Origin and Sec-Fetch-Site are absent", () => {
    expect(
      isSameOriginRequest(
        req("PATCH", { referer: "https://app.pagepocket.app/app/x" }),
      ),
    ).toBe(true);
    expect(
      isSameOriginRequest(req("PATCH", { referer: "https://evil.com/" })),
    ).toBe(false);
  });

  it("rejects an unsafe request with no provenance headers at all", () => {
    expect(isSameOriginRequest(req("POST"))).toBe(false);
  });

  it("uses the request URL host when no Host header is present", () => {
    const r = {
      method: "POST",
      url: "http://localhost:3000/api/session",
      headers: new Headers({ origin: "http://localhost:3000" }),
    };
    expect(isSameOriginRequest(r)).toBe(true);
  });
});

describe("rejectCrossSiteRequest", () => {
  it("returns a 403 for cross-site and null for same-origin", async () => {
    const res = rejectCrossSiteRequest(
      req("POST", { origin: "https://evil.com" }),
    );
    expect(res?.status).toBe(403);
    expect(
      rejectCrossSiteRequest(
        req("POST", { origin: "https://app.pagepocket.app" }),
      ),
    ).toBeNull();
  });
});
