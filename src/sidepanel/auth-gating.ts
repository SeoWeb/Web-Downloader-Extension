/**
 * Auth-form gating and auth-resolution deadline
 * (extension-upgrade-cloud-mode-ux D1 / tasks 1.1 + 1.5).
 *
 * The sign-in form must never lock the user out of the download form:
 * - it only appears when the sign-in state is a KNOWN `false` (never while
 *   the initial auth check is still unresolved, and never while PagePocket
 *   itself is unreachable);
 * - a click on Download while the state is still unknown awaits the
 *   in-flight auth init for a bounded UI deadline (5 s) before proceeding
 *   without cloud saving.
 */

export interface AuthGatingInput {
  cloudStorageEnabled: boolean;
  /** `undefined` while the initial auth check has not finished. */
  isAuthenticated: boolean | undefined;
  isScraping: boolean;
  /** True when auth init failed with a transient (network/timeout/429/5xx) error. */
  authUnreachable: boolean;
}

/**
 * Strict gate for swapping the download form away for the sign-in form.
 * The unknown (`undefined`) auth state does NOT show the form — the Filter
 * renders with a "Checking sign-in…" status instead (task 1.4), and an
 * unreachable PagePocket shows a non-blocking banner with Retry.
 */
export function shouldShowAuthForm({
  cloudStorageEnabled,
  isAuthenticated,
  isScraping,
  authUnreachable,
}: AuthGatingInput): boolean {
  return (
    cloudStorageEnabled &&
    isAuthenticated === false &&
    !isScraping &&
    !authUnreachable
  );
}

/** UI deadline for awaiting the in-flight auth init on a Download press. */
export const AUTH_RESOLVE_DEADLINE_MS = 5_000;

/**
 * Await `initPromise` for at most `deadlineMs`. Resolves `true` when the
 * init settled (success OR failure — both leave a known store state)
 * within the deadline, `false` when the deadline passed or there is no
 * init to await. The timer is always cleared.
 */
export function awaitAuthResolution(
  initPromise: Promise<void> | null,
  deadlineMs: number = AUTH_RESOLVE_DEADLINE_MS,
): Promise<boolean> {
  if (!initPromise) return Promise.resolve(false);
  let timer: ReturnType<typeof setTimeout> | undefined;
  const deadline = new Promise<boolean>((resolve) => {
    timer = setTimeout(() => resolve(false), deadlineMs);
  });
  return Promise.race([
    // A rejected init also "resolves" the wait — the store's failure path
    // has then already decided authUnreachable / isAuthenticated.
    initPromise.then(
      () => true,
      () => true,
    ),
    deadline,
  ]).finally(() => {
    if (timer !== undefined) clearTimeout(timer);
  });
}

/** Minimal store slice `awaitAuthBeforeStart` needs. */
export interface AuthGateState {
  cloudStorageEnabled: boolean;
  isAuthenticated: boolean | undefined;
  authInitPromise: Promise<void> | null;
}

/**
 * Gate a Download press on auth resolution. With cloud ON and auth still
 * unknown, waits (at most `deadlineMs`) for the in-flight init before the
 * run is allowed to start. Returns "unresolved" when the state is STILL
 * unknown at the deadline — the caller then runs without cloud and tells the
 * user. State is re-read via `getState` after the wait (never a stale
 * closure).
 */
export async function awaitAuthBeforeStart(
  getState: () => AuthGateState,
  deadlineMs: number = AUTH_RESOLVE_DEADLINE_MS,
): Promise<"not-needed" | "resolved" | "unresolved"> {
  const before = getState();
  if (!before.cloudStorageEnabled || before.isAuthenticated !== undefined) {
    return "not-needed";
  }
  await awaitAuthResolution(before.authInitPromise, deadlineMs);
  return getState().isAuthenticated === undefined ? "unresolved" : "resolved";
}
