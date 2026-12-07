## 1. Auth — single refresh owner and cross-context sync (HIGH, design D1/D2)

- [ ] 1.1 Add a message action (e.g. `PAGEPOCKET_GET_ACCESS_TOKEN`, payload `{ forceRefresh?: boolean }`) to `src/common/message.ts`; handle it in `src/background/message.ts` with the service-worker `pagepocketClient` (`ensureAccessToken` / `refreshWithMutex`), returning `{ accessToken, expiresAt, user }` or a typed error (`auth` vs `transient`). Register it with the sender validation introduced by `extension-upgrade-cloud-mode-ux` (extension-origin senders only)
- [ ] 1.2 In `src/stores/pagepocketStore.ts:224-246` replace the direct `await pagepocketClient.refreshToken()` with the new message; on `transient` keep `isAuthenticated` true (do not show the login form); on `auth` set unauthenticated
- [ ] 1.3 Route the keep-signed-in restore (`pagepocketStore.ts:254`) through the service worker as well (message or worker-side restore on startup) so the panel never presents a refresh token
- [ ] 1.4 In `src/background/cloud-binding.ts:192-198` replace `pagepocketClient.refreshToken(auth.refreshToken)` with a mutex-serialized call (a public `getValidAccessToken()` wrapper around `ensureAccessToken`); when `linkCloudAccount` runs from panel code, obtain the token via the message from 1.1
- [ ] 1.5 Make `refreshToken()` non-public (or rename to `performRefresh` and keep it private) so every caller goes through `refreshWithMutex()`; update `tests/unit/pagepocket-client.test.ts` accordingly
- [ ] 1.6 In `PagePocketClient`, subscribe to `chrome.storage.onChanged` (`session` area, `PAGEPOCKET_AUTH_STORAGE_KEY`): set `authState` to `newValue` (null on removal)
- [ ] 1.7 In `refreshWithMutex` (`pagepocket-client.ts:366-380`), re-read `chrome.storage.session` before the network call: adopt stored state and skip the refresh when the stored refresh token differs from the in-memory one or the stored access token is still valid; optionally wrap the body in `navigator.locks.request("pagepocket-refresh", …)` as a cross-realm guard
- [ ] 1.8 Fix `restorePersistedSession` (`pagepocket-client.ts:815-845`): only hydrate from disk when neither memory nor session storage holds a refresh token, and do the hydrate+refresh inside the mutex so the `:821` assignment can never overwrite a rotated token
- [ ] 1.9 Remove now-dead panel-side imports of `pagepocketClient` refresh paths; confirm via grep that only the service worker bundle calls `/api/v1/auth/refresh`

## 2. Auth — refresh failure classification (MEDIUM, design D3)

- [ ] 2.1 In `refreshToken` (`pagepocket-client.ts:276-279`), call `clearAuth()` only for HTTP `400`/`401`; for `429`, `5xx`, network errors and timeouts throw a new `PagePocketTransientError` (carrying `retryAfterMs` parsed from `Retry-After`) and leave session + persisted storage untouched
- [ ] 2.2 In `refreshWithMutex`, retry transient failures with bounded exponential backoff (3 attempts, 1 s/2 s/4 s; `Retry-After` honored, capped at 30 s); all joiners share the same retried promise
- [ ] 2.3 `authenticatedFetch` (`:313-342`): propagate `PagePocketTransientError` without clearing auth; keep the existing "401 after successful refresh → clearAuth" behavior
- [ ] 2.4 Surface the transient state in the store/UI as a non-destructive error (no login form); next authenticated call retries

## 3. Auth — undecryptable keep-signed-in record (LOW, design D4)

- [ ] 3.1 In `restorePersistedSession`, when `loadPersistedAuthRecord()` returns a record but `loadPersistedAuthLocal()` returns null, call `clearPersistedAuthLocal()` once, log a single warning, and return null
- [ ] 3.2 Update the store comment at `pagepocketStore.ts:249-253` (it currently claims the client already cleared both areas on every failure)

