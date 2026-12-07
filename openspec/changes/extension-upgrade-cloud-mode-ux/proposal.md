# Proposal: extension-upgrade-cloud-mode-ux

## Why

The store-live extension (manifest 5.0.0.5, built from the 3.0.3.5-era offline pipeline) downloaded pages entirely on the user's machine. This release deliberately drops offline/local download (commit `144375e` "remove local mode", confirmed as planned by the product owner): every download now goes through the operator's server at build-time `VITE_SERVER_URL` (`https://server.pagepocket.app`). Existing users will be auto-updated into that model. A pre-release review found that the upgrade path has defects that can lock users out of the download form, offer actions that cannot work, change data flows without telling users, and leave legacy state behind. These have to be fixed before the update ships to the store.

## What Changes

- **Cloud sign-in can never lock users out of downloading.** Clicking "Get started" on the PagePocket announcement sets `cloudStorageEnabled=true`. The side panel then swaps the whole download form, including the only cloud toggle, for a login form that has no skip or disable option. The same thing happens while the auth state is still unknown, for up to the 60 s control-call timeout. The login form gains a "Continue without PagePocket" action. The panel stops gating on an unknown auth state. An unreachable PagePocket host degrades to a non-blocking notice.
- **Remove the dead "Download locally" fallback.** The button, its "Falling back to local mode…" warning, the `canFallback` flags, the `status.serverFallbackOffer` message and the panel's finalize-and-poll handler are all removed. That handler targets a session that has already been cleared, polls by the focused tab, and ignores `{success:false}`. In their place the panel shows an honest server-error state whose only action is Retry. **BREAKING** (UI contract): `serverError.canFallback` and `onDownloadLocally` are removed.
- **Server-unavailable and not-configured states.** The panel shows a clear "download service unavailable / not configured" state. It does not let downloads fail deep inside `assertConfigured()`. Production builds refuse to build without `VITE_SERVER_URL`. The specs that still describe a local-only mode are rewritten to describe the server-only reality.
- **Disclosure of server processing.** A one-time in-panel notice appears on first run and on the first open after this update. It explains that page HTML and same-site, cookie-authenticated assets are uploaded to and processed on the operator's server. Release tasks update the Chrome Web Store listing and the privacy policy.
- **Release hygiene.** The manifest version is bumped above `5.0.0.5`. The release notes call out the new `minimum_chrome_version: 116` floor.
- **Cloud toggle survives browser restart.** The toggle moves from `chrome.storage.session` back to `chrome.storage.local`, as the existing `extension-cloud-toggle` spec already requires. Without this, users with "keep me signed in" turned on find cloud saving silently switched off after a restart.
- **Upgrade cleanup.** On `onInstalled` with reason `update`, the extension deletes the orphaned `WebsiteDownloaderDB` and `StreamingDownloadsDB` IndexedDB databases. It also normalizes the now-inert legacy `downloadLinks:true` preference and tells the user about it.
- **Message sender validation.** The background listener rejects runtime messages that do not come from this extension (`sender.id !== chrome.runtime.id`). It rejects tab-originated senders for privileged actions (`SERVER_DELETE_SESSION`, `GOOGLE_SIGN_IN`, `RESUME_SERVER_DOWNLOAD`, and the others listed in the design).
- **Concurrent Google sign-in isolation.** Each pending PKCE flow is stored under a key that includes its `state`. Today all flows share the single `pagepocket_google_auth_flow` key.
- **Low-priority hygiene.** Remove the unused `useConnectListener` hook and the unused localhost constants. Drop the service-worker `beforeunload`/`onSuspend` emergency cleanup, which is unreliable. Route the 31 `console.log` calls in `src/background` (17 of them new since the store build) through a logger that is silenced in production.

## Capabilities

### New Capabilities

_(none — all behavior lands in existing capabilities)_

### Modified Capabilities

- `extension-cloud-auth`: **Login form when cloud mode requires authentication** gains an always-available opt-out, no gating on an unknown auth state, and graceful handling of an unreachable PagePocket host. **ADDED**: concurrent Google sign-in flows are isolated per `state`.
- `extension-cloud-toggle`: **Cloud mode stored separately from filter options** pins `chrome.storage.local` persistence, so the toggle survives a browser restart.
- `download-ux-feedback`: **REMOVED** _Local fallback on server failure_. **MODIFIED** _Server failure is never a silent retry loop_: Retry only, no `canFallback`/`fallbackUrl`.
- `extension-server-settings`: **Server URL from Build Configuration**, **Server Mode Determined by Configuration** and **Server Unavailable Error Handling** are rewritten for the server-only pipeline: no local mode, plus explicit not-configured and unreachable states.
- `extension-onboarding`: **ADDED** a server-processing disclosure notice, shown once on install and once after this upgrade.
- `extension-security-hardening`: **ADDED** runtime message sender validation.
- `storage`: **ADDED** legacy local-mode data cleanup on update (orphaned IndexedDB databases and the inert `downloadLinks` preference).

## Impact

- **Extension UI**: `src/sidepanel.tsx` (auth-form gating, fallback handler removal), `src/sidepanel/components/MainContent.tsx`, `src/components/PagePocketAuth.tsx`, `src/components/PagePocketAnnouncement.tsx`, `src/sidepanel/components/DownloadStatus.tsx`, `src/sidepanel/server-mode-state.ts`, `src/sidepanel/utils/downloadRouting.ts`, and a new disclosure-notice component.
- **Extension background**: `src/background/download-core.ts` (fallback emissions), `src/common/chrome.ts` (`listenMessage` sender check), `src/background/google-auth.ts`, `src/stores/pagepocketStore.ts`, `background.js` (`onInstalled` update cleanup), `src/background/cleanupHandlers.ts`, `src/background/server-client.ts` (`isConfigured` surfaced).
- **Build/release**: `vite.config.ts` (required `VITE_SERVER_URL`, production log stripping), `public/manifest.json` (version), release notes.
- **i18n**: all 45 locales in `src/i18n/locales/*.json` (the fallback strings are removed; the disclosure, opt-out and unavailable strings are added).
- **Listing/legal**: `description/*.md` and `pagepocket/frontend/src/app/(marketing)/privacy/page.tsx`. These files are also edited by `remove-github-links` (repo links, support channel), so this change touches only the data-processing wording and is sequenced after it.
- **Related changes (referenced, not duplicated)**: `simplify-scraping-options` made `downloadLinks` inert ("drop silently") and this change adds only the upgrade normalization and notice. `multipage-download-fixes` owns the paused/interrupted cards and the per-page counter in `download-ux-feedback`. `remove-github-links` owns the support-channel and repo-link edits to the privacy page and the listing. `extension-auth-and-queue-reliability` owns refresh ownership and the transient-versus-definitive classification of refresh failures. This change's `authUnreachable` state consumes that classification instead of redefining it. The new panel-to-worker token action it introduces must be added to this change's privileged-action list.
- **Tests**: new or updated vitest suites for auth-form gating, fallback removal, toggle persistence and sender validation.
