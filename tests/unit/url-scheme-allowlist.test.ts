/**
 * urlUtils scheme allowlist: only http(s) (or relative references that
 * resolve to http(s)) are fetchable — file:, filesystem:, chrome:, ftp: ...
 * never reach fetch.
 */

import { afterEach, describe, expect, it, vi } from "vitest";
import {
  fetchUrl,
  isFetchableResourceUrl,
  isHttpUrl,
  resolveResourceUrl,
} from "../../src/background/urlUtils";

describe("isFetchableResourceUrl", () => {
  it.each([
    "file:///etc/passwd",
    "FILE:///C:/secrets.txt",
    "filesystem:https://example.com/temporary/x",
    "chrome://settings",
    "chrome-extension://abc/x.js",
    "chrome-untrusted://x",
    "ftp://example.com/x",
    "ws://example.com/socket",
    "view-source:https://example.com",
    "data:image/png;base64,AAAA",
    "blob:https://example.com/uuid",
    "javascript:alert(1)",
    "  file:///etc/passwd",
    "fi\tle:///etc/passwd",
    "#frag",
    "",
  ])("rejects %j", (raw) => {
    expect(isFetchableResourceUrl(raw)).toBe(false);
  });

  it.each([
    "https://example.com/a.png",
    "HTTP://example.com/a.png",
    "//cdn.example.com/a.png",
    "/img/a.png",
    "img/a.png",
    "../a.png?x=1:2",
  ])("accepts %j", (raw) => {
    expect(isFetchableResourceUrl(raw)).toBe(true);
  });
});

describe("resolveResourceUrl", () => {
  it("resolves relative references against an http(s) document", () => {
    expect(resolveResourceUrl("img/a.png", "https://h.test/dir/p.html")).toBe(
      "https://h.test/dir/img/a.png",
    );
  });

  it("never resolves into a non-http(s) URL", () => {
    expect(resolveResourceUrl("a.png", "file:///home/u/page.html")).toBeNull();
    expect(
      resolveResourceUrl("file:///etc/passwd", "https://h.test/"),
    ).toBeNull();
    expect(
      resolveResourceUrl("a.png", undefined, "chrome-extension://abc/"),
    ).toBeNull();
  });

  it("keeps the legacy absolute / protocol-relative fallback", () => {
    expect(resolveResourceUrl("https://x.test/a.png")).toBe(
      "https://x.test/a.png",
    );
    expect(resolveResourceUrl("//x.test/a.png")).toBe("https://x.test/a.png");
  });
});

describe("isHttpUrl / fetchUrl", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("isHttpUrl only accepts http(s)", () => {
    expect(isHttpUrl("https://a.test/")).toBe(true);
    expect(isHttpUrl("file:///x")).toBe(false);
    expect(isHttpUrl("nonsense")).toBe(false);
  });

  it("fetchUrl refuses a file: URL without calling fetch", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    await expect(
      fetchUrl("file:///etc/passwd", "https://h.test/"),
    ).resolves.toBeNull();
    expect(fetchMock).not.toHaveBeenCalled();
  });
});
