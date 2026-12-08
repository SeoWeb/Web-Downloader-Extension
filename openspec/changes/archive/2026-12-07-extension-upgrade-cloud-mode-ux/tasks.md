# Tasks: extension-upgrade-cloud-mode-ux

## 1. Cloud sign-in never locks out the download form (HIGH)

- [x] 1.1 In `src/sidepanel.tsx:1265`, change `showAuthForm` to `cloudStorageEnabled && isAuthenticated === false && !isScraping && !authUnreachable` (design D1)
- [x] 1.2 In `src/stores/pagepocketStore.ts`, add an `authUnreachable` state:
  - Set it when `initializeFromStorage` (`:196-260`) refresh or restore fails with a transient error. Reuse the transient-versus-definitive classification from `extension-auth-and-queue-reliability` when it has landed. A 400 or 401 must not set it.
  - Add a `retryAuthInit()` action that clears it and re-runs initialization.
  - Expose the in-flight init promise so callers can await it.
- [x] 1.3 In `src/components/PagePocketAuth.tsx`, add a secondary "Continue without PagePocket" button that calls `setCloudStorageEnabled(false)`. Add the i18n key `pagepocketAuth.continueWithout`.
- [x] 1.4 In the Filter/`PagePocketToggle`, show a "Checking sign-in…" status while `isAuthenticated === undefined`. Show a non-blocking amber "PagePocket unreachable — downloads saved as ZIP only" banner with Retry when `authUnreachable` is set.
- [x] 1.5 In `onClickStartDownload` (`src/sidepanel.tsx`): when cloud is ON and auth is unresolved, await the init promise for up to 5 s. If it is still unresolved, proceed without cloud and push a one-line "not saved to PagePocket" notice.
- [x] 1.6 Confirm that `PagePocketAnnouncement.handleGetStarted` (`src/components/PagePocketAnnouncement.tsx:25-29`) needs no change beyond the D1 gating. Add a code comment pointing to the opt-out.
- [x] 1.7 Vitest regression tests (new `tests/unit/sidepanel-auth-gating.test.tsx`; extend `tests/unit/pagepocket-store-init.test.ts`):
  - (a) Cloud ON with `isAuthenticated: undefined` renders the Filter, not the auth form.
  - (b) Cloud ON with `isAuthenticated: false` renders the auth form, and clicking "Continue without PagePocket" turns cloud OFF and renders the Filter.
  - (c) "Get started" followed by the auth form leaves the download form reachable in one click.
  - (d) A network error during refresh sets `authUnreachable` and renders the Filter with the banner. A 401 does not set it.

## 2. Remove the dead local fallback and add an honest server-error state (HIGH)

- [x] 2.1 Delete the `onDownloadLocally` handler (`src/sidepanel.tsx:1316-1372`) and its prop wiring
- [x] 2.2 In `src/sidepanel/components/DownloadStatus.tsx`:
  - Remove the `fallbackUrl`, `canFallback` and `onDownloadLocally` props (`:123-140`, `:228-229`).
  - Remove `showLocalFallback` and `handleDownloadLocally` (`:422-436`) and the rendered warning and button (`:466`, `:487`).
  - Keep the reason-specific message and the Retry button.
- [x] 2.3 In `src/sidepanel/server-mode-state.ts`, drop `canFallback` from `serverError` (`:82`, `:211`, `:225`) and delete the `status.serverFallbackOffer` case (`:218`). Remove `status.serverFallbackOffer` from `src/sidepanel/utils/downloadRouting.ts:84`.
- [x] 2.4 In `src/background/download-core.ts`:
  - Remove `canFallback: true` at `:706` and `:1540` and `fallbackUrl` at `:1535-1541`.
  - Make the `downloadWithFallback` callback (`:1336-1348`) a no-op that returns `false`, with no `serverFallbackOffer` push.
  - Rename `lookupFallbackUrl` (`:376`) to `lookupSessionArtifact`. It is kept for salvage (`:404`, `:515`).
