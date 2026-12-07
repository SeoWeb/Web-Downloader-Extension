# Design: extension-upgrade-cloud-mode-ux

## Context

The Chrome Web Store build (manifest `5.0.0.5`) was offline-only. Commit `144375e` ("remove local mode") removed the local pipeline. The rebuilt extension now always uses the server pipeline at build-time `VITE_SERVER_URL` (`.env:9` → `https://server.pagepocket.app`). The PagePocket cloud toggle only decides whether the server pushes the archive into the user's PagePocket account (`cloud-via-server` → _Cloud mode disabled_: the session is created without `pagepocketUserId`). The product owner confirmed the offline drop. This design covers what an auto-updated existing user runs into.

Verified current state (file:line at HEAD of `security-audit-fixes`):

1. **Auth-form lockout**
   - `src/components/PagePocketAnnouncement.tsx:25-29`: `handleGetStarted` calls `setCloudStorageEnabled(true)`.
   - `src/sidepanel.tsx:1265`: `showAuthForm={cloudStorageEnabled && !isAuthenticated && !isScraping}`.
   - `src/sidepanel/components/MainContent.tsx:55-58`: when `showAuthForm` is true, `<PagePocketAuth/>` replaces `<Filter/>`.
   - The only `PagePocketToggle` is inside the Filter's collapsed advanced section (`src/components/Filter.tsx:201`).
   - `src/components/PagePocketAuth.tsx` has no skip or disable control.
   - `isAuthenticated` starts as `undefined` (`src/stores/pagepocketStore.ts:57`). It stays undefined until `initializeFromStorage` finishes, which can include a refresh or `restorePersistedSession()` network call (`pagepocketStore.ts:233`, `:255`) bounded only by `CONTROL_CALL_TIMEOUT_MS = 60_000` (`src/background/pagepocket-client.ts:121`). `!undefined` is `true`, so the auth form shows for that whole window.
2. **Dead local fallback**
   - Background:
     - `src/background/download-core.ts:706` and `:1540` push `canFallback: true`.
     - `download-core.ts:1343` pushes `status.serverFallbackOffer`.
     - `download-core.ts:1571` (`finally`) clears the active session with `setActiveServerSession(tabId!, null)`.
   - Panel handler (`src/sidepanel.tsx:1319-1372`):
     - It sends `SERVER_FINALIZE_SESSION` with the panel's focused `tabId`. The background handler (`src/background/message.ts:820-831`) resolves `getActiveServerSessionId(tabId)`, which has already been cleared, and returns `{success:false, error:"No active server session"}`. The panel never checks this reply.
     - It then polls `SERVER_SESSION_STATUS` 60 × 2 s and swallows every failure.
   - `src/sidepanel/server-mode-state.ts:204-214` keeps `serverError` without `fallbackUrl`, so the fast path in `DownloadStatus` (`:426-436`) only fires through the prop route.
   - The UI still shows `status.localFallbackWarning` ("Falling back to local mode requires re-scraping…", `src/i18n/locales/en.json:255`) and `status.downloadLocally` (`en.json:254`), rendered at `DownloadStatus.tsx:466/:487`.
3. **Not configured or unreachable**
   - `serverClient.isConfigured` (`src/background/server-client.ts:511`) has no callers.
   - `assertConfigured()` (`server-client.ts:524-527`) throws `ServerUnavailableError("Server URL not configured")` from inside a running download.
   - `extension-server-settings` still specifies a "local-only mode" for empty `VITE_SERVER_URL` and a local fallback when the server is unreachable.
4. **Disclosure**
   - Page HTML and assets are now uploaded to the operator's server.
   - Asset fetches use a credential policy where same-site requests carry the user's cookies. `credentials: "omit"` applies only to cross-site requests (`src/background/urlUtils.ts:145`, commit `6a53283`). Content behind a session cookie can therefore reach the server.
   - The install welcome page opens only on `reason === "install"` (`background.js:18-33`), so updated users see nothing.
