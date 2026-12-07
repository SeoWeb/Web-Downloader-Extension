# Design: extension-auth-and-queue-reliability

## Context

**Auth.** `PagePocketClient` (`src/background/pagepocket-client.ts`) holds `authState` and a `refreshLock` promise in memory. It is a module singleton (`:866`), so every JS realm that imports it gets its own copy: the side panel (via `src/stores/pagepocketStore.ts:8-11` and transitively `cloud-binding.ts`) and the service worker (via `download-core.ts:77` → `cloud-binding.ts:33`). The backend rotates refresh tokens and treats re-presentation of a rotated token as theft (family revocation). Today:

- `refreshWithMutex` (`:366-380`) only serializes within one realm; `pagepocketStore.ts:234` and `cloud-binding.ts:194` call `refreshToken()` directly, bypassing even that.
- `ensureAccessToken` (`:345-363`) trusts in-memory `authState` once set; a rotation performed by the other realm is never observed, so the next refresh presents the already-rotated token.
- `restorePersistedSession` (`:815-845`) assigns `this.authState` from the disk copy (`:821`) before joining the mutex — if a refresh already rotated the token, the stale disk token is reinstated and reused.
- `refreshToken` clears auth on any `!res.ok` (`:276-279`).
- Keep-signed-in vault: `loadPersistedAuthLocal` (`:740-751`) returns null on decrypt failure while the record stays on disk; `hasPersistedAuthLocal` (`:754-756`) reports true.

**Queue.** `RequestQueue` (`src/utils/RequestQueue.ts`) suppresses `onError` when a retry will be scheduled (`failRequest`, `:1258-1295`, gate `willRetry`), and parks the request in `retryTimers` (`retryRequest`, `:1370-1399`). Both teardown paths delete those timers without settling (`clear()` `:536-540`; `clearDownload()` `:603-609`). `enqueueRequest` (`src/background/fileHandlers/enqueue.ts:47-67`) resolves only from `onComplete`/`onError`, so the handler promise hangs. Downstream waits: `download-core.ts:991-1003` (bounded at `count × 30 s`, max 30 min) and `linked-page-scraper.ts:1405-1414` (unbounded).

## Goals / Non-Goals

**Goals:**

- Exactly one realm (the service worker) ever presents a refresh token to the backend; all realms converge on the latest token pair.
- Transient backend failures never log the user out.
- Every enqueued request settles exactly once, including when torn down while a retry is pending; Stop completes promptly.
- Resume and redirect handling apply the same fetch security policy as the main path.

**Non-Goals:**

- Cloud-mode UI, fallback button, message sender validation, Google flow key (owned by `extension-upgrade-cloud-mode-ux`).
- Backend reuse-detection policy or token TTLs (`server-side-session-revocation`, auth-service).
- Reworking `allSettledWithBound` sizing on the main path — once requests settle, the bound is only a safety net.

## Decisions

### D1 — Service worker is the single refresh owner; panel asks via message

