# Proposal: extension-auth-and-queue-reliability

## Why

A reliability/security review of the extension found two clusters of defects, each verified against the code on `security-audit-fixes`:

**Auth (PagePocket cloud session).** The side panel and the service worker each instantiate their own `PagePocketClient` (`src/background/pagepocket-client.ts:866` singleton, imported directly by `src/stores/pagepocketStore.ts:8-11` and by `src/background/cloud-binding.ts:33`, which runs in both contexts — panel via `pagepocketStore.ts:18-23`, service worker via `download-core.ts:77,316,349`). Each context therefore has its own `authState` and `refreshLock`, and two call sites bypass even the per-context mutex: `pagepocketStore.ts:234` (`await pagepocketClient.refreshToken()`) and `cloud-binding.ts:194` (`pagepocketClient.refreshToken(auth.refreshToken)`). `ensureAccessToken` (`pagepocket-client.ts:345-363`) only re-reads storage when `authState` is null, and nothing in the client listens to `chrome.storage.onChanged` (the store's listener at `pagepocketStore.ts:286` updates only UI flags). Two contexts refreshing with the same rotating refresh token trips backend reuse detection, which revokes the whole token family → the user is silently logged out. `restorePersistedSession` (`pagepocket-client.ts:815-845`) also unconditionally overwrites `this.authState` from the disk copy (`:821`) even when a refresh already rotated it. In addition, `refreshToken()` clears all auth on **any** non-ok response (`pagepocket-client.ts:276-279`) — a 429, a 5xx, or a 503 during a deploy logs the user out — and an undecryptable keep-signed-in record (vault key lost) makes `loadPersistedAuthLocal` return null (`:740-751`) while `hasPersistedAuthLocal` stays true (`:754-756`), so every start performs a silent failed restore and the stale record is never cleaned up.

**Download queue.** Pressing Stop can stall a download for up to 30 minutes: `RequestQueue.clear()` (`src/utils/RequestQueue.ts:536-540`) and `clearDownload()` (`:603-609`) delete pending retry timers without settling the request, while `failRequest` already suppressed `onError` because a retry was pending (`:1290-1292`). The `enqueueRequest` promise (`src/background/fileHandlers/enqueue.ts:47-67`) then never settles; `download-core.ts:991-1003` waits up to `count × 30 s` (cap 30 min) in `allSettledWithBound`, and the linked-page path `linked-page-scraper.ts:1405-1414` (`addImageFiles`) awaits with no bound at all. Related defects: the body read `await response.arrayBuffer()` (`RequestQueue.ts:1188`) is outside the `classifyAbort` try, so an abort/timeout during body read is a plain `DOMException` that `isRetryableError` treats as retryable (`:1342-1364`) → orphan retry after stop; the dedup-cache TTL boundary (`:414-420`) returns without invoking any callback when `isDuplicateRequest` is true but `getCachedResult` has just expired (`ThrottlingManager.ts:128-141` vs `:181-199`) → the waiter hangs; robots.txt `Crawl-delay` is honored uncapped (`src/utils/DomainLimiter.ts:301-305`), so `Crawl-delay: 86400` blocks a domain for a day; the resume re-fetch (`download-core.ts:2088-2093`) calls `fetch(entry.url, …)` with no `getFetchPolicyViolation`/`isHttpUrl`/credential policy, and `RESUME_SERVER_DOWNLOAD` (`src/background/message.ts:427-438`) builds the checkpoint from message-supplied `data.resourceUrls`; credentialed-then-cookieless and cookieless fetches follow redirects natively and only check the final URL afterwards (`RequestQueue.ts:1106,1115,1118-1119`), so intermediate hops (e.g. to private hosts) are requested blind. Finally, extension instance IDs used for server registration are minted with `Math.random()` (`src/background/server-client.ts:1692,1700,1710,1714`).

## What Changes

- **Single refresh owner (HIGH).** The service worker becomes the only context that calls `POST /api/v1/auth/refresh`. The side panel obtains access tokens and refresh outcomes via a background message instead of its own `PagePocketClient`; every refresh path (including `cloud-binding.ts` and store initialization) goes through the single-flight mutex. The client re-syncs `authState` from `chrome.storage.session` changes made by any context, and `restorePersistedSession` no longer clobbers a newer rotated token.
- **Refresh failure classification (MEDIUM).** Only a definitive rejection (`400`/`401`, i.e. invalid/expired/revoked grant) clears auth. Network errors, `429`, and `5xx` keep the stored tokens, surface a transient error, and are retried with bounded backoff (honoring `Retry-After`).
- **Undecryptable keep-signed-in record (LOW).** A persisted record that cannot be decrypted is removed once (with its mirrored binding) instead of being retried silently on every start.
- **Stop never stalls (HIGH).** Clearing a request whose retry is pending settles its waiter with a `cancelled` error, exactly once; linked-page asset waits gain the same bound as the main path.
- **Body-read aborts are terminal (MEDIUM).** Abort/timeout during body read is classified like a fetch abort (`cancelled`/`timeout`) and never retried.
- **Dedup cache never drops a waiter (LOW).** A cache hit that expires between check and read falls through to a normal fetch.
- **Bounded Crawl-delay (MEDIUM).** `Crawl-delay` is capped (2 s) and absurd/invalid values are ignored.
- **Resume fetch policy (MEDIUM).** Resume re-fetches go through the same policy as `RequestQueue` (http(s) only, private-host gating, credential scoping, per-hop redirect validation); message-supplied `resourceUrls` are filtered by that policy.
- **Per-hop redirect validation (LOW).** Asset fetches use `redirect: "manual"` and validate each hop before requesting it (bounded hop count).
- **Cryptographic instance IDs (LOW).** Instance IDs use `crypto.randomUUID()` (fallback `crypto.getRandomValues`).

Out of scope (covered by the concurrent change `extension-upgrade-cloud-mode-ux`): cloud-mode UI, the fallback button, message sender validation, and the Google sign-in flow key. The new token-request message defined here MUST be subject to the sender validation introduced there.

## Capabilities

### New Capabilities

<!-- none -->

### Modified Capabilities

- `extension-cloud-auth`: **Automatic token refresh** tightened (single refresh owner, failure classification: clear only on 400/401, keep and retry on 429/5xx/network). ADDED: single refresh owner across extension contexts with cross-context sync; undecryptable keep-signed-in record cleanup.
- `download-fetch-pipeline`: **Retry owns the failure signal** and **Teardown settles every dropped request** now require settling retry-pending requests on `clear()`/`clearDownload()`; **Consumable dedup cache** requires a fall-through on TTL-boundary misses. ADDED: body-read aborts are terminal; redirect hops validated before being requested.
- `resource-management`: ADDED bounded robots.txt `Crawl-delay`.
- `server-session-resume`: **Resource re-fetch for resume** applies the RequestQueue fetch policy; **Resume message action** filters message-supplied `resourceUrls`.
- `download-lifecycle-reliability`: ADDED asset waits are bounded on every scrape path (linked-page waits were unbounded) and return promptly after stop.
- `extension-identity-lifecycle`: ADDED cryptographically random instance identifiers.

## Impact

- **Code**: `src/background/pagepocket-client.ts`, `src/stores/pagepocketStore.ts`, `src/background/cloud-binding.ts`, `src/background/message.ts` (+ `src/common/message.ts` new action), `src/utils/RequestQueue.ts`, `src/utils/ThrottlingManager.ts` (or the dedup call site), `src/utils/DomainLimiter.ts`, `src/background/download-core.ts` (resume loop), `src/background/linked-page-scraper.ts`, `src/background/server-client.ts`.
- **APIs**: new internal message action (panel → service worker) for access-token acquisition/refresh. No backend API changes.
- **Behavior**: users are no longer logged out by concurrent panel/worker refreshes or by transient backend errors; Stop completes promptly; robots.txt delays are capped at 2 s; resume no longer fetches non-http(s)/private URLs the main path would refuse.
- **Tests**: `tests/unit/request-queue.test.ts`, `request-queue-fetch-policy.test.ts`, `domain-limiter.test.ts`, `pagepocket-client.test.ts`, `pagepocket-store-init.test.ts`, `cloud-binding.test.ts`, `resume-server-download.test.ts`, `server-client.test.ts`, plus new regression tests listed in tasks.