5. **Release**
   - `public/manifest.json:5` is `"version": "5.0.0.5"`, the same as the live build, so the store would reject it.
   - `minimum_chrome_version: "116"` (`manifest.json:6`) is new for store users.
6. **Toggle persistence**
   - `pagepocketStore.ts:61-69` writes `pagepocket_cloud_enabled` to `chrome.storage.session`, and `:209` reads it from there.
   - Keep-signed-in users stay authenticated after a browser restart (`restorePersistedSession`), but the toggle comes back `false`. Cloud saving silently stops.
   - The current `extension-cloud-toggle` spec already requires `chrome.storage.local`, so the code drifted from the spec.
7. **Orphans**
   - Before `144375e` the extension created the Dexie `WebsiteDownloaderDB` (`src/background/storage/database.ts`) and `StreamingDownloadsDB` (`src/utils/progressPersistence.ts`). Nothing deletes them now. The only live IndexedDB is `pagepocket-token-vault` (`src/background/token-vault.ts:29`), which must be preserved.
   - The `downloadLinks` preference is ignored (`download-core.ts:1103-1107`), as `simplify-scraping-options` decided ("drop silently — no migration").
8. **Sender validation**
   - `listenMessage` (`src/common/chrome.ts:105-112`) dispatches on `message.target` only and ignores `_sender`.
   - No `externally_connectable` key exists, so web pages cannot message the extension directly. Any extension context can, though, including a content script injected into a tab.
   - Verified: no in-repo tab context calls `chrome.runtime.sendMessage`. The only other runtime messaging is `chrome.runtime.connect` in `download-state.ts:161` (a keepalive port from an extension page) and the unused `useConnectListener.ts`.
9. **Google flow key**
   - `savePendingFlow`, `loadPendingFlow` and `clearPendingFlow` (`src/background/google-auth.ts:205-241`) all use one fixed key, `GOOGLE_AUTH_FLOW_KEY = "pagepocket_google_auth_flow"` (`:89`).
   - When a second flow starts, it overwrites the first. The first redirect then fails with `state_mismatch`, and its `finally` (`:313/:316`) clears the second flow's record.
10. **Hygiene**
    - `src/hooks/useConnectListener.ts` has no importers.
    - `src/config/constants.ts:1-2` (`API_URL`, `SOCKET_URL` → localhost) has no importers.
    - `src/background/cleanupHandlers.ts:104-111` registers `beforeunload` and `onSuspend`. Neither reliably fires for an MV3 service worker.
    - `console.log` counts:

      | File                     | Calls  |
      | ------------------------ | ------ |
      | `download-checkpoint.ts` | 7      |
      | `scraper-snapshot.ts`    | 3      |
      | `download-core.ts`       | 14     |
      | `cleanupHandlers.ts`     | 3      |
      | `linked-page-scraper.ts` | 4      |
      | **Total**                | **31** |

      17 of the 31 are new since the store build. No logger module or production stripping exists (`vite.config.ts` has neither `esbuild.drop` nor `pure`).

## Goals / Non-Goals

**Goals:**

- An updated user can always reach the download form and download without a PagePocket account.
- Every visible action works. No UI promises a local mode that no longer exists.
- Users learn, once and in plain language, that pages are processed on the operator's server.
- The update is store-acceptable and cleans up after the old version.
- Privileged background actions accept messages only from the extension's own pages.

**Non-Goals:**

- Re-introducing any offline or local pipeline.
- Changing the server pipeline, the cloud-binding protocol, or the asset credential policy.
- The paused or interrupted cards, the per-page counter and the merge wording. These belong to `multipage-download-fixes`.
- Support-channel or repo-link edits to the privacy page and the listing. These belong to `remove-github-links`.
- Editing the live Chrome Web Store console. That is an operator step, listed as a task.

## Decisions

