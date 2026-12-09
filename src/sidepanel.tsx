import React, { useState, useCallback, useEffect, useRef } from "react";
import { createRoot } from "react-dom/client";
import "./popup.css";
import "./styles/rtl.css"; // RTL support styles
import "./i18n/config"; // Initialize i18n
import { useTranslation } from "react-i18next";
import { localizeError, localizeMessage } from "./common/error-codes";
import { MessageAction, messageActions } from "./common/message";
import { Message } from "./components/Actions";
import { MainContent } from "./sidepanel/components/MainContent";
import {
  DownloadStatus,
  InterruptData,
} from "./sidepanel/components/DownloadStatus";
import { DownloadComplete } from "./sidepanel/components/DownloadComplete";
import { useActiveTabInfo } from "./sidepanel/hooks/useActiveTabInfo"; // Added hook import
import { useMessageListener } from "./sidepanel/hooks/useMessageListener"; // Added hook import
import { useScrapingDownloader } from "./sidepanel/hooks/useScrapingDownloader"; // Added hook import

import { sendMessageToBackground } from "./client/message";
import type {
  DownloadLiveEvidence,
  DownloadLiveSnapshot,
} from "./background/download-state";
import { decideLivePollStep } from "./sidepanel/utils/livePolling";
import {
  classifyDownloadMessage,
  classifyTerminalRecord,
  messageClassForPanelKey,
  type DownloadIdentity,
} from "./sidepanel/utils/downloadRouting";
import {
  shouldArmWatchdog,
  shouldResetWatchdog,
  shouldWatchdogFire,
  collectWatchdogSessionIds,
  shouldDeclareInterruptedForAll,
  isPhaseSilentTerminalKey,
} from "./sidepanel/utils/downloadWatchdog";
import { useDownloadWatchdog } from "./sidepanel/hooks/useDownloadWatchdog";
import {
  ServerModeState,
  initialServerModeState,
  applyServerModeMessage,
} from "./sidepanel/server-mode-state";
import type { PausedDownload } from "./sidepanel/components/DownloadStatus";
import { interruptedPresentation } from "./sidepanel/utils/interruptedRouting";
import { choosePausedResumeAction } from "./sidepanel/utils/pausedRouting";
import { type WatchdogLivenessProbe } from "./sidepanel/utils/downloadWatchdog";
import { usePagePocket } from "./hooks/usePagePocket";
import { usePagePocketStore } from "./stores/pagepocketStore";
import {
  awaitAuthBeforeStart,
  shouldShowAuthForm,
} from "./sidepanel/auth-gating";
import { CloudUploadState } from "./components/CloudUploadStatus";
import { CloudPreflightCard } from "./sidepanel/components/CloudStorageNotice";
import { runCloudPreflight } from "./sidepanel/utils/cloudPreflight";
import {
  classifyCloudFailureKey,
  isCloudFailureTerminalKey,
} from "./common/cloud-failure";
import { PagePocketAnnouncement } from "./components/PagePocketAnnouncement";
import {
  ServerProcessingNotice,
  type ServerNoticeVisibility,
} from "./components/ServerProcessingNotice";
import { useServerHealth } from "./sidepanel/hooks/useServerHealth";
import { ServiceUnreachableBanner } from "./sidepanel/components/ServiceUnreachableBanner";
import {
  DownloadReport,
  initialDownloadReport,
  applyDownloadReportMessage,
} from "./sidepanel/utils/downloadReport";

// ServerModeState type and transition logic are imported from
// server-mode-state.ts to avoid duplication and enable unit testing.

interface Options {
  downloadHTML: boolean;
  downloadImages: boolean;
  downloadLinks: boolean;
  downloadAssets: boolean;
  downloadContentAsText: boolean;
  downloadDocuments: boolean;
  singleFile: boolean;
  alwaysAskWhereToSave?: boolean;
}

function ErrorFallback({
  error,
  resetErrorBoundary,
}: {
  error: Error;
  resetErrorBoundary: () => void;
}) {
  const { t } = useTranslation();

  // (5.6) Never print raw error details to the user — show a localized
  // generic message and log the details to the console instead.
  useEffect(() => {
    console.error("[SidePanel] Render error:", error);
  }, [error]);

  return (
    <div role="alert" className="p-4 bg-red-100 rounded">
      <p className="font-bold text-red-800">{t("app.error")}</p>
      <p className="text-red-600">{t("app.unexpectedError")}</p>
      <button
        onClick={resetErrorBoundary}
        className="mt-2 px-4 py-2 bg-red-500 text-white rounded hover:bg-red-600"
      >
        {t("app.tryAgain")}
      </button>
    </div>
  );
}