- [x] 2.5 Remove the `status.downloadLocally`, `status.localFallbackWarning` and `status.serverFallbackOffer` keys from all 45 `src/i18n/locales/*.json`. Add `status.serverProcessedHint` ("Pages are processed on the PagePocket server — try again in a moment."). Run the locale-coverage test.
- [x] 2.6 Update the fallback assertions in `tests/unit/server-mode-state.test.ts` and `tests/e2e/ui-smoke.test.cjs`
- [x] 2.7 Vitest regression tests (new `tests/unit/download-status-server-error.test.tsx`):
  - (a) Each server-error reason renders its message and a Retry button, and no "Download locally" text or local-mode warning.
  - (b) A `status.serverError` push with legacy `canFallback: true` still renders Retry only.
  - (c) The `download-core` server-error pushes carry no `canFallback` key.

## 3. Server not-configured and unreachable states

- [x] 3.1 In `vite.config.ts`, throw during a `production` build when `VITE_SERVER_URL` is empty
- [x] 3.2 Extend the `SERVER_HEALTH_CHECK` reply (`src/background/message.ts:895`) with `configured: serverClient.isConfigured` (`src/background/server-client.ts:511`). An unconfigured client returns `{success:false, configured:false}` without calling the network.
- [x] 3.3 On panel open, run one health check:
  - `configured:false` renders a "Download service not configured" state with Download disabled.
  - A failure renders a non-blocking "Download service unreachable" banner with Retry.
- [x] 3.4 Add the i18n keys `status.serviceNotConfigured` and `status.serviceUnreachable` to all locales
- [x] 3.5 Unit tests: the panel renders the not-configured state when `configured:false`, and the unreachable banner plus Retry when the health check fails

## 4. Server-processing disclosure, store listing and privacy policy

- [x] 4.1 Create `src/components/ServerProcessingNotice.tsx` (design D4):
  - Show it when `chrome.storage.local.server_processing_notice_ack < SERVER_NOTICE_VERSION` (1).
  - Render it before the `PagePocketAnnouncement` and suppress the announcement until it is acknowledged.
  - Name the host derived from `VITE_SERVER_URL`.
  - Link to `https://pagepocket.app/privacy`.
- [x] 4.2 Add the notice strings to `en.json`: body text (HTML and assets uploaded, same-site cookies used for asset fetches, retention, privacy link) and the "Got it" button. Add English fallbacks to all other locales. Confirm the retention wording with the operator (design Open Questions).
- [x] 4.3 Leave `background.js:18-33` unchanged for updates (no tab on update). Optionally add one disclosure paragraph to the welcome page (`src/components/welcome/index.tsx`).
- [x] 4.4 Unit tests: the notice shows when there is no ack, hides after "Got it", reappears when the version is raised, and the announcement stays hidden until the notice is acknowledged
- [x] 4.5 Update the Chrome Web Store listing source text `description/en.md`:
  - State that pages are processed on the PagePocket server.
  - Remove or qualify the offline-only phrasing (offline _copies_ are still produced as ZIPs).
  - Sync the other `description/*.md` files.
  - Sequence this after `remove-github-links` task 2.x, which edits the same files.
- [ ] 4.6 Update the privacy policy (`pagepocket/frontend/src/app/(marketing)/privacy/page.tsx`):
  - Describe the upload of page HTML and assets to the operator's server, cookie-authenticated same-site asset fetches, retention, and the purpose (archive assembly).
  - Coordinate with `remove-github-links` task 2.5 (same file, different section).
- [x] 4.7 Operator step: in the Chrome Web Store console, update the privacy-practices data-usage disclosures ("Website content") and paste the updated description. Deploy the privacy page **before** submitting the package.

## 5. Release: version and notes