### D1: The auth form is opt-out-able, and gated on a known `false`, not on falsy

- **Gating.** `showAuthForm` becomes `cloudStorageEnabled && isAuthenticated === false && !isScraping && !authUnreachable`.
- **While the state is unknown.** While `isAuthenticated === undefined`, the Filter renders with the toggle showing a "Checking sign-in…" status. The Download button stays enabled. If the user clicks Download before auth resolves, the click awaits the in-flight `initializeFromStorage` promise, up to a 5 s UI deadline. If the state is still unknown at the deadline, the download runs as a non-cloud (server ZIP) download, and the user sees a notice that the page was not saved to PagePocket.
- **Opt-out.** `PagePocketAuth` gains a secondary "Continue without PagePocket" button, which calls `setCloudStorageEnabled(false)`. The announcement's "Get started" still enables cloud, but the form it leads to can always be left.
- **Unreachable host.** If init or refresh fails with a transient error (network, timeout, 429 or 5xx, using the classification from `extension-auth-and-queue-reliability`; not a 400 or 401), the store sets `authUnreachable = true`. The panel then shows the Filter with a non-blocking amber banner: "PagePocket is unreachable — downloads will be saved as ZIP only. Retry". The banner's Retry re-runs init.

_Alternatives considered:_

- _Move the toggle out of the collapsed section only._ This does not help, because the toggle lives inside the Filter that the auth form replaces.
- _Remove "Get started" from the announcement._ This loses the onboarding funnel. An opt-out on the form fixes the actual lockout.
- _Block downloads until auth resolves._ This brings back a stall of up to 60 s, which is the bug being fixed.

### D2: Delete the fallback outright, and keep one honest error state with Retry

- **Removed.** `onDownloadLocally` (`sidepanel.tsx:1319-1372`), the `canFallback`, `fallbackUrl` and `onDownloadLocally` props of `DownloadStatus` and its fallback block (`:422-436`, `:466`, `:487`), `serverError.canFallback` (`server-mode-state.ts:82`, `:211`, `:225`), the `status.serverFallbackOffer` case (`server-mode-state.ts:218`, `downloadRouting.ts:84`), and the emissions at `download-core.ts:706`, `:1340-1345` and `:1540-1541`.
- **Kept.** The `lookupFallbackUrl` helper stays, renamed to `lookupSessionArtifact`. Partial-archive salvage (`download-core.ts:500-515`) and the archive-integrity warning (`:404`) still depend on it.
- **Removed strings.** `status.downloadLocally`, `status.localFallbackWarning` and `status.serverFallbackOffer` are deleted from all locales.
- **New error state.** The error state shows the reason-specific message (`serverUnavailable`, `assemblyTimeout`, `assemblyFailed`, `authFailed`), one Retry button (the existing `onRetryServer`), and a one-line explanation that the page is processed on the server.

_Alternatives considered:_

- _Repair the fallback to fetch the server ZIP._ The server has just failed, so there is nothing reliable to fetch. A real deliverable after a stop is already covered by the _Partial-archive retrieval on stopped downloads_ requirement.
- _Keep the button and relabel it._ It would still be dead code behind an unverified session lookup.

### D3: Not configured fails the build, and unreachable gets a pre-flight check

- **Build guard.** `vite.config.ts` throws in `mode === "production"` when `VITE_SERVER_URL` is empty. The store build therefore cannot ship unconfigured.
- **Runtime check.** For dev and test builds, the panel reads `serverClient.isConfigured`, exposed through the existing `SERVER_HEALTH_CHECK` reply. When it is `false`, the panel renders a "Download service not configured" state with Download disabled.
- **Pre-flight.** When the panel opens, it sends `SERVER_HEALTH_CHECK` once (`message.ts:895` → `checkHealth`). A failure shows an "unreachable" banner with Retry. Download stays enabled, because the health probe is advisory. If the download itself then fails, the D2 error state applies.

