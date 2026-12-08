import { describe, it, expect } from "vitest";
import { consumeNoticeCookie, NOTICE_PASSWORD_LOGIN_REMOVED } from "./notice";

describe("consumeNoticeCookie", () => {
  it("returns the value once and deletes the cookie", () => {
    const doc = {
      cookie: `a=b; pp_notice=${NOTICE_PASSWORD_LOGIN_REMOVED}; c=d`,
    };
    expect(consumeNoticeCookie(doc)).toBe(NOTICE_PASSWORD_LOGIN_REMOVED);
    expect(doc.cookie).toContain("Max-Age=0");
  });

  it("returns null when absent", () => {
    expect(consumeNoticeCookie({ cookie: "a=b" })).toBeNull();
  });
});