- [x] 5.1 Bump `public/manifest.json:5` from `5.0.0.5` to a higher version (proposed `5.1.0.0`, confirm with the release owner)
- [x] 5.2 Write the release notes. Cover:
  - Downloads are now processed on the PagePocket server, and the offline-only mode is removed.
  - Chrome 116 or newer is required (`minimum_chrome_version`, `manifest.json:6`).
  - The simple linked-pages option is retired.
  - The PagePocket cloud account is optional.
- [x] 5.3 Pre-submission check: a production build fails without `VITE_SERVER_URL` and succeeds with it, and the built `manifest.json` carries the new version

## 6. Cloud toggle persistence

- [x] 6.1 In `src/stores/pagepocketStore.ts:61-69`, write `PAGEPOCKET_CLOUD_ENABLED_KEY` to `chrome.storage.local`. At `:209`, read it from `chrome.storage.local` and keep reading `PAGEPOCKET_AUTH_STORAGE_KEY` from session.
- [x] 6.2 Add a one-time migration: if the key exists in `chrome.storage.session` but not in local, copy it to local and remove the session copy
- [x] 6.3 Make sure `logout` and `clearAuth` do not clear the toggle. The toggle is a preference, not auth state, so behavior stays the same.
- [x] 6.4 Vitest regression tests (extend `tests/unit/pagepocket-store-init.test.ts`):
  - (a) `setCloudStorageEnabled(true)` writes to `chrome.storage.local`, not session.
  - (b) A simulated browser restart (session cleared, local kept, keep-signed-in restore succeeds) initializes with `cloudStorageEnabled: true` and `isAuthenticated: true`.
  - (c) A session-only legacy value is migrated to local.

## 7. Upgrade cleanup

- [x] 7.1 Add `src/background/legacy-cleanup.ts` with `cleanupLegacyLocalData()`:
  - Run `indexedDB.deleteDatabase` for exactly `WebsiteDownloaderDB` and `StreamingDownloadsDB`, each awaited with its own try/catch and `onblocked` logged.
  - Never touch `pagepocket-token-vault` (`src/background/token-vault.ts:29`).
- [x] 7.2 In the same helper, normalize the stored filter options: `downloadLinks: true` becomes `false`. When `downloadLinksFullScraping` was false, set `legacy_download_links_notice: true` in `chrome.storage.local`. This references the inert-key decision in `simplify-scraping-options` and does not change it.
- [x] 7.3 Register `chrome.runtime.onInstalled` with `reason === "update"` in `background.js` (next to `:15-33`) to call the helper. Retry the database deletion on the next `onStartup` if it was blocked (idempotent).
- [x] 7.4 When `legacy_download_links_notice` is set, show one extra line in the disclosure notice (or a standalone one-time toast if the notice was already acknowledged), then clear the flag
- [x] 7.5 Unit tests: on update, the deletes are called for exactly the two names; on install, nothing runs; a failing delete does not throw; `downloadLinks` is normalized and the flag is set only when full scraping was off

## 8. Runtime message sender validation

- [x] 8.1 In `src/common/chrome.ts:105-112`:
  - Pass `sender` into the `listenMessage` guard.
  - Reject `sender.id !== chrome.runtime.id`.
  - Reject `sender.tab` senders unless the action is in `TAB_SENDER_ALLOWED_ACTIONS` (empty).
  - Reply `{success:false, error:"forbidden"}` without invoking the callback.