### D4: The disclosure is an in-panel notice keyed by a version, not a reopened welcome tab

- **Notice.** A `ServerProcessingNotice` modal renders before the PagePocket announcement and suppresses it until acknowledged. It shows when `chrome.storage.local["server_processing_notice_ack"]` is lower than `SERVER_NOTICE_VERSION = 1`.
- **Content.** It explains that:
  - the page's HTML, images, styles and documents are uploaded to the operator's server (host taken from `VITE_SERVER_URL`) to build the archive;
  - same-site assets are fetched with the user's cookies for that site, so signed-in content can be included;
  - how long ZIP-only session data stays on the server (wording taken from the server's actual retention policy; see Open Questions);
  - the privacy policy has more detail.
- **Actions.** "Got it" stores the version. A link opens the privacy policy.
- **Install and update.** Fresh installs see the notice on first panel open; the welcome page may also mention it. On update, `onInstalled` does not open any tab (the _Updated installs are not nagged_ scenario still holds). Updated users see the notice the first time they open the panel.

_Alternative considered:_ opening the welcome page on update. This was rejected because it contradicts the existing onboarding requirement and is more intrusive than a one-time panel notice.

### D5: The toggle moves back to `chrome.storage.local`

- **Storage.** `setCloudStorageEnabled` writes to `chrome.storage.local`, and `initializeFromStorage` reads it from there.
- **One-time migration.** If `chrome.storage.session` holds the key and local does not, copy it to local and remove the session copy.
- **Security.** The value is a non-sensitive boolean. `extension-security-hardening` → _Auth tokens live in session storage_ restricts only tokens, the API key and the binding, so no conflict.
- **Restart behavior.** A restored-ON toggle for a non-keep-signed-in user resolves to `isAuthenticated === false`. That user gets the auth form, which can now be dismissed (D1), so this is not a lockout.

_Alternative considered:_ keeping session storage and notifying the user after a restart. That adds UI to compensate for a storage choice the spec never asked for.

### D6: Update cleanup runs in `onInstalled` with reason `update`

- **Listener.** A new listener in `background.js` handles `details.reason === "update"`. It calls `indexedDB.deleteDatabase` for `WebsiteDownloaderDB` and `StreamingDownloadsDB` only, using an explicit allowlist and never enumerating databases. `pagepocket-token-vault` is never touched.
- **Error handling.** Each deletion is awaited in its own try/catch. `onblocked` is logged and ignored.
- **`downloadLinks` normalization.** In the same pass, stored filter options with `downloadLinks:true` are rewritten to `false`. When `downloadLinksFullScraping` is not already true, the code sets `legacy_download_links_notice = true`. The disclosure notice (D4) then appends one line: "The 'Download linked pages (simple)' option was retired — use 'Download full website' instead."
- **Relation to `simplify-scraping-options`.** This does not reverse that change's "no migration" decision. The behavior stays inert; this pass only tells the user and clears the stale value. See Open Questions.

### D7: Sender validation lives centrally in `listenMessage`, with deny-by-default for tab senders

- **Signature.** `listenMessage` gains a `sender` parameter.
- **Foreign senders.** It drops any message where `sender.id !== chrome.runtime.id` and answers `{success:false, error:"forbidden"}`.
- **Tab senders.** A sender with `sender.tab` set (a content-script context) is rejected for every action except an explicit `TAB_SENDER_ALLOWED_ACTIONS` set, which is empty today because no in-repo tab context sends messages.
- **Privileged actions.** These must come from an extension page whose `sender.url` starts with `chrome.runtime.getURL("")`. They are listed in one exported constant so tests pin them:
  - `SERVER_DELETE_SESSION`, `GOOGLE_SIGN_IN`, `RESUME_SERVER_DOWNLOAD`
  - `START_DOWNLOAD`, `SERVER_CREATE_SESSION`, `SERVER_FINALIZE_SESSION`, `SERVER_UPLOAD_*`
  - `SCRAPER_RESUME_FROM_PARK`, `DISMISS_INTERRUPTED_DOWNLOAD`
  - the token-acquisition action added by `extension-auth-and-queue-reliability`, once it lands

_Alternative considered:_ checks inside each handler. That is easy to miss when a new action is added. A central check is testable in one place.

### D8: Pending Google flows are keyed by `state`

- **Storage key.** `savePendingFlow` stores under `pagepocket_google_auth_flow:<state>`. `loadPendingFlow(state)` and `clearPendingFlow(state)` take the `state` that `launchGoogleAuthFlow` generated.
- **Redirect validation.** The redirect is still validated against the stored record. The lookup uses the `state` from the redirect URL, and the record must match it.
- **TTL cleanup.** A sweep on each new flow removes `pagepocket_google_auth_flow:*` entries older than `GOOGLE_AUTH_FLOW_TTL_MS`.
- **Concurrent attempts.** In the store, `googleLogin` becomes single-flight per panel, which prevents accidental double clicks. Concurrency across panels is handled by the per-state keys.

### D9: Hygiene

- Delete `src/hooks/useConnectListener.ts` and `src/config/constants.ts` lines 1-2. Delete the file if it becomes empty.
- Remove the `beforeunload` and `onSuspend` listeners (`cleanupHandlers.ts:103-111`). The once-per-lifetime startup cleanup and the alarms already cover recovery.
- Add `src/common/logger.ts` (`debug`, `info`, `warn`, `error`, with `debug`/`info` as no-ops when `import.meta.env.PROD`). Replace `console.log` in the five background files with `logger.debug`.
- Add `esbuild: { pure: ["console.log", "console.debug"] }` for production builds as a backstop.

## Risks / Trade-offs

- **[Risk]** Users who click Download during the "checking sign-in" window get a ZIP instead of a cloud save. → **Mitigation:** a 5 s await on the in-flight init, plus an explicit "not saved to PagePocket" notice when the deadline passes.
- **[Risk]** A too-strict sender check could break a legitimate internal path, for example the welcome page. → **Mitigation:** extension pages are always allowed for non-privileged actions, and the unit tests exercise every action with a panel sender.
- **[Risk]** `deleteDatabase` can be blocked if an old open connection survives the update. → **Mitigation:** service-worker update kills old contexts. A blocked deletion is logged and retried on the next `onStartup` (via the same idempotent helper).
- **[Trade-off]** Removing the fallback removes an action that occasionally rescued a run when the URL fast path worked. Partial-archive retrieval and Retry cover the legitimate cases.
- **[Risk]** Existing users leave because the offline mode is gone. This is a product decision. The disclosure notice and release notes make the change visible rather than silent.

## Migration Plan

1. Land code, tests and locale changes. Merge after `remove-github-links` has merged, so the privacy-page and listing edits do not conflict.
2. Bump `public/manifest.json` above `5.0.0.5` (proposed `5.1.0.0`). Write release notes covering server processing, the dropped offline mode, the Chrome 116 minimum and the retired simple-links option.
3. Deploy the updated privacy policy (frontend) **before** the store submission. Update the Chrome Web Store listing description and the privacy-practices disclosures in the same submission.
4. **Rollback:** the store does not support version downgrade. A rollback means republishing the previous code with a higher version number. The update cleanup is idempotent and deletes only data the old offline build no longer needs after an update.

## Open Questions

- Should the `downloadLinks` notice (D6) ship at all, given that `simplify-scraping-options` chose a silent drop? The default in this design is yes, as one appended line, because offline-era users are the ones affected. The product owner should confirm.
- The exact retention wording in the disclosure (D4) must match the server's actual session-retention policy. Confirm the value with the operator before translating.
- The final version string (`5.1.0.0` vs `5.0.1.0`) is up to the release owner.
