import { describe, it, expect } from "vitest";
import { validateRedirect } from "@/lib/auth/redirect";

describe("validateRedirect", () => {
  it("returns /app for null", () => {
    expect(validateRedirect(null)).toBe("/app");
  });

  it("returns /app for empty string", () => {
    expect(validateRedirect("")).toBe("/app");
  });

  it("accepts valid same-origin paths", () => {
    expect(validateRedirect("/app")).toBe("/app");
    expect(validateRedirect("/app/pages/123")).toBe("/app/pages/123");
    expect(validateRedirect("/search?q=test")).toBe("/search?q=test");
  });

  it("rejects protocol-relative URLs", () => {
    expect(validateRedirect("//evil.com")).toBe("/app");
  });

  it("rejects backslash bypasses", () => {
    expect(validateRedirect("/\\evil.com")).toBe("/app");
    expect(validateRedirect("/\\%5Cevil.com")).toBe("/app");
    expect(validateRedirect("/app\\/..//evil.com")).toBe("/app");
    expect(validateRedirect("/\\//evil.com")).toBe("/app");
  });

  it("rejects absolute URLs", () => {
    expect(validateRedirect("https://evil.com")).toBe("/app");
    expect(validateRedirect("http://evil.com")).toBe("/app");
  });

  it("rejects non-leading-slash paths", () => {
    expect(validateRedirect("app/pages")).toBe("/app");
  });

  it("rejects control characters and whitespace (tab/newline/CR/NUL/DEL)", () => {
    expect(validateRedirect("/\t/evil.com")).toBe("/app");
    expect(validateRedirect("/\n/evil.com")).toBe("/app");
    expect(validateRedirect("/\r/evil.com")).toBe("/app");
    expect(validateRedirect("/\u0000/evil.com")).toBe("/app");
    expect(validateRedirect("/\u007f/evil.com")).toBe("/app");
    expect(validateRedirect("/ /evil.com")).toBe("/app");
    expect(validateRedirect("\t//evil.com")).toBe("/app");
  });

  it("rejects percent-encoded bypasses", () => {
    expect(validateRedirect("/%09/evil.com")).toBe("/app");
    expect(validateRedirect("/%2F%2Fevil.com")).toBe("/app");
    expect(validateRedirect("/%2fevil.com")).toBe("/app");
    expect(validateRedirect("/%5Cevil.com")).toBe("/app");
    expect(validateRedirect("/%E0%A4%A")).toBe("/app");
  });

  it("rejects /\\/evil, //evil and scheme-only forms", () => {
    expect(validateRedirect("/\\/evil")).toBe("/app");
    expect(validateRedirect("//evil")).toBe("/app");
    expect(validateRedirect("https:evil")).toBe("/app");
    expect(validateRedirect("javascript:alert(1)")).toBe("/app");
  });

  it("keeps legitimate encoded query values", () => {
    expect(validateRedirect("/app/search?q=a%20b")).toBe("/app/search?q=a%20b");
  });
});
