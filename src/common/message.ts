export type MessageAction =
  | "PANEL_MESSAGE"
  | "START_SCROLL"
  | "DOWNLOAD_DONE"
  | "DOWNLOAD_COMPLETE"
  | "DOWNLOAD_FAILED"
  | "DOWNLOAD_CANCELLED"
  | "START_DOWNLOAD"
  | "CHECK_ONLINE_STATUS"
  | "INITIALIZE_DIFFERENTIAL_SCRAPING"
  | "SCROLL_AND_EXTRACT_DIFF"
  | "SCRAPER_PAUSE"
  | "SCRAPER_RESUME"
  | "SCRAPER_STOP"
  // (multipage-download-fixes D2 / task 4.5) Resume a PARKED download —
  // re-spawn the linked-page scraper from the persisted pause snapshot.
  | "SCRAPER_RESUME_FROM_PARK"
  | "PANEL_PING"
  // Server-mode message actions (task 13.1)
  | "SERVER_CREATE_SESSION"
  | "SERVER_UPLOAD_HTML_CHUNK"
  | "SERVER_SCRAPE_COMPLETE"
  | "SERVER_UPLOAD_RESOURCE"
  | "SERVER_UPLOAD_CONTENT"
  | "SERVER_FINALIZE_SESSION"
  | "SERVER_SESSION_STATUS"
  | "SERVER_DELETE_SESSION"
  | "SERVER_HEALTH_CHECK"
  | "DOWNLOAD_INTERRUPTED"
  | "CHECK_INTERRUPTED_DOWNLOAD"
  | "RESUME_SERVER_DOWNLOAD"
  | "DISMISS_INTERRUPTED_DOWNLOAD"
  // (Fix D.1) Liveness query: is a download currently running for a session?
  | "CHECK_DOWNLOAD_LIVE"
  // PagePocket cloud upload message actions
  | "PAGEPOCKET_UPLOAD_START"
  | "PAGEPOCKET_UPLOAD_PROGRESS"
  | "PAGEPOCKET_UPLOAD_COMPLETE"
  // (storage-full handling) Pre-flight: may this tab's cloud download start?
  | "PAGEPOCKET_PREFLIGHT"
  // (storage-full handling) "Download as ZIP instead": run this tab's next
  // download as a normal (non-cloud) server ZIP download.
  | "PAGEPOCKET_DOWNLOAD_AS_ZIP"
  // (google-sign-in-via-background) Run the Google PKCE sign-in flow in the
  // background service worker — chrome.identity is unreliable from a side
  // panel, and the background owns all chrome.* plumbing.
  | "GOOGLE_SIGN_IN"
  // (extension-auth-and-queue-reliability D1 / task 1.1) Ask the service
  // worker — the single refresh owner — for a valid PagePocket access
  // token. Payload `{ forceRefresh?: boolean }`; the reply is
  // `{ accessToken, expiresAt, user }` or `{ error: "auth" | "transient",
  // message }`. The panel never calls /api/v1/auth/refresh itself.
  | "PAGEPOCKET_GET_ACCESS_TOKEN";

/**
 * (extension-upgrade-cloud-mode-ux D7 / task 8.2) Actions that mutate
 * download, server-session or identity state. The central sender guard in
 * `listenMessage` (src/common/chrome.ts) accepts these ONLY from senders
 * inside this extension's own pages — `sender.url` must start with
 * `chrome.runtime.getURL("")`. Messages pushed by the service worker itself
 * carry no `sender.url`, so they may only ever carry non-privileged status
 * actions (PANEL_MESSAGE, DOWNLOAD_*, PAGEPOCKET_UPLOAD_*), never these.
 *
 * Kept as a Set so actions can be appended as they appear: the
 * token-acquisition action from `extension-auth-and-queue-reliability`
 * belongs here once that change lands.
 */