Add a background message action (e.g. `PAGEPOCKET_GET_ACCESS_TOKEN` with `{ forceRefresh?: boolean }`) handled in `src/background/message.ts` by the service-worker `pagepocketClient` (`ensureAccessToken` / `refreshWithMutex`). The panel store (`initializeFromStorage`, auth-gated calls) and any panel-side code that needs a token use this message; the panel never calls `refreshToken()`. Login/register/logout/Google login may stay in the panel (they mint a new family; they don't present an old refresh token), but their resulting state is written to `chrome.storage.session` so the worker picks it up (D2).
`refreshToken()` becomes private-ish: all callers go through `refreshWithMutex()`, including `cloud-binding.ts:194` (which runs in the worker when called from `download-core`, and in the panel only via store flows that will be rerouted to the message).
_Alternatives:_ (a) a cross-realm lock via `navigator.locks` — works in both realms (same origin) and would serialize, but still lets two realms hold divergent in-memory state; kept as an optional defense-in-depth inside `refreshWithMutex` (`navigator.locks.request("pagepocket-refresh", …)` with a storage re-read inside the lock). (b) An offscreen/shared worker — unnecessary complexity.
The new message action MUST be guarded by the sender validation from `extension-upgrade-cloud-mode-ux` (extension-origin senders only); the access token is returned only to extension pages.

### D2 — Cross-context sync and "re-read inside the lock"

`PagePocketClient` subscribes to `chrome.storage.onChanged` (`areaName === "session"`, key `PAGEPOCKET_AUTH_STORAGE_KEY`) and replaces `authState` with `newValue` (or null on removal). Additionally, `refreshWithMutex` re-reads `chrome.storage.session` before presenting the token: if the stored refresh token differs from the one in memory, or the stored access token is still valid, it adopts the stored state and skips the network call. `restorePersistedSession` only hydrates from disk when neither memory nor session storage holds a refresh token, and does so inside the mutex.

### D3 — Refresh failure classification

`refreshToken` response handling:

- `400`/`401` (invalid_grant / expired / revoked) → `clearAuth()` and throw `PagePocketAuthError` (unchanged semantics).
- `429`, `5xx`, network error, timeout → keep tokens, throw a distinct transient error (e.g. `PagePocketTransientError`, with `retryAfterMs`). `refreshWithMutex` retries with bounded exponential backoff (e.g. 3 attempts, 1 s/2 s/4 s, honoring `Retry-After` capped at 30 s). After exhaustion the caller gets the transient error; the UI shows "temporarily unavailable" rather than the login form, and the next authenticated call retries.
  _Alternative:_ treat 403 as definitive — rejected; the gateway's 403s are policy, not grant state. Only 400/401 from `/auth/refresh` are definitive.

### D4 — Undecryptable persisted record

In `restorePersistedSession`, when the raw record exists but `loadPersistedAuthLocal` returns null (decrypt failed / malformed), call `clearPersistedAuthLocal()` once and log a single warning. Restore then returns null and the user is asked to sign in. `hasPersistedAuthLocal` stays a raw-record check (needed for re-encryption on rotation).

### D5 — Settle retry-pending requests on teardown

Both teardown loops, for each removed `retryTimers` entry, call `entry.request.onError(new RequestQueueError(<msg>, "cancelled"))` exactly once (guarded by the existing `settledIds`/seen-set pattern). This keeps `Retry owns the failure signal` intact: `onError` still fires at most once per request — the suppressed attempt failure is replaced by the cancel outcome. `cancelRequest(id)` gets the same treatment for an id that is only in `retryTimers`.

### D6 — Body-read aborts are terminal

Move the body read (`arrayBuffer()`) inside a try that maps errors through `classifyAbort(error, controller.signal, timeoutMs)`, falling back to `toRequestQueueError(error, "network")`. Abort → `cancelled`, timeout → `timeout`; both are already non-retryable in `isRetryableError`. Additionally, `isRetryableError` treats a raw `AbortError`/`TimeoutError` `DOMException` as non-retryable (defense in depth for other layers).

### D7 — Dedup TTL boundary

Replace the two-step `isDuplicateRequest` + `getCachedResult` with a single `getCachedResult` read: hit → `onComplete(cached)` and return; miss (including expired between checks) → fall through to normal enqueue. A request without `onComplete` still returns the id (no waiter to settle).

### D8 — Crawl-delay cap

`parseCrawlDelay` ignores non-finite, negative, or absurd values (> 60 s treated as invalid → 0), and the effective delay is `min(parsed, MAX_CRAWL_DELAY_MS = 2000)`. Applied where `crawlDelay` is assigned (`DomainLimiter.ts:219,244`) so cached values are also capped.
_Alternative:_ cap only (no ignore) — a 1-day delay clamped to 2 s still slows the domain; ignoring obviously bogus values is the friendlier choice and matches common crawler behavior.

### D9 — Shared fetch policy for resume and per-hop redirects

Extract a `policyFetch(url, { documentUrl, signal, credentials? })` helper next to `RequestQueue` that: rejects non-http(s) and private hosts via `getFetchPolicyViolation`, chooses credentials via `shouldSendCredentials`, issues `redirect: "manual"`, and follows up to N (e.g. 5) hops, validating each `Location` with `getFetchPolicyViolation` before requesting it and dropping cookies after a cross-site hop. `RequestQueue.executeRequest` uses it for both credentialed and cookieless paths; the resume loop (`download-core.ts:2088`) uses it with the checkpoint's `tabUrl` as `documentUrl`. In `message.ts:427-438`, message-supplied `resourceUrls` are filtered through `getFetchPolicyViolation` (and must be http(s)) before being placed in the fallback checkpoint.
Note: with `redirect: "manual"` in an extension context, the response is `opaqueredirect` with no readable `Location`. Implementation must verify behavior in the service worker (extensions with host permissions typically get a readable `Location` on `manual`; if not, fall back to `redirect: "follow"` for cookieless requests **only when** the initial URL is public and then rely on final-URL validation — documented in tests). This is the main open risk.

### D10 — Instance IDs

Replace `Math.random().toString(36).slice(2, 10)` with `crypto.randomUUID()` (fallback: 16 bytes from `crypto.getRandomValues` hex-encoded) in a single `mintInstanceId()` helper used at all four sites (`server-client.ts:1692,1700,1710,1714`). Keep the `ext-` prefix for log readability.

## Risks / Trade-offs

- [Panel token requests add a message round-trip] → Cache the returned access token + `expiresAt` in the panel and only ask again near expiry or on 401.
- [Service worker asleep when panel asks] → `chrome.runtime.sendMessage` wakes it; the worker hydrates from `chrome.storage.session` (existing MV3 path at `pagepocket-client.ts:240-255`).
- [Transient-error retry delays UI] → Bounded (≤ ~7 s plus capped `Retry-After`); UI shows a non-destructive "temporarily unavailable" state.
- [`redirect: "manual"` semantics in extensions] → See D9; covered by an explicit test and a documented fallback.
- [Crawl-delay cap is less polite to sites asking for long delays] → 2 s is still a per-domain serialization; archiving is user-initiated, single-page scale.
- [Settling retry-pending requests as cancelled could be mistaken for a failure] → `cancelled` category is already handled by handlers/salvage as "stopped", not "failed".

## Migration Plan

Extension-only; ships with the next extension release. No storage schema change: existing session/persisted records are read as before. Undecryptable records are deleted on first start after upgrade (user signs in once). Rollback = previous extension build.

## Open Questions

- Exact message action name and whether login/register should also move to the worker (not required for correctness; deferred).
- Whether to also adopt `navigator.locks` as a belt-and-braces cross-realm lock (recommended, cheap).