- [x] 8.2 Export `PRIVILEGED_ACTIONS` from `src/common/message.ts`: `SERVER_DELETE_SESSION`, `GOOGLE_SIGN_IN`, `RESUME_SERVER_DOWNLOAD`, `START_DOWNLOAD`, `SERVER_CREATE_SESSION`, `SERVER_FINALIZE_SESSION`, `SERVER_UPLOAD_HTML_CHUNK`, `SERVER_UPLOAD_RESOURCE`, `SERVER_UPLOAD_CONTENT`, `SCRAPER_RESUME_FROM_PARK`, `DISMISS_INTERRUPTED_DOWNLOAD`, plus the token-acquisition action from `extension-auth-and-queue-reliability` if it has landed. Require `sender.url?.startsWith(chrome.runtime.getURL(""))` for these.
- [x] 8.3 Confirm that the panel-side listener (`src/sidepanel/hooks/useMessageListener.ts:11`) and the `download-keepalive` port (`src/background/download-state.ts:161`) still work. Panel messages come from the service worker, which is an extension context.
- [x] 8.4 Vitest regression tests (new `tests/unit/listen-message-sender.test.ts`):
  - (a) A side-panel sender for every action in `messageActions` reaches the callback.
  - (b) A foreign `sender.id` is rejected for all actions.
  - (c) A `sender.tab` sender is rejected for `SERVER_DELETE_SESSION`, `GOOGLE_SIGN_IN` and `RESUME_SERVER_DOWNLOAD`, and for an arbitrary non-allowlisted action.
  - (d) A privileged action from a same-id sender with a non-extension `sender.url` is rejected.

## 9. Concurrent Google sign-in isolation

- [x] 9.1 In `src/background/google-auth.ts:89` and `:205-241`:
  - Key the pending flows as `${GOOGLE_AUTH_FLOW_KEY}:${state}`.
  - Change `loadPendingFlow(state)` and `clearPendingFlow(state)` to take the state.
  - Read `state` from the redirect URL before the lookup.
  - Sweep TTL-expired `pagepocket_google_auth_flow:*` entries when a flow starts.
- [x] 9.2 Make `googleLogin` in `pagepocketStore.ts` single-flight per panel
- [x] 9.3 Extend `tests/unit/google-auth.test.ts`:
  - Two overlapping flows both validate against their own state.
  - Clearing A leaves B.
  - Stale entries are swept.

## 10. Hygiene (low)

- [x] 10.1 Delete the unused `src/hooks/useConnectListener.ts`
- [x] 10.2 Delete the unused `API_URL` and `SOCKET_URL` (`src/config/constants.ts:1-2`). Remove the file if it becomes empty.
- [x] 10.3 Remove the `beforeunload` and `onSuspend` emergency-cleanup listeners (`src/background/cleanupHandlers.ts:103-111`). Make sure `cleanup-warm-restart` and `cleanup-alarms` tests still pass.
- [x] 10.4 Add `src/common/logger.ts` (`debug` and `info` are no-ops in production). Replace `console.log` in these files with `logger.debug`:

  | File                                    | `console.log` calls |
  | --------------------------------------- | ------------------- |
  | `src/background/download-checkpoint.ts` | 7                   |
  | `src/background/scraper-snapshot.ts`    | 3                   |
  | `src/background/download-core.ts`       | 14                  |
  | `src/background/cleanupHandlers.ts`     | 3                   |
  | `src/background/linked-page-scraper.ts` | 4                   |
  | **Total**                               | **31**              |

  Add `esbuild.pure: ["console.log","console.debug"]` for production in `vite.config.ts`.

## 11. Verification

- [x] 11.1 `npx vitest run` green (including the new suites from 1.7, 2.7, 6.4, 8.4 and the locale-coverage test), and `npx tsc --noEmit` clean
- [x] 11.2 Manual upgrade test:
  1. Install the store build 5.0.0.5 and run one offline download.
  2. Load the new build as an update.
  3. Verify that the disclosure notice shows once, the legacy databases are gone (DevTools → Application → IndexedDB), the download form is reachable after "Get started", and a server error shows Retry only.
- [x] 11.3 Manual restart test: sign in with keep-signed-in, enable cloud, restart Chrome, and verify that the toggle is still ON and the next download lands in PagePocket
- [x] 11.4 `openspec validate extension-upgrade-cloud-mode-ux --strict` passes
