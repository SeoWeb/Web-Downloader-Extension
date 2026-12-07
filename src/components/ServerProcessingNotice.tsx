import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { AlertTriangle, Server, X } from "lucide-react";
import { Button } from "./Button";
import { LEGACY_DOWNLOAD_LINKS_NOTICE_KEY } from "../background/legacy-cleanup";

/**
 * Server-processing disclosure (extension-upgrade-cloud-mode-ux D4 /
 * tasks 4.1, 4.2 + 7.4).
 *
 * The rebuilt extension ALWAYS uses the server pipeline: the page's HTML,
 * images, styles and documents are uploaded to the operator's server to
 * build the archive, and same-site asset fetches carry the user's cookies
 * for that site. Updated users never see the welcome page, so this
 * one-time in-panel modal discloses it instead (D4).
 *
 * Storage contract:
 * - `server_processing_notice_ack` holds the highest notice version the
 *   user acknowledged. The notice shows while that value is lower than
 *   `SERVER_NOTICE_VERSION` (a missing value counts as 0), so raising the
 *   constant re-surfaces an updated disclosure.
 * - While the notice is visible it must SUPPRESS the PagePocket
 *   announcement: the parent listens to `onVisibilityChange` and renders
 *   `<PagePocketAnnouncement/>` only for `"hidden"`.
 * - When `legacy_download_links_notice` (legacy-cleanup.ts, D6 / task 7.4)
 *   is set, ONE extra line is appended to this notice — or, if the notice
 *   was already acknowledged, a standalone one-time amber banner is shown
 *   instead. The flag is cleared once shown (banner) / on acknowledge
 *   (notice) in both cases.
 */

export const SERVER_NOTICE_ACK_KEY = "server_processing_notice_ack";

/** Raised when the disclosure text changes, to re-notice existing users. */
export const SERVER_NOTICE_VERSION = 1;

export const PRIVACY_POLICY_URL = "https://pagepocket.app/privacy";

/** Visibility of the notice modal, reported to the parent via callback. */
export type ServerNoticeVisibility = "pending" | "visible" | "hidden";

/**
 * Coerces a stored ack value to a comparable version number. Anything
 * missing, non-numeric or non-finite counts as "never acknowledged" (0).
 */
export function normalizeServerNoticeAck(value: unknown): number {
  if (typeof value !== "number" || !Number.isFinite(value) || value < 1) {
    return 0;
  }
  return Math.floor(value);
}

/**
 * The gate itself: the notice shows while the acknowledged version is
 * lower than the current notice `version` (D4 / task 4.4). `version`
 * defaults to SERVER_NOTICE_VERSION; the prop seam lets tests and future
 * callers pin the raised-version behavior.
 */
export function shouldShowServerNotice(
  ack: number,
  version: number = SERVER_NOTICE_VERSION,
): boolean {
  return normalizeServerNoticeAck(ack) < version;
}

/** Reads the stored ack version; unreadable storage counts as 0. */
export async function readServerNoticeAck(): Promise<number> {
  try {
    const stored = await chrome.storage.local.get([SERVER_NOTICE_ACK_KEY]);
    return normalizeServerNoticeAck(stored[SERVER_NOTICE_ACK_KEY]);
  } catch {
    return 0;
  }
}