export const PRIVILEGED_ACTIONS: ReadonlySet<MessageAction> =
  new Set<MessageAction>([
    "SERVER_DELETE_SESSION",
    "GOOGLE_SIGN_IN",
    "RESUME_SERVER_DOWNLOAD",
    "START_DOWNLOAD",
    "SERVER_CREATE_SESSION",
    "SERVER_FINALIZE_SESSION",
    "SERVER_UPLOAD_HTML_CHUNK",
    "SERVER_UPLOAD_RESOURCE",
    "SERVER_UPLOAD_CONTENT",
    "SCRAPER_RESUME_FROM_PARK",
    "DISMISS_INTERRUPTED_DOWNLOAD",
    // (extension-auth-and-queue-reliability D1 / task 1.1) The access token
    // is handed out to THIS extension's pages only — a content script or
    // foreign extension must never be able to ask for it.
    "PAGEPOCKET_GET_ACCESS_TOKEN",
    "PAGEPOCKET_PREFLIGHT",
    "PAGEPOCKET_DOWNLOAD_AS_ZIP",
  ]);

export const messageActions: Record<MessageAction, MessageAction> = {
  PANEL_MESSAGE: "PANEL_MESSAGE",
  START_SCROLL: "START_SCROLL",
  DOWNLOAD_DONE: "DOWNLOAD_DONE",
  DOWNLOAD_COMPLETE: "DOWNLOAD_COMPLETE",
  DOWNLOAD_FAILED: "DOWNLOAD_FAILED",
  DOWNLOAD_CANCELLED: "DOWNLOAD_CANCELLED",
  START_DOWNLOAD: "START_DOWNLOAD",
  CHECK_ONLINE_STATUS: "CHECK_ONLINE_STATUS",
  INITIALIZE_DIFFERENTIAL_SCRAPING: "INITIALIZE_DIFFERENTIAL_SCRAPING",
  SCROLL_AND_EXTRACT_DIFF: "SCROLL_AND_EXTRACT_DIFF",
  SCRAPER_PAUSE: "SCRAPER_PAUSE",
  SCRAPER_RESUME: "SCRAPER_RESUME",
  SCRAPER_STOP: "SCRAPER_STOP",
  // (multipage-download-fixes D2 / task 4.5)
  SCRAPER_RESUME_FROM_PARK: "SCRAPER_RESUME_FROM_PARK",
  PANEL_PING: "PANEL_PING",
  // Server-mode message actions (task 13.1)
  SERVER_CREATE_SESSION: "SERVER_CREATE_SESSION",
  SERVER_UPLOAD_HTML_CHUNK: "SERVER_UPLOAD_HTML_CHUNK",
  SERVER_SCRAPE_COMPLETE: "SERVER_SCRAPE_COMPLETE",
  SERVER_UPLOAD_RESOURCE: "SERVER_UPLOAD_RESOURCE",
  SERVER_UPLOAD_CONTENT: "SERVER_UPLOAD_CONTENT",
  SERVER_FINALIZE_SESSION: "SERVER_FINALIZE_SESSION",
  SERVER_SESSION_STATUS: "SERVER_SESSION_STATUS",
  SERVER_DELETE_SESSION: "SERVER_DELETE_SESSION",
  SERVER_HEALTH_CHECK: "SERVER_HEALTH_CHECK",
  DOWNLOAD_INTERRUPTED: "DOWNLOAD_INTERRUPTED",
  CHECK_INTERRUPTED_DOWNLOAD: "CHECK_INTERRUPTED_DOWNLOAD",
  RESUME_SERVER_DOWNLOAD: "RESUME_SERVER_DOWNLOAD",
  DISMISS_INTERRUPTED_DOWNLOAD: "DISMISS_INTERRUPTED_DOWNLOAD",
  // (Fix D.1) Liveness query
  CHECK_DOWNLOAD_LIVE: "CHECK_DOWNLOAD_LIVE",
  // PagePocket cloud upload message actions
  PAGEPOCKET_UPLOAD_START: "PAGEPOCKET_UPLOAD_START",
  PAGEPOCKET_UPLOAD_PROGRESS: "PAGEPOCKET_UPLOAD_PROGRESS",
  PAGEPOCKET_UPLOAD_COMPLETE: "PAGEPOCKET_UPLOAD_COMPLETE",
  PAGEPOCKET_PREFLIGHT: "PAGEPOCKET_PREFLIGHT",
  PAGEPOCKET_DOWNLOAD_AS_ZIP: "PAGEPOCKET_DOWNLOAD_AS_ZIP",
  // (google-sign-in-via-background)
  GOOGLE_SIGN_IN: "GOOGLE_SIGN_IN",
  // (extension-auth-and-queue-reliability D1 / task 1.1)
  PAGEPOCKET_GET_ACCESS_TOKEN: "PAGEPOCKET_GET_ACCESS_TOKEN",
};