export default function SidePanel() {
  const { t } = useTranslation();
  const [tabId, setTabId] = useState<number>(0);
  const [tabUrl, setTabUrl] = useState<string>("");
  const [messages, setMessages] = useState<Message[]>([
    { key: "status.waiting" },
  ]);
  const [action, setAction] = useState<MessageAction | null>(null);
  const actionRef = useRef<MessageAction | null>(null);
  actionRef.current = action;
  const [links, setLinks] = useState<string[]>([]);
  const [isScraping, setIsScraping] = useState<boolean>(false);
  const [isScrapingLinkedPages, setIsScrapingLinkedPages] =
    useState<boolean>(false);
  const [isPaused, setIsPaused] = useState<boolean>(false);
  const [error, setError] = useState<Error | null>(null);
  // (15.1–15.7) Server-mode UI state
  const [serverModeState, setServerModeState] = useState<ServerModeState>(
    initialServerModeState,
  );
  // Interrupt state: shown when the service worker was killed during a download
  const [interruptData, setInterruptData] = useState<InterruptData | null>(
    null,
  );
  // (multipage-download-fixes 5.6) A paused download — held (worker alive)
  // or parked (worker died while paused, phase-`paused` checkpoint found).
  // Renders the Paused card with Resume + Stop; never the interrupted card.
  const [pausedDownload, setPausedDownload] = useState<PausedDownload | null>(
    null,
  );
  // (Fix D.1) Server session id of a download that is CURRENTLY LIVE.
  // A checkpoint exists for the whole run, so a panel (re)opened mid-download
  // must show "download in progress" — not the Resume/Restart card.
  const [liveSessionId, setLiveSessionId] = useState<string | null>(null);
  // (Round 9 — Fix B) Trusted progress polled from CHECK_DOWNLOAD_LIVE.
  // Pushed progress messages are dropped whenever the focused tab changes,
  // so the downloading card can freeze on a stale count — this snapshot is
  // the trustworthy source instead.
  const [liveProgress, setLiveProgress] = useState<DownloadLiveSnapshot | null>(
    null,
  );
  // (Round 9 — Fix B) Session tracked by the poll: the reopened live
  // download's session (Fix D.1 mount flow) or the press-run's server
  // session once START_DOWNLOAD fires (download phase). Null = not tracking.
  const [pollSessionId, setPollSessionId] = useState<string | null>(null);
  // (Round 9) Poll bookkeeping — see the polling effect below.
  const sawLiveRef = useRef(false);
  const downloadSettledRef = useRef(false);
  const confirmPendingRef = useRef(false);
  // PagePocket cloud upload state
  const [cloudUploadState, setCloudUploadState] =
    useState<CloudUploadState | null>(null);
  // (storage-full handling) Pre-flight verdict: when set, the download was
  // NOT started because the PagePocket account is full / out of page quota.
  const [cloudPreflightBlock, setCloudPreflightBlock] = useState<{
    reason: "storage_full" | "page_quota";
    options: Options;
  } | null>(null);
  // (5.3 + 5.5) Aggregated per-category download report for DownloadComplete
  const [downloadReport, setDownloadReport] = useState<DownloadReport>(
    initialDownloadReport,
  );
  // PagePocket auth/cloud state
  const { cloudStorageEnabled, isAuthenticated, authUnreachable } =
    usePagePocket();
  // (extension-upgrade-cloud-mode-ux D3 / task 3.3) One advisory
  // SERVER_HEALTH_CHECK probe on panel open: configured:false replaces the
  // form with the not-configured state; a failed probe shows a
  // non-blocking banner while Download stays enabled.
  const {
    configured: serviceConfigured,
    unreachable: serviceUnreachable,
    recheck: recheckServerHealth,
  } = useServerHealth();
  // (extension-upgrade-cloud-mode-ux D4 / tasks 4.1 + 4.4) The server-
  // processing disclosure renders before the announcement and SUPPRESSES
  // it until acknowledged: the announcement mounts only once the notice
  // reports "hidden" (i.e. acked or nothing to show).
  const [noticeVisibility, setNoticeVisibility] =
    useState<ServerNoticeVisibility>("pending");
  // downloadResponse and scrollAttempts are now managed by useScrapingDownloader hook
  const [downloadOptions, setDownloadOptions] = useState<{
    downloadHTML: boolean;
    downloadImages: boolean;
    downloadLinks: boolean;
    downloadAssets: boolean;
    downloadContentAsText: boolean;
    downloadDocuments: boolean;
    singleFile: boolean;
  } | null>(null);

  // (5.1) Active tab support is validated inside the hook; the form is
  // replaced by the unsupported-page state when the tab can't be scraped.
  const { supported: tabSupported } = useActiveTabInfo({
    setTabId,
    setTabUrl,
    setMessages,
  });

  // (Fix 1 — D1) Pinned download identity: { originTabId, serverSessionId }
  // captured when a download flow starts. messageWorker and the
  // chrome.storage fallback route EVERY message against this identity —
  // never against the live focused tab (useActiveTabInfo re-pins that on
  // every tabs.onActivated, which used to drop progress and terminal pushes
  // alike the moment the user switched tabs).
  // Sessions of earlier downloads / replaced pins — pushes naming them are
  // stale and must never re-pin the identity (downloadRouting "repin").
  const retiredSessionIdsRef = useRef<Set<string>>(new Set());
  // Session ids carried by recent pushes from the origin tab — probed by the
  // watchdog in addition to the pinned id.
  const recentPushedSessionIdsRef = useRef<string[]>([]);
  // Last CHECK_DOWNLOAD_LIVE answer for the pinned session.
  const pinnedSessionLiveRef = useRef(false);
  const downloadIdentityRef = useRef<DownloadIdentity>({
    originTabId: 0,
    serverSessionId: null,
  });
  // (Fix 1 + 5.3) Terminal-already-resolved marker: set by the terminal
  // appliers when a live message resolved the tracked download; the
  // chrome.storage fallback records (downloadCancelled / downloadFailed)
  // skip their UI updates when it is set — the same dedup idea as
  // downloadComplete's actionRef check.
  const resolvedTerminalRef = useRef<string | null>(null);
  // (Fix 1 — D1) Render-time mirror of the press-time pinned download tab
  // (useScrapingDownloader's targetRef) — the authoritative originTabId
  // once the run's effects have pinned it.
  const pinnedDownloadTabRef = useRef<number>(0);
  // (Fix 1 — D1) Render-time mirror of the live tab (actionRef pattern) —
  // read at click time by the identity pin; equals the value the hook's
  // Effect 1 snapshots for the same press.
  const liveTabIdRef = useRef<number>(0);
  liveTabIdRef.current = tabId;
  // (Fix 1 — D1) The single identity update point. Called at press time
  // (onClickStartDownload), when a run reaches its download phase
  // (onDownloadStarted), when a reopened panel adopts a live download, and
  // by the resume/restart paths.
  const pinDownloadIdentity = useCallback((identity: DownloadIdentity) => {
    const prev = downloadIdentityRef.current.serverSessionId;
    if (prev && prev !== identity.serverSessionId) {
      retiredSessionIdsRef.current.add(prev);
    }
    downloadIdentityRef.current = identity;
    recentPushedSessionIdsRef.current = [];
  }, []);

  // (Fix 2 — 2.3) Render-time mirror of downloadOptions — read by the
  // DOWNLOAD_INTERRUPTED applier at message time (the handler closes over
  // refs, not render state).
  const downloadOptionsRef = useRef(downloadOptions);
  downloadOptionsRef.current = downloadOptions;
  // (Fix 2 — D2) Options snapshot captured by the DOWNLOAD_INTERRUPTED
  // applier BEFORE it clears downloadOptions. The resume-failure fallback
  // ("full restart") re-reads its restart options here — the design risk
  // note's "re-reads the options it needs before clearing" — while the
  // cleared state can no longer re-arm Effect 2's auto-START_DOWNLOAD after
  // an interrupt.
  const interruptedOptionsRef = useRef<Options | null>(null);

  // Initialize useScrapingDownloader hook early so setDownloadResponse is available
  const {
    downloadResponse,
    setDownloadResponse,
    setScrollAttempts,
    stopScraping,
    getPinnedTabId,
    getServerSessionId,
    // (Fix 2 — D2) Resume single-fire gate — the resume flow never scrapes.
    beginResume,
    endResume,
  } = useScrapingDownloader({
    tabId,
    tabUrl,
    isScraping,
    setIsScraping,
    downloadOptions,
    setMessages,
    // (5.5) A user stop mid-scrape packages partial content — mark the
    // completion report so the outcome is explicit.
    onPartialSave: () => {
      setDownloadReport((prev) => ({ ...prev, partial: true }));
    },
    // (Round 9 — Fix B) Pin liveness polling to the download phase of this
    // press-run and re-arm the terminal detection for the new run.
    onDownloadStarted: (serverSessionId) => {
      sawLiveRef.current = false;
      downloadSettledRef.current = false;
      confirmPendingRef.current = false;
      setPollSessionId(serverSessionId);
      // (Fix 1 — D1) The download phase begins: pin THIS run's identity —
      // origin tab from the hook's Fix A press-time snapshot (now
      // authoritative), session id from the created/resumed session. This
      // is the identity update point every flow that reaches a download
      // phase passes through.
      pinDownloadIdentity({
        originTabId: pinnedDownloadTabRef.current || liveTabIdRef.current,
        serverSessionId,
      });
      resolvedTerminalRef.current = null;
    },
    // (Round 9 — Fix B) The START_DOWNLOAD promise settled — the run is
    // terminal-eligible even if no poll observed the session live.
    onDownloadSettled: () => {
      downloadSettledRef.current = true;
    },
  });

  // (Round 9 — Fix 3/4) Mirror the hook's press-time snapshot + session id
  // into refs every render, so the identity pin and the poll loop always
  // read the CURRENT values without re-subscribing the message listener.
  pinnedDownloadTabRef.current = getPinnedTabId();
  const activeSessionIdRef = useRef<string | null>(null);
  activeSessionIdRef.current = getServerSessionId();

  // -----------------------------------------------------------------------
  // (Fix 1 + 5.3) Terminal state appliers — the DOWNLOAD_COMPLETE /
  // DOWNLOAD_FAILED / DOWNLOAD_CANCELLED handler bodies, extracted so the
  // chrome.storage fallback records resolve the UI to EXACTLY the same
  // state as the live messages (same sets, same order). Each applier also
  // marks the tracked download as terminal-resolved so the storage
  // consumer can skip an already-handled outcome.
  // -----------------------------------------------------------------------
  const applyDownloadCompleteState = useCallback(
    (data: { downloadId?: number }) => {
      resolvedTerminalRef.current = "complete";
      // Download actually completed - file was saved
      setMessages((prev) => [...prev, { key: "status.scraped" }]);
      setAction(messageActions.DOWNLOAD_DONE);
      // (Fix D.1) The download is no longer live.
      setLiveSessionId(null);
      // (Round 9) Stop the liveness poll — terminal via push.
      setPollSessionId(null);
      setServerModeState((prev) => (prev ? { ...prev, phase: "ready" } : prev));
      setMessages((prev) => [...prev, { key: "status.creating" }]);
      setMessages((prev) => [...prev, { key: "status.complete" }]);
      // Store download ID for "Show in folder" functionality
      if (data.downloadId) {
        chrome.storage.local.set({ lastDownloadId: data.downloadId });
      }
      // Reset downloadResponse to allow filter to show again
      setDownloadResponse(null);
      // Stop scraping state to show completion UI
      setIsScraping(false);
      setIsScrapingLinkedPages(false);
    },
    [setDownloadResponse],
  );

  const applyDownloadFailedState = useCallback(
    (data: { error?: string; errorCode?: string }) => {
      resolvedTerminalRef.current = "failed";
      // Download failed or was interrupted
      // Reset messages to connected status with error message
      setMessages([
        { key: "status.connected" },
        {
          key: "status.failedWithError",
          options: {
            error: data.error
              ? localizeError(t, data.error, data.errorCode)
              : t("app.unknownError"),
          },
        },
      ]);
      setIsScraping(false);
      setIsScrapingLinkedPages(false);
      setAction(null);
      // (Fix D.1) The download is no longer live.
      setLiveSessionId(null);
      // (Round 9) Stop the liveness poll — terminal via push.
      setPollSessionId(null);
      // (5.3) A failed download leaves no completion screen — drop the
      // partial report collected so far.
      setDownloadReport(initialDownloadReport);
      // Reset downloadResponse to allow filter to show again
      setDownloadResponse(null);
    },
    [t, setDownloadResponse],
  );

  const applyDownloadCancelledState = useCallback(() => {
    resolvedTerminalRef.current = "cancelled";
    // (5.5) Full cancel — show explicit feedback instead of silently
    // resetting to the connected state.
    setMessages([{ key: "status.connected" }, { key: "status.cancelled" }]);
    setIsScraping(false);
    setIsScrapingLinkedPages(false);
    setAction(null);
    // (Fix D.1) The download is no longer live.
    setLiveSessionId(null);
    // (Round 9) Stop the liveness poll — terminal via push.
    setPollSessionId(null);
    setDownloadReport(initialDownloadReport);
    setDownloadResponse(null);
  }, [setDownloadResponse]);

  // (Fix 3 — 3.2) The DOWNLOAD_INTERRUPTED handler body, extracted so the
  // dead-worker watchdog (D3) transitions the panel to byte-for-byte the
  // same interrupted card as the background's push (same sets, same order).
  const applyDownloadInterruptedState = useCallback(
    (data: {
      phase?: string;
      tabUrl?: string;
      timestamp?: number;
      tabId?: number;
      serverSessionId?: string;
      resourceUrls?: InterruptData["resourceUrls"];
    }) => {
      // (multipage-download-fixes 5.3c / D2) A `paused` phase is a PARKED
      // pause, not an interruption — route to the Paused card instead. This
      // guard covers every caller: the background's push (should never carry
      // paused after 5.3b, kept as defense), the dead-worker watchdog, and
      // any future interrupt path.
      if (interruptedPresentation(data) === "paused") {
        setPausedDownload({
          serverSessionId: data.serverSessionId,
          tabId: data.tabId,
          tabUrl: data.tabUrl,
          parked: true,
        });
        setIsPaused(true);
        return;
      }
      // (Fix 2 — 2.3) Capture the options BEFORE clearing them (the resume
      // fallback re-reads the snapshot), so a stale options object cannot
      // re-arm the auto-START_DOWNLOAD effect after an interrupt.
      interruptedOptionsRef.current = downloadOptionsRef.current;
      setDownloadOptions(null);
      // Service worker was killed during an active download
      setInterruptData({
        phase: data.phase || "scraping",
        tabUrl: data.tabUrl || "",
        timestamp: data.timestamp || Date.now(),
        // (Fix 1 — D1) Keep the checkpoint's origin tab so the resume
        // path can pin the download identity to it.
        tabId: data.tabId,
        serverSessionId: data.serverSessionId,
        resourceUrls: data.resourceUrls,
      });
      // (Fix D.1) An interrupted signal means the download is dead.
      setLiveSessionId(null);
      // (Round 9) Stop the liveness poll — terminal via push.
      setPollSessionId(null);
      setIsScraping(false);
      setIsScrapingLinkedPages(false);
      setAction(null);
      setDownloadResponse(null);
      setMessages([
        { key: "status.connected" },
        {
          key: "status.downloadInterrupted",
          options: { phase: data.phase || "scraping" },
        },
      ]);
    },
    [setDownloadResponse],
  );

  // -----------------------------------------------------------------------
  // (Fix 3 — D3) Dead-worker watchdog. Armed while a download is tracked
  // and the server-mode phase is uploading/assembling — the phases where
  // the panel is a passive receiver of background pushes and a killed MV3
  // worker used to freeze the spinner forever. `resetWatchdog` is called
  // from the message-routing application path (routeAndReset below and the
  // storage consumer) so ANY message belonging to the tracked download
  // restarts the 45 s window (3 missed 15 s heartbeats). On timeout the
  // panel shows the SAME interrupted card as DOWNLOAD_INTERRUPTED.
  // -----------------------------------------------------------------------
  const watchdogArmed = shouldArmWatchdog({
    phase: serverModeState.phase,
    downloadTracked:
      // A download is tracked: the reopened live session, the press-run's
      // poll target, an active scrape, or a resume — and no terminal state
      // has resolved it (the appliers set resolvedTerminalRef; that also
      // disarms on any terminal outcome).
      (liveSessionId !== null ||
        pollSessionId !== null ||
        isScraping ||
        downloadIdentityRef.current.serverSessionId !== null) &&
      resolvedTerminalRef.current === null,
  });
  const { reset: resetWatchdog } = useDownloadWatchdog({
    armed: watchdogArmed,
    onTimeout: async () => {
      // (D3) A terminal message that arrived for the tracked download
      // always wins over a concurrently expiring watchdog.
      if (
        !shouldWatchdogFire({
          armed: true,
          terminalResolved: resolvedTerminalRef.current !== null,
        })
      ) {
        return;
      }
      const identity = downloadIdentityRef.current;
      const watchdogSessionId =
        identity.serverSessionId ?? liveSessionId ?? pollSessionId ?? undefined;
      // Never declare while ANY of the tab's sessions is live: also probe
      // ids carried by recent origin-tab pushes (the background may work on
      // a session other than the pinned one).
      const probeIds = collectWatchdogSessionIds(
        [watchdogSessionId, liveSessionId, pollSessionId],
        recentPushedSessionIdsRef.current,
      );
      // (multipage-download-fixes 5.3a) PROVE liveness before declaring:
      // the probe reads the background's live flag AND the persisted
      // heartbeat's freshness (the CHECK_DOWNLOAD_LIVE evidence fields).
      // A probe answering live resets the watchdog instead of declaring —
      // a long silent server merge is not worker death. A failed probe
      // (null) declares — genuinely dead workers must still surface.
      const probeOne = async (
        sessionId: string | undefined,
      ): Promise<WatchdogLivenessProbe | null> => {
        try {
          return (await sendMessageToBackground(
            messageActions.CHECK_DOWNLOAD_LIVE,
            sessionId ? { sessionId } : {},
          )) as WatchdogLivenessProbe | null;
        } catch {
          return null;
        }
      };
      const probes = await Promise.all(
        (probeIds.length > 0 ? probeIds : [undefined]).map(probeOne),
      );
      if (!shouldDeclareInterruptedForAll(probes)) {
        resetWatchdog();
        return;
      }
      applyDownloadInterruptedState({
        // Phase from the current server-mode state (uploading/assembling —
        // the only phases that can arm the watchdog).
        phase: serverModeState.phase || "scraping",
        tabId: identity.originTabId || undefined,
        serverSessionId:
          identity.serverSessionId ??
          liveSessionId ??
          pollSessionId ??
          undefined,
      });
    },
  });

  // Memoize messageWorker to stabilize useMessageListener dependency
  const messageWorker = useCallback(
    async (action: MessageAction, data: any): Promise<any> => {
      // (Fix 3 — D3) Central watchdog reset: every message the routing
      // accepts FOR the tracked download (progress push, 15 s heartbeat,
      // assembly progress, terminal) restarts the silence window.
      // Cross-download traffic must not keep a dead worker alive.
      const routeAndReset = (
        msg: { tabId?: number; serverSessionId?: string | null },
        messageClass: "progress" | "terminal",
      ) => {
        const identity = downloadIdentityRef.current;
        const decision = classifyDownloadMessage(identity, msg, messageClass, {
          pinnedSessionLive: pinnedSessionLiveRef.current,
          retiredSessionIds: retiredSessionIdsRef.current,
        });
        if (
          msg.serverSessionId &&
          msg.tabId !== undefined &&
          msg.tabId === identity.originTabId &&
          !recentPushedSessionIdsRef.current.includes(msg.serverSessionId)
        ) {
          recentPushedSessionIdsRef.current = [
            ...recentPushedSessionIdsRef.current,
            msg.serverSessionId,
          ].slice(-5);
        }
        if (decision === "repin" && msg.serverSessionId) {
          // The background works on another session than the pinned one —
          // follow it so polling, routing and the watchdog track the real run.
          pinDownloadIdentity({
            originTabId: identity.originTabId,
            serverSessionId: msg.serverSessionId,
          });
          pinnedSessionLiveRef.current = false;
          setPollSessionId(msg.serverSessionId);
        }
        if (decision === "terminal-apply" && identity.serverSessionId) {
          retiredSessionIdsRef.current.add(identity.serverSessionId);
        }
        if (shouldResetWatchdog(decision)) resetWatchdog();
        return decision;
      };
      switch (action) {
        case messageActions.PANEL_PING:
          // Service worker is checking if we're alive
          return "PONG";

        case messageActions.PANEL_MESSAGE:
          // Resolve `options.error` (+ `errorCode`) to translated text ONCE,
          // at intake, so no raw English reaches a translated template.
          data = { ...data, message: localizeMessage(t, data?.message) };
          // (Fix 1 — D1) Route by download identity, not the live focused
          // tab. Progress-class keys apply only on identity match;
          // terminal-class keys are always evaluated and resolve the UI
          // when they belong to the tracked download — even after a tab
          // switch, or when they arrive unscoped (resume-path pushes).
          // Cross-download progress stays filtered.
          const panelRouting = routeAndReset(
            {
              tabId: data.tabId,
              serverSessionId: data.message?.options?.serverSessionId,
            },
            messageClassForPanelKey(data.message?.key),
          );
          if (panelRouting === "ignore" || panelRouting === "terminal-ignore") {
            break;
          }
          // Authoritative-session announcement from download-core: routing
          // above already re-pinned; it is not a user-visible line.
          if (data.message?.key === "status.serverSessionPinned") {
            break;
          }
          // A terminal push that leaves the phase on uploading/assembling
          // (e.g. cloud-push failure) must disarm the dead-worker watchdog,
          // else it fires 45 s later with a false "service restarted".
          if (
            panelRouting === "terminal-apply" &&
            (isPhaseSilentTerminalKey(data.message?.key) ||
              isCloudFailureTerminalKey(data.message?.key))
          ) {
            resolvedTerminalRef.current = "failed";
          }
          setMessages((prev) => [...prev, data.message]);
          if (data.message?.options?.isPaused !== undefined) {
            setIsPaused(data.message.options.isPaused);
          }
          // Track linked page scraping state based on message keys
          if (data.message?.key === "status.scrapingLinkedPages") {
            setIsScrapingLinkedPages(true);
          } else if (data.message?.key === "status.creatingPackage") {
            setIsScrapingLinkedPages(false);
          }

          // PagePocket cloud upload state (via PANEL_MESSAGE from
          // download-core.ts executeDownloadServerMode — cloud result
          // detected via server status response).
          // The download pipeline sends these as regular PANEL_MESSAGEs,
          // not as dedicated PAGEPOCKET_UPLOAD_* actions.
          const ppKey = data.message?.key;
          if (ppKey === "status.pagepocketUploading") {
            setCloudUploadState({ status: "uploading", progress: 0 });
          } else if (ppKey === "status.pagepocketUploadProgress") {
            const { loaded = 0, total = 1 } = data.message?.options ?? {};
            const pct = total > 0 ? (loaded / total) * 100 : 0;
            setCloudUploadState((prev) =>
              prev
                ? { ...prev, progress: pct }
                : { status: "uploading", progress: pct },
            );
          } else if (ppKey === "status.pagepocketUploadComplete") {
            setCloudUploadState({
              status: "success",
              progress: 100,
              pageId: data.message?.options?.pageId,
            });
            setAction(messageActions.DOWNLOAD_DONE);
            setIsScraping(false);
            setIsScrapingLinkedPages(false);
            setDownloadResponse(null);
          } else if (isCloudFailureTerminalKey(ppKey)) {
            // (storage-full handling) Terminal cloud failure with no file:
            // the reducer moves the phase to "failed" and stores the notice
            // the cloud-failure card renders.
            setCloudUploadState(null);
            setIsScraping(false);
            setIsScrapingLinkedPages(false);
          } else if (ppKey && classifyCloudFailureKey(ppKey)) {
            // Cloud failure that fell back to a ZIP: drop the cloud
            // progress card so the ZIP completion UI shows.
            setCloudUploadState(null);
          } else if (ppKey === "status.noDownloadableContent") {
            // (Fix C — zero-content abort) The background refused to
            // finalize an empty session. Reset to the connected state with
            // the warning visible so the user can retry (mirrors the
            // DOWNLOAD_FAILED reset).
            setMessages([
              { key: "status.connected" },
              { key: "status.noDownloadableContent" },
            ]);
            setIsScraping(false);
            setIsScrapingLinkedPages(false);
            setAction(null);
            setDownloadReport(initialDownloadReport);
            setDownloadResponse(null);
          }

          // (15.7) Track server-mode phase transitions from messages.
          // Delegates to applyServerModeMessage() pure function (testable).
          const msgKey = data.message?.key;
          if (msgKey) {
            // (Fix D.1) Any terminal background outcome ends the live state.
            // (Round 9) status.noDownloadableContent is also terminal (the
            // zero-content abort) — and every terminal outcome stops the
            // liveness poll, so the poll-driven finalize can't override the
            // push-driven outcome.
            if (
              msgKey === "status.complete" ||
              msgKey === "status.pagepocketUploadComplete" ||
              isCloudFailureTerminalKey(msgKey) ||
              msgKey === "status.noDownloadableContent"
            ) {
              setLiveSessionId(null);
              setPollSessionId(null);
            }
            setServerModeState((prev) =>
              applyServerModeMessage(prev, msgKey, data.message?.options),
            );

            // (5.3 + 5.5) Aggregate per-category summaries and partial
            // finalization into the persistent download report.
            setDownloadReport((prev) =>
              applyDownloadReportMessage(prev, msgKey, data.message?.options),
            );
          }
          break;

        // PagePocket cloud upload message handling
        case messageActions.PAGEPOCKET_UPLOAD_START:
          // (Fix 1 — D1) Progress-class: identity match only.
          if (routeAndReset({ tabId: data.tabId }, "progress") === "ignore")
            break;
          setCloudUploadState({ status: "uploading", progress: 0 });
          break;

        case messageActions.PAGEPOCKET_UPLOAD_PROGRESS:
          // (Fix 1 — D1) Progress-class: identity match only.
          if (routeAndReset({ tabId: data.tabId }, "progress") === "ignore")
            break;
          setCloudUploadState((prev) =>
            prev ? { ...prev, progress: data.progress ?? prev.progress } : prev,
          );
          break;

        case messageActions.PAGEPOCKET_UPLOAD_COMPLETE:
          // (Fix 1 — D1) Terminal: always evaluated; resolves the UI when
          // it belongs to the tracked download.
          if (
            routeAndReset({ tabId: data.tabId }, "terminal") ===
            "terminal-ignore"
          )
            break;
          setCloudUploadState({
            status: "success",
            progress: 100,
            pageId: data.pageId,
          });
          setAction(messageActions.DOWNLOAD_DONE);
          // (Fix D.1) The download is no longer live.
          setLiveSessionId(null);
          // (Round 9) Stop the liveness poll — terminal via push.
          setPollSessionId(null);
          setIsScraping(false);
          setIsScrapingLinkedPages(false);
          setDownloadResponse(null);
          break;

        case messageActions.DOWNLOAD_COMPLETE:
          // (Fix 1 — D1) Terminal: always evaluated — the old live-tab
          // filter dropped it exactly when the user had switched away from
          // the download's tab, leaving the spinner up forever.
          if (
            routeAndReset({ tabId: data.tabId }, "terminal") ===
            "terminal-ignore"
          )
            break;
          applyDownloadCompleteState(data);
          break;

        case messageActions.DOWNLOAD_FAILED:
          // (Fix 1 — D1) Terminal: always evaluated; see DOWNLOAD_COMPLETE.
          if (
            routeAndReset({ tabId: data.tabId }, "terminal") ===
            "terminal-ignore"
          )
            break;
          applyDownloadFailedState(data);
          break;

        case messageActions.DOWNLOAD_CANCELLED:
          // (Fix 1 — D1) Terminal: always evaluated; see DOWNLOAD_COMPLETE.
          if (
            routeAndReset({ tabId: data.tabId }, "terminal") ===
            "terminal-ignore"
          )
            break;
          applyDownloadCancelledState();
          break;

        case messageActions.DOWNLOAD_INTERRUPTED:
          // (Fix 1 — D1) Terminal: always evaluated. Unscoped interrupt
          // pushes (startup cleanup) and interrupts for the tracked
          // download resolve the UI; an interrupt that provably belongs to
          // a different download must not clobber a live card.
          if (
            routeAndReset(
              {
                tabId: data.tabId,
                serverSessionId: data.serverSessionId,
              },
              "terminal",
            ) === "terminal-ignore"
          )
            break;
          // Service worker was killed during an active download — the
          // extracted applier is byte-identical to the pre-extraction
          // handler body AND to the watchdog's timeout transition (3.2).
          applyDownloadInterruptedState(data);
          break;

        default:
          break;
      }
      return null;
      // eslint-disable-next-line react-hooks/exhaustive-deps
    },
    [
      setDownloadResponse,
      applyDownloadCompleteState,
      applyDownloadFailedState,
      applyDownloadCancelledState,
      applyDownloadInterruptedState,
      resetWatchdog,
      t,
    ],
  ); // Add setDownloadResponse + terminal appliers + watchdog reset to dependencies

  useMessageListener({ messageWorker });

  // Check for interrupted downloads on panel open
  useEffect(() => {
    (async () => {
      try {
        const result = await sendMessageToBackground(
          messageActions.CHECK_INTERRUPTED_DOWNLOAD,
          {},
        );
        if (result && result.downloadInterrupted) {
          // (multipage-download-fixes 5.6 / 5.3c) A `paused` phase is a
          // PARKED pause (worker died while the pause was held) — render the
          // Paused card (Resume/Stop), never the interrupted card, and
          // never probe it as "live".
          if (interruptedPresentation(result) === "paused") {
            setPausedDownload({
              serverSessionId: result.serverSessionId,
              tabId: result.tabId,
              tabUrl: result.tabUrl,
              parked: true,
            });
            setIsPaused(true);
            setMessages([{ key: "status.connected" }]);
            return;
          }
          // (Fix D.1 — liveness) A checkpoint exists for the WHOLE run, so a
          // checkpoint alone doesn't mean "interrupted". When the background
          // reports the session as LIVE, show the in-progress state instead
          // of the Resume/Restart card.
          if (result.serverSessionId) {
            try {
              const live = await sendMessageToBackground(
                messageActions.CHECK_DOWNLOAD_LIVE,
                { sessionId: result.serverSessionId },
              );
              if (live?.live) {
                setLiveSessionId(result.serverSessionId);
                // (Round 9 — Fix B) Track this session for liveness polling
                // so a terminal outcome that arrives via dropped pushes is
                // still surfaced.
                setPollSessionId(result.serverSessionId);
                // (Fix 1 — D1) Adopt the reopened live download by identity:
                // origin tab + session from the checkpoint, so its pushes
                // (stamped with the origin tab) and terminal outcomes route
                // to this panel even though it never pressed Start here.
                pinDownloadIdentity({
                  originTabId: result.tabId ?? 0,
                  serverSessionId: result.serverSessionId ?? null,
                });
                setIsScraping(false);
                setIsScrapingLinkedPages(false);
                setMessages([
                  { key: "status.connected" },
                  { key: "status.downloadLive" },
                ]);
                return;
              }
            } catch {
              // Liveness query unavailable — fall through to the interrupt card
            }
          }
          setInterruptData({
            phase: result.phase || "scraping",
            tabUrl: result.tabUrl || "",
            timestamp: result.timestamp || Date.now(),
            // (Fix 1 — D1) Keep the checkpoint's origin tab so the resume
            // path can pin the download identity to it.
            tabId: result.tabId,
            serverSessionId: result.serverSessionId,
            resourceUrls: result.resourceUrls,
          });
          setIsScraping(false);
          setIsScrapingLinkedPages(false);
          setMessages([
            { key: "status.connected" },
            {
              key: "status.downloadInterrupted",
              options: { phase: result.phase || "scraping" },
            },
          ]);
        }
      } catch {
        // Background not ready yet — ignore
      }
    })();
  }, []); // Run once on mount

  // -------------------------------------------------------------------------
  // (Round 9 — Fix B) Liveness / progress polling.
  //
  // Pushed PANEL_MESSAGEs are dropped whenever the focused tab changes (the
  // old tabId filter), so the downloading card could freeze on a stale count
  // and a terminal failure was never shown. While a download is tracked —
  // the reopened live session, an active scrape, or a press-run after
  // START_DOWNLOAD — poll CHECK_DOWNLOAD_LIVE every 2.5s and:
  //   - publish the snapshot as the downloading card's trusted progress,
  //   - on live:false (once terminal-eligible: seen live, or START_DOWNLOAD
  //     settled) confirm with ONE more poll, then drive the terminal state:
  //     failure when the background recorded lastError, completion only when
  //     the download was actually observed live.
  // Push-driven terminals clear pollSessionId/liveSessionId, which stops
  // this loop — the poll is strictly the fallback for lost pushes.
  // -------------------------------------------------------------------------
  useEffect(() => {
    const tracked =
      liveSessionId !== null || isScraping || pollSessionId !== null;
    if (!tracked) return;
    let cancelled = false;

    const snapshotSessionId =
      liveSessionId ?? pollSessionId ?? activeSessionIdRef.current ?? undefined;

    const finalizeAsFailure = (lastError: string) => {
      // Mirrors the DOWNLOAD_FAILED reset — the failure push was lost, so
      // the poll drives the same terminal state.
      setMessages([
        { key: "status.connected" },
        {
          key: "status.failedWithError",
          options: {
            error: lastError
              ? localizeError(t, lastError)
              : t("app.unknownError"),
          },
        },
      ]);
      setIsScraping(false);
      setIsScrapingLinkedPages(false);
      setAction(null);
      setLiveSessionId(null);
      setPollSessionId(null);
      setLiveProgress(null);
      setDownloadReport(initialDownloadReport);
      setDownloadResponse(null);
    };

    const finalizeAsComplete = () => {
      // Mirrors the DOWNLOAD_COMPLETE reset.
      setMessages((prev) => [
        ...prev,
        { key: "status.scraped" },
        { key: "status.creating" },
        { key: "status.complete" },
      ]);
      setAction(messageActions.DOWNLOAD_DONE);
      setLiveSessionId(null);
      setPollSessionId(null);
      setLiveProgress(null);
      setServerModeState((prev) => (prev ? { ...prev, phase: "ready" } : prev));
      setDownloadResponse(null);
      setIsScraping(false);
      setIsScrapingLinkedPages(false);
    };

    const stopTracking = () => {
      // The run settled without ever being observed live: it either surfaced
      // its own outcome via pushes already or aborted pre-session. Stop the
      // poll without faking a completion card.
      setPollSessionId(null);
      setLiveProgress(null);
    };

    const pollOnce = async () => {
      try {
        // (multipage-download-fixes 5.1 + 5.2) The poll answer carries the
        // liveness evidence (heartbeatFresh + serverStatus) the decision
        // needs — the background builds it from the persisted record and a
        // throttled terminal-status probe.
        const snapshot: DownloadLiveEvidence | null =
          await sendMessageToBackground(
            messageActions.CHECK_DOWNLOAD_LIVE,
            snapshotSessionId ? { sessionId: snapshotSessionId } : {},
          );
        if (cancelled || !snapshot) return;
        if (snapshotSessionId === downloadIdentityRef.current.serverSessionId) {
          pinnedSessionLiveRef.current = snapshot.live === true;
        }
        const decision = decideLivePollStep({
          snapshot,
          sawLive: sawLiveRef.current,
          downloadSettled: downloadSettledRef.current,
          confirmPending: confirmPendingRef.current,
        });
        switch (decision.action) {
          case "progress":
            sawLiveRef.current = true;
            confirmPendingRef.current = false;
            setLiveProgress(decision.snapshot);
            break;
          case "wait":
            // Download phase not observed yet — keep polling.
            break;
          case "armConfirm":
            confirmPendingRef.current = true;
            break;
          case "finalizeFailure":
            finalizeAsFailure(decision.error);
            break;
          case "finalizeComplete":
            finalizeAsComplete();
            break;
          case "stopTracking":
            stopTracking();
            break;
        }
      } catch {
        // Transient (background restarting) — the next tick retries.
      }
    };

    void pollOnce();
    const interval = setInterval(() => {
      void pollOnce();
    }, 2500);
    return () => {
      cancelled = true;
      clearInterval(interval);
    };
    // The finalize callbacks close over state setters only; the hook's
    // setDownloadResponse wrapper is unstable, so it must stay out of the
    // dep array or the poll interval would be torn down on every render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [liveSessionId, isScraping, pollSessionId, t]);

  // Listen for terminal download states via chrome.storage (design D4).
  // COMPLETE keeps its existing fallback record; CANCELLED and FAILED gain
  // the same treatment (task 5.3). Records are routed by the PINNED
  // download identity — never the live tab, whose stale-closure comparison
  // used to drop the completion after a tab switch — applied exactly once,
  // and removed after consumption. The UI state each record resolves to is
  // the shared terminal appliers, i.e. byte-for-byte the live message
  // handlers' outcome.
  useEffect(() => {
    const handleStorageChange = (
      changes: { [key: string]: chrome.storage.StorageChange },
      areaName: string,
    ) => {
      if (areaName !== "local") return;

      if (changes.downloadComplete) {
        const record = changes.downloadComplete.newValue;
        if (
          record &&
          classifyTerminalRecord(downloadIdentityRef.current, record) !==
            "terminal-ignore"
        ) {
          // (Fix 3 — D3) A record belonging to the tracked download is
          // liveness traffic too.
          resetWatchdog();
          // Guard: skip if already handled via DOWNLOAD_COMPLETE message
          if (actionRef.current === messageActions.DOWNLOAD_DONE) {
            chrome.storage.local.remove("downloadComplete");
          } else {
            applyDownloadCompleteState(record);
            // Clear the downloadComplete flag
            chrome.storage.local.remove("downloadComplete");
          }
        }
      }

      if (changes.downloadCancelled) {
        const record = changes.downloadCancelled.newValue;
        if (
          record &&
          classifyTerminalRecord(downloadIdentityRef.current, record) !==
            "terminal-ignore"
        ) {
          resetWatchdog();
          // Guard: skip when a live terminal message already resolved the
          // tracked download (same dedup pattern as downloadComplete).
          if (resolvedTerminalRef.current !== null) {
            chrome.storage.local.remove("downloadCancelled");
          } else {
            // Same UI state as the DOWNLOAD_CANCELLED handler.
            applyDownloadCancelledState();
            chrome.storage.local.remove("downloadCancelled");
          }
        }
      }

      if (changes.downloadFailed) {
        const record = changes.downloadFailed.newValue;
        if (
          record &&
          classifyTerminalRecord(downloadIdentityRef.current, record) !==
            "terminal-ignore"
        ) {
          resetWatchdog();
          // Guard: skip when a live terminal message already resolved the
          // tracked download (same dedup pattern as downloadComplete).
          if (resolvedTerminalRef.current !== null) {
            chrome.storage.local.remove("downloadFailed");
          } else {
            // Same UI state as the DOWNLOAD_FAILED handler.
            applyDownloadFailedState(record);
            chrome.storage.local.remove("downloadFailed");
          }
        }
      }
    };

    chrome.storage.onChanged.addListener(handleStorageChange);

    return () => {
      chrome.storage.onChanged.removeListener(handleStorageChange);
    };
  }, [
    applyDownloadCompleteState,
    applyDownloadCancelledState,
    applyDownloadFailedState,
    resetWatchdog,
  ]);

  // Memoize reset function
  const reset = useCallback(
    (newTabUrl: string) => {
      setTabUrl(newTabUrl);
      setMessages([{ key: "status.waiting" }, { key: "status.connected" }]);
      setAction(null);
      setLinks([]);
      setIsScraping(false);
      setIsScrapingLinkedPages(false);
      setDownloadResponse(null); // Use setter from hook
      setScrollAttempts(0); // Use setter from hook
      setDownloadOptions(null);
      // (Fix 2 — 2.3) A new tab context supersedes any interrupted run's
      // options snapshot.
      interruptedOptionsRef.current = null;
      // (multipage-download-fixes 5.6) A new tab context supersedes any
      // paused/parked download card too.
      setPausedDownload(null);
      setServerModeState(initialServerModeState); // Reset server-mode state
      setCloudUploadState(null); // Reset cloud upload state
      setCloudPreflightBlock(null);
      setDownloadReport(initialDownloadReport); // (5.3) Reset download report
      // (Round 9 — Fix B) Stop any liveness poll from a finished run.
      setPollSessionId(null);
      setLiveProgress(null);
      // eslint-disable-next-line react-hooks/exhaustive-deps
    },
    [setDownloadResponse, setScrollAttempts],
  ); // Add setters from hook to dependencies

  const startingRef = useRef(false);

  // Memoize onClickStartDownload
  const onClickStartDownload = useCallback(async (options: Options) => {
    setCloudPreflightBlock(null);
    // (Fix 1 — D1) Pin the download identity at press time. The origin tab
    // is the same press-time snapshot useScrapingDownloader's Effect 1 pins
    // for this run (both read the same render's tabId); the server session
    // id is pinned later, once created/resumed (onDownloadStarted).
    if (downloadIdentityRef.current.serverSessionId) {
      retiredSessionIdsRef.current.add(
        downloadIdentityRef.current.serverSessionId,
      );
    }
    downloadIdentityRef.current = {
      originTabId: liveTabIdRef.current,
      serverSessionId: null,
    };
    recentPushedSessionIdsRef.current = [];
    pinnedSessionLiveRef.current = false;
    resolvedTerminalRef.current = null;
    // (Fix 2 — 2.3) A fresh press carries its own options — drop any
    // interrupted run's snapshot.
    interruptedOptionsRef.current = null;
    setAction(null);
    setInterruptData(null);
    // (multipage-download-fixes 5.6) A fresh press supersedes any
    // paused/parked download card.
    setPausedDownload(null);
    setCloudUploadState(null);

    // (extension-upgrade-cloud-mode-ux D1 / task 1.5) Cloud ON + auth still
    // unresolved (`undefined`): WAIT (max 5 s) for the in-flight auth init
    // BEFORE the run starts — `setIsScraping(true)` is what launches the
    // scrape, and the background resolves the cloud credential from
    // storage once the session is created, so starting first would race
    // the auth init. If the state is still unknown at the deadline, start
    // WITHOUT cloud and tell the user the page was not saved to PagePocket.
    // Store state is read fresh via getState() (the closure is stale after
    // the await). A second press during the wait is ignored.
    if (startingRef.current) return;
    startingRef.current = true;
    let authOutcome: Awaited<ReturnType<typeof awaitAuthBeforeStart>>;
    try {
      authOutcome = await awaitAuthBeforeStart(() =>
        usePagePocketStore.getState(),
      );
    } finally {
      startingRef.current = false;
    }

    // (storage-full handling) Pre-flight: only when this run targets
    // PagePocket. Fail-open — any failure proceeds; the server's post-failure
    // ZIP fallback still protects the user.
    const ppState = usePagePocketStore.getState();
    if (ppState.cloudStorageEnabled && ppState.isAuthenticated === true) {
      const verdict = await runCloudPreflight(
        sendMessageToBackground as never,
        liveTabIdRef.current,
      );
      if (verdict.block) {
        setCloudPreflightBlock({ reason: verdict.reason, options });
        return;
      }
    }

    setIsScraping(true);
    setDownloadOptions(options);
    setDownloadReport(initialDownloadReport); // (5.3) Fresh report per run
    setMessages((prev) => [...prev, { key: "status.scraping" }]);
    // (15.7) Track singleFile option in server-mode state
    setServerModeState((prev) => ({
      ...prev,
      phase: "scraping",
      isSingleFile: options.singleFile,
    }));
    if (authOutcome === "unresolved") {
      // Still unknown at the deadline — the download runs as a non-cloud
      // (server ZIP) download.
      setMessages((prev) => [...prev, { key: "status.notSavedToPagepocket" }]);
    }

    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []); // Keep dependencies minimal

  // "Download as ZIP instead": the background runs this tab's next download
  // as a normal (non-cloud) server ZIP download, then the press is replayed.
  const onDownloadZipInstead = useCallback(async () => {
    const block = cloudPreflightBlock;
    if (!block) return;
    try {
      await sendMessageToBackground(messageActions.PAGEPOCKET_DOWNLOAD_AS_ZIP, {
        tabId: liveTabIdRef.current,
      });
    } catch {
      // Without the override the run would target PagePocket again; do not
      // start a download that is known to be rejected.
      return;
    }
    setCloudPreflightBlock(null);
    setIsScraping(true);
    setDownloadOptions(block.options);
    setDownloadReport(initialDownloadReport);
    setMessages((prev) => [...prev, { key: "status.scraping" }]);
    setServerModeState((prev) => ({
      ...prev,
      phase: "scraping",
      isSingleFile: block.options.singleFile,
    }));
  }, [cloudPreflightBlock]);

  const resetError = useCallback(() => {
    setError(null);
    reset(tabUrl);
  }, [reset, tabUrl]);

  // -----------------------------------------------------------------------
  // (multipage-download-fixes 5.6 / design D2) Paused-card actions.
  //
  // Resume: a HELD pause goes through the live SCRAPER_RESUME path (§4 —
  // the scraper lifts its wait and continues); a PARKED pause goes through
  // SCRAPER_RESUME_FROM_PARK (§4 — the scraper re-spawns from the snapshot
  // onto the same unfinalized session). A definitive resume failure falls
  // back to the full-restart offer when this panel knows the run's options,
  // else surfaces the failure with Stop still available (session-expiry
  // semantics; the download can always be delivered as partial).
  // Stop: SCRAPER_STOP with the parked context when parked — the
  // background's stop case finalizes the partial via the salvage path.
  // -----------------------------------------------------------------------
  const onResumePaused = useCallback(async () => {
    const paused = pausedDownload;
    const sessionId =
      paused?.serverSessionId ??
      downloadIdentityRef.current.serverSessionId ??
      undefined;
    const tabId = paused?.tabId ?? downloadIdentityRef.current.originTabId;
    const action = choosePausedResumeAction(paused?.parked ?? false);
    setIsPaused(false);
    setPausedDownload(null);
    setServerModeState((prev) => ({ ...prev, phase: "scraping" }));

    if (action === "resumeFromPark" && sessionId) {
      // Park-resume: pin the identity and poll the session — the re-spawned
      // scraper's pushes and the poll carry the run to its terminal state.
      pinDownloadIdentity({
        originTabId: tabId || liveTabIdRef.current,
        serverSessionId: sessionId,
      });
      resolvedTerminalRef.current = null;
      sawLiveRef.current = false;
      downloadSettledRef.current = false;
      confirmPendingRef.current = false;
      setMessages((prev) => [...prev, { key: "status.reconnectingServer" }]);
      try {
        const result = await sendMessageToBackground(
          messageActions.SCRAPER_RESUME_FROM_PARK,
          { serverSessionId: sessionId, tabId },
        );
        if (result?.fallback) {
          throw new Error(result.error || "Park resume failed");
        }
        setPollSessionId(sessionId);
      } catch {
        const restartOptions = downloadOptions ?? interruptedOptionsRef.current;
        if (restartOptions) {
          // (D2 spec) Definitive resume failure — full restart with a new
          // download, consistent with the session-expiry semantics.
          interruptedOptionsRef.current = null;
          pinDownloadIdentity({
            originTabId: liveTabIdRef.current,
            serverSessionId: null,
          });
          resolvedTerminalRef.current = null;
          setIsScraping(true);
          setDownloadOptions(restartOptions);
          setMessages((prev) => [...prev, { key: "status.scraping" }]);
          setServerModeState((prev) => ({
            ...prev,
            phase: "scraping",
            serverError: null,
          }));
        } else {
          // No options known to this panel (reopened after a restart) —
          // surface the failure and restore the card so Stop stays available.
          setPausedDownload({
            serverSessionId: sessionId,
            tabId,
            parked: true,
          });
          setMessages((prev) => [
            ...prev,
            { key: "status.pausedResumeFailed" },
          ]);
        }
      }
      return;
    }

    // Held pause: the live scraper lifts its wait (scraper-state §4 path).
    if (sessionId) setPollSessionId((prev) => prev ?? sessionId);
    await sendMessageToBackground(messageActions.SCRAPER_RESUME, { tabId });
  }, [pausedDownload, downloadOptions, pinDownloadIdentity]);

  const onStopPausedDownload = useCallback(async () => {
    const paused = pausedDownload;
    setIsPaused(false);
    setPausedDownload(null);
    setIsScraping(false);
    setIsScrapingLinkedPages(false);
    setServerModeState((prev) =>
      prev && prev.phase === "paused" ? { ...prev, phase: null } : prev,
    );
    if (paused?.parked && paused.serverSessionId) {
      // Parked stop — the background's SCRAPER_STOP case detects no live
      // scraper and finalizes the partial via the salvage path (§4).
      await sendMessageToBackground(messageActions.SCRAPER_STOP, {
        tabId: paused.tabId ?? downloadIdentityRef.current.originTabId,
        serverSessionId: paused.serverSessionId,
      });
      return;
    }
    // Held pause — the hook's stop path (pinned tab; live scraper handles).
    await stopScraping();
  }, [pausedDownload, stopScraping]);

  if (error) {
    return (
      <div className="p-6">
        <ErrorFallback error={error} resetErrorBoundary={resetError} />
      </div>
    );
  }

  return (
    <div className="p-6">
      {/* (D3) Advisory unreachable banner — non-blocking, Download stays
          enabled; a failed download surfaces the D2 error state instead. */}
      {serviceUnreachable && (
        <ServiceUnreachableBanner onRetry={() => void recheckServerHealth()} />
      )}
      {/* (extension-upgrade-cloud-mode-ux D4 / tasks 4.1 + 7.4) The
          disclosure renders FIRST; the announcement stays suppressed while
          the notice is pending or visible. The retired download-links line
          appears inside the notice, or as a standalone one-time banner
          once the notice was already acknowledged. */}
      <ServerProcessingNotice onVisibilityChange={setNoticeVisibility} />
      {noticeVisibility === "hidden" && <PagePocketAnnouncement />}
      <MainContent
        messages={messages}
        tabId={tabId}
        isScraping={isScraping}
        isScrapingLinkedPages={isScrapingLinkedPages}
        action={action}
        downloadResponse={downloadResponse}
        onClickStartDownload={onClickStartDownload}
        tabUrl={tabUrl}
        // (extension-upgrade-cloud-mode-ux D1 / task 1.1) The auth form is
        // opt-out-able and gated on a KNOWN `false` — never while the
        // initial auth check is unresolved (`undefined`), and never while
        // PagePocket is unreachable (authUnreachable → amber banner in the
        // Filter instead). See sidepanel/auth-gating.ts.
        showAuthForm={shouldShowAuthForm({
          cloudStorageEnabled,
          isAuthenticated,
          isScraping,
          authUnreachable,
        })}
        // (5.1) Hide the form on pages that cannot be downloaded
        tabSupported={tabSupported}
        // (D3) Unconfigured server URL — Download unavailable.
        serviceNotConfigured={serviceConfigured === false}
      />
      {cloudPreflightBlock && (
        <CloudPreflightCard
          reason={cloudPreflightBlock.reason}
          onDownloadZip={() => void onDownloadZipInstead()}
        />
      )}
      <DownloadStatus
        tabId={tabId}
        // (Fix 1 — D1) Controls (Pause/Resume — and Stop via the hook's
        // pinned targetRef) act on the download's OWN tab, not the
        // currently focused one. 0 = nothing pinned → component falls
        // back to the live tab.
        downloadOriginTabId={
          downloadIdentityRef.current.originTabId || undefined
        }
        isScraping={isScraping}
        isScrapingLinkedPages={isScrapingLinkedPages}
        isPaused={isPaused}
        action={action}
        downloadResponse={downloadResponse}
        onStopScraping={
          pausedDownload || serverModeState.phase === "paused"
            ? onStopPausedDownload
            : stopScraping
        }
        setIsPaused={setIsPaused}
        serverModeState={serverModeState}
        onRetryServer={() => {
          // Re-trigger download with same options — reset all server
          // session refs so a fresh session is created on retry.
          if (downloadOptions) {
            setDownloadResponse(null);
            setScrollAttempts(0);
            setIsScraping(true);
            setMessages((prev) => [...prev, { key: "status.scraping" }]);
            setServerModeState((prev) => ({
              ...prev,
              phase: "scraping",
              serverError: null,
            }));
          }
        }}
        onDownloadFromServer={async () => {
          if (serverModeState.serverDownloadUrl) {
            const { loadFilterOptions } =
              await import("./common/storage/filterStorage");
            const opts = await loadFilterOptions();
            chrome.downloads.download({
              url: serverModeState.serverDownloadUrl,
              saveAs: opts.alwaysAskWhereToSave ?? true,
            });
          }
        }}
        // (extension-upgrade-cloud-mode-ux D2) The local-fallback action was
        // removed — a failed download shows the Retry-only error state.
        interruptData={interruptData}
        // (multipage-download-fixes 5.6) Paused card — held or parked.
        pausedDownload={pausedDownload}
        onResumePaused={onResumePaused}
        // (Fix D.1) A live download shows "in progress" instead of the
        // Resume/Restart card.
        liveDownload={liveSessionId !== null}
        // (Round 9 — Fix B) Trusted progress from the liveness poll.
        liveProgress={liveProgress}
        onRestartDownload={async () => {
          setInterruptData(null);
          // If we have a server session ID, attempt resume
          if (interruptData?.serverSessionId) {
            // (Fix 2 — D2) Resume NEVER scrapes: no setIsScraping(true), so
            // Effect 1 never arms scrape() — no new server session, no
            // scrolling. beginResume() owns the single-fire gate: a rapid
            // double-click sends at most one RESUME_SERVER_DOWNLOAD, and
            // Effect 2 can never fire a START_DOWNLOAD for the resume run.
            if (!beginResume()) return;
            // (Fix 1 — D1) The resume continues the interrupted run's
            // session — pin its identity (origin tab from the checkpoint,
            // falling back to the current view) so resume-path pushes
            // (unscoped) and origin-tab-stamped terminals route here.
            pinDownloadIdentity({
              originTabId: interruptData.tabId ?? liveTabIdRef.current,
              serverSessionId: interruptData.serverSessionId,
            });
            resolvedTerminalRef.current = null;
            setMessages((prev) => [
              ...prev,
              { key: "status.reconnectingServer" },
            ]);
            // Uploading phase: the resumed download streams resources like a
            // fresh one — progress pushes arrive via the identity routing
            // (Fix 1) and the watchdog (Fix 3) covers a dead worker.
            setServerModeState((prev) => ({
              ...prev,
              phase: "uploading",
              serverError: null,
            }));
            try {
              const result = await sendMessageToBackground(
                messageActions.RESUME_SERVER_DOWNLOAD,
                {
                  serverSessionId: interruptData.serverSessionId,
                  tabUrl: interruptData.tabUrl,
                  phase: interruptData.phase,
                  resourceUrls: interruptData.resourceUrls,
                },
              );
              if (result?.fallback) {
                // Resume failed — fall through to full restart
                throw new Error(result.error || "Resume failed");
              }
              // (Fix 2 — D2) Dedicated resume status: the session is live
              // again — the live-download card plus the CHECK_DOWNLOAD_LIVE
              // poll track it until a terminal push resolves the run (the
              // old code flipped DOWNLOAD_DONE here, blanking the status
              // mid-download).
              sawLiveRef.current = false;
              downloadSettledRef.current = false;
              confirmPendingRef.current = false;
              setLiveSessionId(interruptData.serverSessionId);
              setPollSessionId(interruptData.serverSessionId);
              endResume();
            } catch {
              endResume();
              // Resume failed — fall back to a full restart: the ONLY path
              // from the resume flow into the scrape pipeline. It goes
              // through the normal single-run gate (the isScraping
              // false→true transition re-arms Effect 1's Fix A gate for
              // exactly one scrape run).
              // (Fix 2 — 2.3) downloadOptions was cleared by the interrupt
              // applier — re-read the snapshot captured before the clear.
              const restartOptions =
                downloadOptions ?? interruptedOptionsRef.current;
              if (restartOptions) {
                interruptedOptionsRef.current = null;
                // (Fix 1 — D1) The restart scrape creates a NEW session on
                // the current tab — re-pin the identity for it
                // (onDownloadStarted refines the session id).
                pinDownloadIdentity({
                  originTabId: liveTabIdRef.current,
                  serverSessionId: null,
                });
                resolvedTerminalRef.current = null;
                setIsScraping(true);
                setDownloadOptions(restartOptions);
                setMessages((prev) => [...prev, { key: "status.scraping" }]);
                setServerModeState((prev) => ({
                  ...prev,
                  phase: "scraping",
                  serverError: null,
                }));
              }
            }
          } else {
            // (Fix 1 — D1) Full restart without a session — same re-pin and
            // the same single-run gate (and the same 2.3 options re-read).
            const restartOptions =
              downloadOptions ?? interruptedOptionsRef.current;
            if (restartOptions) {
              interruptedOptionsRef.current = null;
              pinDownloadIdentity({
                originTabId: liveTabIdRef.current,
                serverSessionId: null,
              });
              resolvedTerminalRef.current = null;
              setIsScraping(true);
              setDownloadOptions(restartOptions);
              setMessages((prev) => [...prev, { key: "status.scraping" }]);
              setServerModeState((prev) => ({
                ...prev,
                phase: "scraping",
                serverError: null,
              }));
            }
          }
        }}
        onDismissInterrupt={() => {
          setInterruptData(null);
          setMessages([{ key: "status.connected" }]);
          // (Fix D.2 — dismiss scoping) Clear ONLY this session's checkpoint
          // so re-opening the panel doesn't show stale state. A checkpoint
          // without a session id requires the explicit all-flag; concurrent
          // downloads' checkpoints must never be wiped by one card's dismiss.
          sendMessageToBackground(
            messageActions.DISMISS_INTERRUPTED_DOWNLOAD,
            interruptData?.serverSessionId
              ? { serverSessionId: interruptData.serverSessionId }
              : { all: true },
          );
        }}
        cloudUploadState={cloudUploadState}
      />
      <DownloadComplete
        tabId={tabId}
        tabUrl={tabUrl}
        links={links}
        action={action}
        reset={reset}
        serverDownloadUrl={serverModeState.serverDownloadUrl}
        isSingleFile={serverModeState.isSingleFile}
        serverSessionId={serverModeState.serverSessionId}
        cloudUploadState={cloudUploadState}
        downloadReport={downloadReport}
        failedUploads={serverModeState.failedUploads}
        cloudNotice={serverModeState.cloudNotice}
      />
    </div>
  );
}

// mergeDownloadResponse function removed (moved to utils)

const root = createRoot(document.getElementById("root")!);

root.render(
  <React.StrictMode>
    <SidePanel />
  </React.StrictMode>,
);