## 4. Queue — settle retry-pending requests on teardown (HIGH, design D5)

- [ ] 4.1 `RequestQueue.clear()` (`src/utils/RequestQueue.ts:536-540`): for each pending `retryTimers` entry, clear the timer and call `request.onError(new RequestQueueError("Request queue cleared", "cancelled"))`, recording the id in `settledIds` so the later scheduler-drop loop cannot settle it twice
- [ ] 4.2 `RequestQueue.clearDownload()` (`:603-609`): same for the download's retry-pending entries (`"Download finished"`, `cancelled`), scoped by `downloadId`
- [ ] 4.3 `cancelRequest(requestId)`: when the id is only present in `retryTimers`, cancel the timer and settle it as `cancelled`; return true
- [ ] 4.4 `src/background/linked-page-scraper.ts:1380-1414`: wrap the linked-page asset waits (`addImageFiles`, `addCssFiles`, `addJsFiles`, documents) in `allSettledWithBound` with the same `count × 30 s` / 30 min sizing as `download-core.ts:991-1003`; on expiry record remaining assets as failed and continue

## 5. Queue — body-read aborts, dedup boundary, crawl delay (MEDIUM/LOW, design D6-D8)

- [ ] 5.1 `RequestQueue.ts:1185-1189`: wrap `await response.arrayBuffer()` in try/catch mapping errors via `classifyAbort(error, controller.signal, timeoutMs) ?? toRequestQueueError(error, "network")`
- [ ] 5.2 `isRetryableError` (`:1312-1365`): return false for non-`RequestQueueError` errors whose `name` is `AbortError` or `TimeoutError`
- [ ] 5.3 `RequestQueue.ts:414-420`: replace `isDuplicateRequest` + `getCachedResult` with a single `getCachedResult` read; on miss fall through to normal enqueue (adjust `ThrottlingManager.ts:128-199` if needed)
- [ ] 5.4 `src/utils/DomainLimiter.ts:296-305`: ignore non-finite, negative or > 60 s values; cap at `MAX_CRAWL_DELAY_MS = 2000`; apply the cap where `crawlDelay` is assigned from cache (`:219`) and from fetch (`:244`)

## 6. Fetch policy — resume path and per-hop redirects (MEDIUM/LOW, design D9)

- [ ] 6.1 Extract a `policyFetch(url, { documentUrl, signal, resourceType })` helper beside `RequestQueue` that enforces `getFetchPolicyViolation` (`RequestQueue.ts:183`), `shouldSendCredentials` (`:211`), `redirect: "manual"` with per-hop `Location` validation, a 5-hop limit, and cookie dropping on cross-site hops
- [ ] 6.2 Verify `redirect: "manual"` semantics in the MV3 service worker (readable `Location` vs `opaqueredirect`); if `Location` is unreadable, implement and document the fallback from design D9 and cover it with a test
- [ ] 6.3 Use `policyFetch` in `RequestQueue.executeRequest` for the credentialed and cookieless paths (`:1100-1119`), keeping the existing final-URL assertion and the no-cors image fallback semantics
- [ ] 6.4 Use `policyFetch` in the resume loop (`src/background/download-core.ts:2088-2093`) with the checkpoint `tabUrl` as `documentUrl`; skip+log policy violations without counting them as aborts
- [ ] 6.5 In `src/background/message.ts:427-438`, filter message-supplied `data.resourceUrls` through `isHttpUrl` (`src/background/urlUtils.ts:799`) and `getFetchPolicyViolation(url, data.tabUrl)` before building the fallback checkpoint

## 7. Instance IDs (LOW, design D10)

- [ ] 7.1 Add `mintInstanceId()` in `src/background/server-client.ts` using `crypto.randomUUID()` (fallback: 16 bytes from `crypto.getRandomValues`, hex) with the `ext-` prefix; replace all four `Math.random` sites (`:1692`, `:1700`, `:1710`, `:1714`)

