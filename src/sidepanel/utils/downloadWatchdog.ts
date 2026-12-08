/**
 * (Fix 3 — design D3) Dead-worker watchdog decision logic.
 *
 * Incident: download-core.ts emits a `status.uploadProgress` heartbeat every
 * 15 s during the upload wait "so the UI can detect a dead worker" — but no
 * panel code consumed it. An MV3 service worker killed mid-wait left the
 * panel frozen on the last progress frame forever.
 *
 * Contract: while the panel tracks a server-mode download whose phase is
 * `uploading` or `assembling`, a watchdog is armed. ANY message belonging to
 * the tracked download (progress push, heartbeat, assembly progress,
 * terminal) resets the timer. 45 s of silence — three missed 15 s heartbeats,
 * comfortably above the ~30 s MV3 idle kill — transitions the panel to the
 * interrupted-download state (same card as `DOWNLOAD_INTERRUPTED`).
 *
 * Pure functions — extracted so the arm/reset/timeout decisions are
 * unit-testable without React (same pattern as downloadRouting/livePolling).
 */

import type { RoutingDecision } from "./downloadRouting";
import type { ServerModeState } from "../server-mode-state";

/**
 * Silence budget before the panel declares the service worker dead:
 * 3 missed 15 s heartbeats (design D3) — tolerates two lost pushes and
 * exceeds the ~30 s MV3 idle kill, so it cannot false-positive on a single
 * dropped frame.
 */
export const WATCHDOG_TIMEOUT_MS = 45_000;

/** Inputs for the arming decision. */
export interface WatchdogArmInput {
  /** Current `serverModeState.phase` (null = idle). */
  phase: ServerModePhase;
  /** A download is tracked (live session, active poll, press-run, or resume). */
  downloadTracked: boolean;
}

/**
 * The server-mode phases the panel can be in — derived from
 * ServerModeState["phase"] so the union can never drift (the cancelled
 * terminal phase is added in archive-warning-and-replace-fixes; the
 * watchdog arm decision below keeps excluding every non-wait phase).
 */
export type ServerModePhase = ServerModeState["phase"];

/**
 * Arm decision: the watchdog exists ONLY for the server-side wait phases,
 * where the panel is otherwise a passive receiver of pushes. During
 * `scraping` the panel drives the scroll loop itself and notices silence
 * there; `ready`/`failed`/`timeout` are already terminal; a null phase is
 * idle. The watchdog never arms in those states, and not without a tracked
 * download.
 */
export function shouldArmWatchdog({
  phase,
  downloadTracked,
}: WatchdogArmInput): boolean {
  return downloadTracked && (phase === "uploading" || phase === "assembling");
}

/**
 * Reset decision: a message restarts the watchdog only when the routing
 * accepted it FOR the tracked download (progress "apply" or terminal
 * "terminal-apply"). Cross-download traffic ("ignore"/"terminal-ignore")
 * must not keep a dead worker alive.
 */
export function shouldResetWatchdog(decision: RoutingDecision): boolean {
  return (
    decision === "apply" ||
    decision === "repin" ||
    decision === "terminal-apply"
  );
}

/** Inputs for the timeout-transition guard. */
export interface WatchdogTimeoutInput {
  /** The watchdog was armed when the timer fired. */
  armed: boolean;
  /** A terminal state already resolved the tracked download. */
  terminalResolved: boolean;
}

/**
 * Timeout-transition guard: a terminal message that arrived for the tracked
 * download ALWAYS wins over a concurrently expiring watchdog — the timer
 * callback re-checks this before transitioning so an already-queued expiry
 * can never clobber a freshly resolved terminal state.
 */
export function shouldWatchdogFire({
  armed,
  terminalResolved,
}: WatchdogTimeoutInput): boolean {
  return armed && !terminalResolved;
}