/** Host for the disclosure text, derived from the build-time server URL. */
export function serverHostFromEnv(): string {
  const raw = (import.meta.env.VITE_SERVER_URL as string | undefined)?.trim();
  if (!raw) return "";
  try {
    return new URL(raw).host;
  } catch {
    // Not a parseable URL (dev misconfiguration) — strip scheme/path best
    // effort so the notice never renders a raw "https://..." blob.
    return raw.replace(/^[a-z][a-z0-9+.-]*:\/\//i, "").replace(/\/.*$/, "");
  }
}

async function readLegacyNoticeFlag(): Promise<boolean> {
  try {
    const stored = await chrome.storage.local.get([
      LEGACY_DOWNLOAD_LINKS_NOTICE_KEY,
    ]);
    return stored[LEGACY_DOWNLOAD_LINKS_NOTICE_KEY] === true;
  } catch {
    return false;
  }
}

async function clearLegacyNoticeFlag(): Promise<void> {
  try {
    await chrome.storage.local.remove(LEGACY_DOWNLOAD_LINKS_NOTICE_KEY);
  } catch {
    // Non-fatal: the line/banner is already on screen; a retry happens on
    // the next panel open.
  }
}

interface ServerProcessingNoticeProps {
  /**
   * Reports the modal's visibility to the parent, including the initial
   * `"pending"` read — the parent keeps the PagePocket announcement
   * suppressed for anything but `"hidden"` (D4).
   */
  onVisibilityChange?: (visibility: ServerNoticeVisibility) => void;
  /**
   * Bump (or remount with a new value) to force a re-read of the ack key —
   * the parent/test re-check seam; the ack is otherwise read once on mount.
   */
  recheckKey?: number;
  /**
   * The notice version to compare the ack against. Defaults to
   * SERVER_NOTICE_VERSION; "Got it" stores this same value.
   */
  version?: number;
}

export function ServerProcessingNotice({
  onVisibilityChange,
  recheckKey = 0,
  version = SERVER_NOTICE_VERSION,
}: ServerProcessingNoticeProps) {
  const { t } = useTranslation();
  // "pending"  → ack read in flight, nothing rendered yet;
  // "modal"    → disclosure visible (suppresses the announcement);
  // "banner"   → standalone legacy-links banner (notice already acked);
  // "done"     → nothing to show (or dismissed).
  const [phase, setPhase] = useState<"pending" | "modal" | "banner" | "done">(
    "pending",
  );
  const [showLegacyLine, setShowLegacyLine] = useState(false);

  // Report visibility to the parent. The callback lives in a ref so the
  // effect depends only on `phase` (no parent re-render loops).
  const onVisibilityChangeRef = useRef(onVisibilityChange);
  onVisibilityChangeRef.current = onVisibilityChange;
  useEffect(() => {
    onVisibilityChangeRef.current?.(
      phase === "modal"
        ? "visible"
        : phase === "pending"
          ? "pending"
          : "hidden",
    );
  }, [phase]);

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      const [ack, legacyFlag] = await Promise.all([
        readServerNoticeAck(),
        readLegacyNoticeFlag(),
      ]);
      if (cancelled) return;
      if (shouldShowServerNotice(ack, version)) {
        // (D4) Unacknowledged → the modal; the retired download-links line
        // (task 7.4) is appended, and its flag clears on "Got it".
        setShowLegacyLine(legacyFlag);
        setPhase("modal");
      } else if (legacyFlag) {
        // (Task 7.4) Notice already acknowledged → standalone one-time
        // banner instead. One-time: clear the flag as soon as it shows.
        setShowLegacyLine(true);
        setPhase("banner");
        void clearLegacyNoticeFlag();
      } else {
        setPhase("done");
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [recheckKey, version]);

  const handleAcknowledge = async () => {
    // "Got it" (D4): persist the ack at the CURRENT notice version so this
    // disclosure does not re-open, and clear the retired download-links
    // flag when its line was shown (task 7.4). A storage failure must not
    // trap the user in the modal — dismiss regardless.
    try {
      await chrome.storage.local.set({ [SERVER_NOTICE_ACK_KEY]: version });
      if (showLegacyLine) {
        await clearLegacyNoticeFlag();
      }
    } catch {
      // Storage write failed — still dismiss (the ack re-asks next open).
    }
    setPhase("done");
  };

  if (phase === "pending" || phase === "done") return null;

  if (phase === "banner") {
    // (Task 7.4) Standalone one-time banner for an already-acknowledged
    // notice — styled like the D3 amber banners (no toast pattern exists).
    return (
      <div
        className="mb-4 flex items-center gap-3 rounded-lg border border-amber-200 bg-amber-50 p-3"
        data-testid="legacy-download-links-banner"
        role="status"
      >
        <AlertTriangle className="w-5 h-5 text-amber-500 flex-shrink-0" />
        <p className="text-sm text-amber-700 flex-1">
          {t("serverNotice.legacyDownloadLinks")}
        </p>
        <button
          onClick={() => setPhase("done")}
          className="p-1.5 rounded-full text-amber-400 hover:text-amber-600 hover:bg-amber-100 transition-colors cursor-pointer flex-shrink-0"
          aria-label={t("serverNotice.dismiss")}
        >
          <X className="h-4 w-4" />
        </button>
      </div>
    );
  }

  const host = serverHostFromEnv();
  const hostLabel = host || t("serverNotice.hostFallback");

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 backdrop-blur-sm animate-fade-in p-4"
      data-testid="server-processing-notice"
      role="dialog"
      aria-modal="true"
      aria-labelledby="server-processing-notice-title"
    >
      <div className="relative w-full max-w-md bg-white rounded-2xl shadow-2xl overflow-hidden animate-scale-in">
        {/* Header */}
        <div className="bg-gradient-to-br from-slate-700 to-slate-900 px-6 pt-6 pb-6 text-white">
          <div className="flex items-center gap-2 mb-2">
            <Server className="h-5 w-5" />
            <span className="text-sm font-medium uppercase tracking-wider opacity-80">
              {t("serverNotice.kicker")}
            </span>
          </div>
          <h2
            id="server-processing-notice-title"
            className="text-lg font-bold leading-snug"
          >
            {t("serverNotice.title")}
          </h2>
        </div>

        {/* Body */}
        <div className="px-6 pt-5 pb-5 space-y-3 text-sm text-slate-600 leading-relaxed">
          <p>{t("serverNotice.bodyUpload", { host: hostLabel })}</p>
          <p>{t("serverNotice.bodyCookies")}</p>
          <p>{t("serverNotice.bodyRetention")}</p>
          <p>
            <a
              href={PRIVACY_POLICY_URL}
              target="_blank"
              rel="noreferrer"
              className="text-indigo-600 underline-offset-4 hover:underline"
            >
              {t("serverNotice.privacyLink")}
            </a>
          </p>
          {showLegacyLine && (
            <p
              className="flex items-start gap-2 rounded-lg border border-amber-200 bg-amber-50 p-3 text-amber-700"
              data-testid="server-notice-legacy-line"
            >
              <AlertTriangle className="h-4 w-4 mt-0.5 flex-shrink-0 text-amber-500" />
              <span>{t("serverNotice.legacyDownloadLinks")}</span>
            </p>
          )}
        </div>

        {/* Footer */}
        <div className="px-6 pb-6">
          <Button onClick={() => void handleAcknowledge()} className="w-full">
            {t("serverNotice.gotIt")}
          </Button>
        </div>
      </div>
    </div>
  );
}
