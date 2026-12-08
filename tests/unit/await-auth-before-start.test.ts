/**
 * awaitAuthBeforeStart: a Download press with cloud ON and auth unknown
 * waits (bounded) for the auth init BEFORE the run may start.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  awaitAuthBeforeStart,
  type AuthGateState,
} from "../../src/sidepanel/auth-gating";

afterEach(() => vi.useRealTimers());

describe("awaitAuthBeforeStart", () => {
  it("does not wait when cloud is off", async () => {
    const state: AuthGateState = {
      cloudStorageEnabled: false,
      isAuthenticated: undefined,
      authInitPromise: new Promise(() => undefined),
    };
    expect(await awaitAuthBeforeStart(() => state)).toBe("not-needed");
  });

  it("does not wait when auth is already known", async () => {
    const state: AuthGateState = {
      cloudStorageEnabled: true,
      isAuthenticated: false,
      authInitPromise: new Promise(() => undefined),
    };
    expect(await awaitAuthBeforeStart(() => state)).toBe("not-needed");
  });

  it("holds the start until the init settles, then re-reads fresh state", async () => {
    let resolveInit!: () => void;
    const state: AuthGateState = {
      cloudStorageEnabled: true,
      isAuthenticated: undefined,
      authInitPromise: new Promise<void>((r) => (resolveInit = r)),
    };
    let settled = false;
    const p = awaitAuthBeforeStart(() => state).then((v) => {
      settled = true;
      return v;
    });
    await Promise.resolve();
    expect(settled).toBe(false);
    state.isAuthenticated = true;
    resolveInit();
    expect(await p).toBe("resolved");
  });

  it("gives up at the 5 s deadline and reports unresolved", async () => {
    vi.useFakeTimers();
    const state: AuthGateState = {
      cloudStorageEnabled: true,
      isAuthenticated: undefined,
      authInitPromise: new Promise(() => undefined),
    };
    const p = awaitAuthBeforeStart(() => state);
    await vi.advanceTimersByTimeAsync(4_999);
    let done = false;
    void p.then(() => (done = true));
    await Promise.resolve();
    expect(done).toBe(false);
    await vi.advanceTimersByTimeAsync(2);
    expect(await p).toBe("unresolved");
  });

  it("is unresolved when there is no init to await", async () => {
    const state: AuthGateState = {
      cloudStorageEnabled: true,
      isAuthenticated: undefined,
      authInitPromise: null,
    };
    expect(await awaitAuthBeforeStart(() => state)).toBe("unresolved");
  });
});