## 8. Regression tests

- [ ] 8.1 `tests/unit/request-queue.test.ts` — multi-task cancel-during-retry: enqueue ≥ 5 requests for one download (2 failing with 503 into retry backoff, others queued/in flight) plus one request of a second download in retry; `clearDownload(downloadId)` settles every first-download promise exactly once (`cancelled`), triggers no further fetch (fake timers advanced past max backoff), and leaves the second download's retry intact; same for `clear()` (all settle)
- [ ] 8.2 `tests/unit/request-queue.test.ts` — `cancelRequest` on a retry-pending id settles it once
- [ ] 8.3 `tests/unit/request-queue.test.ts` — abort during body read not retried: mock a response whose `arrayBuffer()` rejects with `AbortError` after the download signal aborts → single `cancelled` settlement, no retry timer, fetch count 1; same with `TimeoutError` → `timeout`
- [ ] 8.4 `tests/unit/request-queue.test.ts` — dedup TTL boundary: stub `isDuplicateRequest`/clock so the entry expires between check and read → request is fetched and the promise settles
- [ ] 8.5 `tests/unit/request-queue-fetch-policy.test.ts` — redirect to a private host is never requested (fetch spy sees no call to the private URL), allowed chain followed, hop limit enforced, cookies not sent on cross-site hops
- [ ] 8.6 `tests/unit/domain-limiter.test.ts` — `Crawl-delay: 10` → 2000 ms; `86400`, `-1`, `abc` → 0; `0.5` → 500 ms; cached value capped
- [ ] 8.7 `tests/unit/pagepocket-client.test.ts` — concurrent refresh from two contexts: two `PagePocketClient` instances sharing one mocked `chrome.storage.session` (with `onChanged` dispatch) and a backend mock that revokes the family on reuse; panel-side token requests go through the message handler → exactly one refresh request, both get the new token, no reuse detected, no logout
- [ ] 8.8 `tests/unit/pagepocket-client.test.ts` — `restorePersistedSession` racing an in-flight refresh keeps the rotated token and presents the stale persisted token zero times
- [ ] 8.9 `tests/unit/pagepocket-client.test.ts` — refresh 5xx keeps session: `503`, `500`, `429` (with `Retry-After`), and network error leave session + persisted storage intact, retry with backoff, and succeed once the mock recovers; `400`/`401` still clear both areas
- [ ] 8.10 `tests/unit/pagepocket-store-init.test.ts` — init with expired access token uses the message path (no direct client refresh); transient error keeps the user authenticated; undecryptable persisted record is removed once and the next init does not attempt a restore
- [ ] 8.11 `tests/unit/cloud-binding.test.ts` — `linkCloudAccount` with an expired token goes through the mutex (concurrent calls → one refresh)
- [ ] 8.12 `tests/unit/resume-server-download.test.ts` — policy-violating and non-http(s) resume URLs are never fetched; third-party resume fetch is cookieless; message-supplied `resourceUrls` are filtered in the `RESUME_SERVER_DOWNLOAD` fallback checkpoint
- [ ] 8.13 Linked-page stop test (new or in the existing linked-page suite): Stop during image retry backoff resolves the linked page's asset wait promptly
- [ ] 8.14 `tests/unit/server-client.test.ts` — minted instance ids come from `crypto.randomUUID`/`getRandomValues` (spy) and `Math.random` is not called

## 9. Verification

- [ ] 9.1 `pnpm test` (tsc --noEmit + vitest) and `pnpm lint` pass
- [ ] 9.2 Manual: sign in with keep-signed-in, open the side panel while a cloud download refreshes in the worker after access-token expiry → no logout; restart backend mid-refresh → session survives
- [ ] 9.3 Manual: start a large download against a host returning intermittent 503, press Stop during backoff → panel shows cancelled within seconds
