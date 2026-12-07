import { useCallback, useEffect, useState } from "react";
import { messageActions } from "../../common/message";
import { sendMessageToBackground } from "../../client/message";

/**
 * Server service health, probed once on panel open (extension-upgrade-
 * cloud-mode-ux D3 / task 3.3).
 *
 * The probe is ADVISORY: an unreachable server keeps the download form
 * usable (the download itself will surface the D2 Retry-only error state
 * if it fails), while an UNCONFIGURED client (no VITE_SERVER_URL — dev/test
 * builds only; production builds refuse to build without one) replaces the
 * form with a "not configured" state.
 *
 * State shape:
 * - `configured === null`  → the opening probe is still in flight; render
 *   the normal form (never block on the probe).
 * - `configured === false` → the background reports no server URL; the
 *   panel renders the not-configured state with Download unavailable.
 * - `unreachable === true` → the probe ran but failed (network error); the
 *   panel shows a non-blocking banner with a Retry button.
 */
export interface ServerHealthStatus {
  /** null = the opening probe is still in flight. */
  configured: boolean | null;
  /** True when the probe ran but the server could not be reached. */
  unreachable: boolean;
  /** Re-run the health check (the banner's Retry button). */
  recheck: () => Promise<void>;
}

export function useServerHealth(): ServerHealthStatus {
  const [configured, setConfigured] = useState<boolean | null>(null);
  const [unreachable, setUnreachable] = useState(false);

  const runCheck = useCallback(async () => {
    try {
      const reply = await sendMessageToBackground(
        messageActions.SERVER_HEALTH_CHECK,
        {},
      );
      // (D3) The reply carries `configured` even on failure, so an
      // unconfigured client is distinguishable from an unreachable server.
      if (reply?.configured === false) {
        setConfigured(false);
        setUnreachable(false);
        return;
      }
      setConfigured(true);
      setUnreachable(reply?.success !== true);
    } catch {
      // A thrown messaging error is a failed probe — advisory only.
      setConfigured(true);
      setUnreachable(true);
    }
  }, []);

  useEffect(() => {
    void runCheck();
  }, [runCheck]);

  return { configured, unreachable, recheck: runCheck };
}
