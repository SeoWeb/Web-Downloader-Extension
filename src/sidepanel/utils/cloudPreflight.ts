/**
 * Panel side of the PagePocket storage pre-flight. Asks the background (the
 * single token-refresh owner, which fetches the gateway storage snapshot)
 * whether a cloud-targeted download may start. FAIL-OPEN: anything other than
 * an explicit `{block: true, reason}` answer lets the download proceed.
 */

import type { PreflightDecision } from "../../common/cloud-failure";

export type PreflightSender = (
  action: "PAGEPOCKET_PREFLIGHT",
  data: { tabId?: number },
) => Promise<unknown>;

export async function runCloudPreflight(
  send: PreflightSender,
  tabId: number | undefined,
): Promise<PreflightDecision> {
  try {
    const res = (await send("PAGEPOCKET_PREFLIGHT", { tabId })) as {
      block?: unknown;
      reason?: unknown;
    } | null;
    if (
      res?.block === true &&
      (res.reason === "storage_full" || res.reason === "page_quota")
    ) {
      return { block: true, reason: res.reason };
    }
  } catch {
    // fall through — fail-open
  }
  return { block: false };
}