// ---------------------------------------------------------------------------
// (multipage-download-fixes 5.3a / design D3) Interrupted declarations
// require liveness proof.
//
// DEFECT AT HEAD: the watchdog timeout applied the interrupted state from
// silence alone — a long silent server merge matched the silence pattern
// and produced the false "service was restarted" card.
//
// NEW CONTRACT: before declaring, the panel probes liveness
// (CHECK_DOWNLOAD_LIVE — the background's live flag AND the persisted
// heartbeat's freshness). A probe that answers live resets the watchdog
// instead of declaring; only a probe that answers dead — or fails outright
// (null, fail-safe so a genuinely dead worker can't freeze the card
// forever) — declares.
// ---------------------------------------------------------------------------

/** The liveness probe the watchdog consults before declaring. */
export interface WatchdogLivenessProbe {
  /** The background reports the session live (in-memory Set). */
  live: boolean;
  /** The persisted chrome.storage.session heartbeat is within bounds. */
  heartbeatFresh: boolean;
}

/**
 * Declare decision: interrupted ONLY when the probe proves dead — no live
 * signal AND no fresh heartbeat. A null/failed probe declares (fail-safe:
 * silence plus an unanswerable probe is the genuinely-dead pattern).
 */
export function shouldWatchdogDeclareInterrupted(
  probe: WatchdogLivenessProbe | null | undefined,
): boolean {
  if (!probe) return true;
  return !probe.live && !probe.heartbeatFresh;
}

/**
 * Pick the session ids the watchdog must probe before declaring: the pinned
 * ids first, then every id carried by recent pushes from the origin tab
 * (the background may work on a session other than the pinned one).
 */
export function collectWatchdogSessionIds(
  pinned: ReadonlyArray<string | null | undefined>,
  recentPushed: ReadonlyArray<string>,
): string[] {
  const out: string[] = [];
  for (const id of [...pinned, ...recentPushed]) {
    if (id && !out.includes(id)) out.push(id);
  }
  return out;
}

/** Combine probes: interrupted only when EVERY probed session is dead. */
export function shouldDeclareInterruptedForAll(
  probes: ReadonlyArray<WatchdogLivenessProbe | null | undefined>,
): boolean {
  if (probes.length === 0) return true;
  return probes.every((p) => shouldWatchdogDeclareInterrupted(p));
}

// ---------------------------------------------------------------------------
// Terminal pushes that leave the server-mode phase on uploading/assembling.
//
// DEFECT: a cloud-push failure ("Storage limit reached") is pushed as
// `status.pagepocketUploadError`. applyServerModeMessage has no case for it
// (phase stays "assembling"), the push never sets resolvedTerminalRef, and the
// background stops all heartbeats once the poll settles — so the still-armed
// watchdog fired 45 s later, the liveness probe answered dead, and the panel
// replaced the real error with "interrupted during server assembly because
// the extension service was restarted".
//
// These terminal keys end the run without moving the phase, so the panel must
// mark the run terminal-resolved itself (which disarms the watchdog).
// status.complete / status.cancelled / status.serverError already move the
// phase to a non-armed value and are intentionally NOT listed. The
// storage-full terminals (status.pagepocketStorageFull / PageQuota /
// UploadError) also move the phase (to "failed") in the reducer, so they are
// NOT listed either — the reducer-vs-set cross-check test enforces that.
// ---------------------------------------------------------------------------
const PHASE_SILENT_TERMINAL_KEYS: ReadonlySet<string> = new Set([
  "status.pagepocketUploadComplete",
  "status.noDownloadableContent",
  "status.cloudNotLinked",
  "status.cloudIdentityMismatch",
  "status.networkError",
  "status.memoryLimitError",
  "status.failedWithError",
]);

/** True for a terminal push that must disarm the watchdog by itself. */
export function isPhaseSilentTerminalKey(
  key: string | undefined | null,
): boolean {
  return key != null && PHASE_SILENT_TERMINAL_KEYS.has(key);
}
