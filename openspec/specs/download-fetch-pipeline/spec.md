# Download Fetch Pipeline Specification

## Purpose

Defines the behavior of the asset fetch pipeline (`RequestQueue` and its consumers): hard fetch timeouts, credentialed requests with cookieless fallback, a consumable dedup cache, correct handling of opaque `no-cors` responses, and fair scheduling across rate-limited domains.

## Requirements

### Requirement: Fetch timeout enforcement

The system SHALL enforce a hard timeout on every asset fetch executed by the `RequestQueue`. A request that has not completed within the configured `requestTimeout` (default 30 seconds) SHALL be aborted and returned as a failed request with a `timeout` error category.

#### Scenario: Hung socket does not block the queue

- **WHEN** an asset host accepts the TCP connection but never responds
- **THEN** the request is aborted after `requestTimeout` elapses
- **AND** the queue slot is released and the failure is recorded with category `timeout`

#### Scenario: Timeout respects download cancellation

- **WHEN** the user stops the download while a request is in flight
- **THEN** the request is aborted immediately via the download's abort signal, independent of the timeout

### Requirement: Credentialed asset fetches

The system SHALL send asset fetches with `credentials: "include"` so that session cookies are attached to cross-origin asset requests permitted by host permissions.

#### Scenario: Asset behind a login session downloads

- **WHEN** a page references an asset on a CDN that requires the site's session cookie
- **THEN** the fetch includes the cookie and the asset downloads successfully

#### Scenario: Fallback to cookieless fetch on credentialed failure

- **WHEN** a credentialed fetch fails with a 4xx response
- **THEN** the queue retries the same URL once with `credentials: "omit"` before recording failure

### Requirement: Consumable dedup cache

The dedup cache SHALL store a response snapshot (status, headers, bytes or text, content type) rather than a `Response` object, and SHALL provide each consumer an independently readable result. A cached entry whose body exceeds 5 MB SHALL not be cached. A dedup lookup SHALL be a single atomic read: when it yields a cached result the request SHALL be settled through `onComplete` with that result; when it yields nothing — including an entry that expired between checks — the request SHALL be enqueued and fetched normally. The queue SHALL NOT return from `enqueue` for a request with a completion callback without either settling it or enqueuing it.

#### Scenario: Same URL referenced twice succeeds twice

- **WHEN** two different CSS files reference the same background image URL within the cache TTL
- **THEN** both handlers receive independently readable bytes and both uploads succeed

#### Scenario: Large responses bypass the cache

- **WHEN** a response body exceeds 5 MB and the URL is requested again within the TTL
- **THEN** the URL is fetched again instead of served from cache

#### Scenario: Entry expiring at the TTL boundary does not strand the waiter

- **GIVEN** a cached entry for a URL whose age reaches the dedup TTL between the duplicate check and the result read
- **WHEN** a handler enqueues that URL
- **THEN** the request is fetched normally and the handler's promise settles through `onComplete` or `onError`
- **AND** the handler promise never remains pending

### Requirement: Opaque response handling

The system SHALL detect opaque (`no-cors`) responses and SHALL NOT attempt to read their bodies. Image and JS handlers SHALL record opaque results as a categorized `cors` failure; CSS SHALL treat opaque responses as failures.

#### Scenario: CORS-blocked image is skipped, not crashed

- **WHEN** an image URL can only be fetched in `no-cors` mode and returns an opaque response
- **THEN** the image handler records the asset as failed with reason `cors`
- **AND** the overall download continues and completes

#### Scenario: Opaque CSS response fails cleanly

- **WHEN** a stylesheet is only available as an opaque response
- **THEN** the CSS handler records a `cors` failure without throwing

### Requirement: Fair scheduling across rate-limited domains

The `RequestQueue` processing loop SHALL continue dispatching requests to non-limited domains when the head of the queue belongs to a saturated domain, and SHALL NOT busy-spin while all eligible requests are blocked. The wait before the next processing cycle SHALL be derived from the actual blocking condition — rate-window exhaustion, robots.txt crawl delay, or connection-pool saturation — so a saturated connection pool yields a real estimated wait instead of the minimum processing tick.

#### Scenario: Slow domain does not starve fast domains

- **WHEN** the queue head targets a domain whose limiter is cooling down and later queued requests target other ready domains
- **THEN** the ready requests start before the limited domain's cooldown expires

#### Scenario: Idle loop waits instead of spinning

- **WHEN** every queued request is blocked by its domain limiter
- **THEN** the processing loop waits for the nearest limiter availability instead of polling at a fixed 10 ms interval

#### Scenario: Saturated connection pool waits on a real estimate

- **WHEN** a domain's connection pool is full and every queued request targets that domain
- **THEN** `getWaitTime()` returns a non-zero estimated wait for that limiter
- **AND** the processing loop schedules its next cycle at that wait instead of the minimum tick

### Requirement: Retry owns the failure signal

The `RequestQueue` SHALL treat a retryable failure as a non-terminal outcome: when a request's attempt fails and a retry is scheduled, the queue SHALL NOT invoke the request's `onError` callback for that attempt. The request's failure callback SHALL fire at most once per request, and only after the final attempt is exhausted, the failure is terminal, or the request is cancelled while its retry is pending. A retried request that eventually succeeds SHALL be reported through `onComplete` exactly once and SHALL NOT be reported as failed. Pending retry timers SHALL be cancelled on teardown so no retry outlives its download, and every request whose pending retry is cancelled (by `clear()`, `clearDownload()`, or `cancelRequest()`) SHALL be settled through `onError` with a `cancelled`-category error exactly once.

#### Scenario: Transient 5xx retried to success is archived, not failed

- **GIVEN** an enqueued asset whose first attempt fails with an HTTP 5xx response and retries remain
- **WHEN** the detached retry fetch succeeds
- **THEN** the handler's `onComplete` fires exactly once with the result and `onError` never fires
- **AND** the asset is present in the archive and counted as successful (not in the failure tally)
- **AND** the URL is fetched exactly once per attempt of the retry schedule, with no duplicate fetch after the handler settled

#### Scenario: Retry exhaustion reports failure exactly once after the final attempt

- **GIVEN** an enqueued asset whose every attempt fails with a retryable 5xx response and `maxRetries` is N
- **WHEN** the final (N+1-th) attempt fails
- **THEN** the handler's `onError` fires exactly once, after the final attempt
- **AND** no retry is scheduled afterwards

#### Scenario: Permanent failure reports immediately without a retry

- **GIVEN** an enqueued asset whose first attempt fails with HTTP 404
- **WHEN** the queue classifies the failure as non-retryable
- **THEN** the handler's `onError` fires exactly once, immediately on the first attempt
- **AND** no retry fetch is started

#### Scenario: Teardown cancels a pending retry

- **GIVEN** a request whose detached retry timer is pending
- **WHEN** `clear()` or `clearDownload()` runs for that request
- **THEN** the retry timer is cancelled and the URL is not re-fetched
- **AND** the request's `onError` fires exactly once with a `cancelled`-category error
- **AND** the `enqueueRequest` promise awaiting it resolves with `{ ok: false }`

#### Scenario: Stop during retry backoff with many tasks settles promptly

- **GIVEN** a download with many enqueued assets, several of which failed with a retryable 5xx and are waiting in retry backoff while others are queued or in flight
- **WHEN** the user presses Stop and `clearDownload(downloadId)` runs
- **THEN** every handler promise for that download settles (retry-pending ones with `cancelled`) without waiting for any category safety bound
- **AND** no retry fetch for that download starts after the clear

### Requirement: Teardown settles every dropped request

`RequestQueue.clear()` and `RequestQueue.clearDownload()` SHALL settle every dropped request: each in-flight request SHALL receive `onError` with a `cancelled`-category error and have its domain-limiter slot released before its tracking entry is dropped (for `clearDownload()`, via its own abort path), each still-queued request SHALL receive `onError` with a `cancelled`-category error, and each request whose detached retry is pending SHALL receive `onError` with a `cancelled`-category error. Every handler promise awaiting a dropped request SHALL settle, and no dropped request SHALL settle twice. `RequestScheduler.clear()` SHALL NOT silently drop active entries without a settlement owner.

#### Scenario: clear() with in-flight requests settles every handler promise

- **GIVEN** requests are in flight and others are still queued
- **WHEN** `clear()` aborts the in-flight requests and drops the queue
- **THEN** every awaiting handler promise settles exactly once with a `cancelled` error
- **AND** each in-flight request's domain-limiter connection slot is released
- **AND** the aborted fetches' later rejections cause no second settlement

#### Scenario: Teardown leaves no orphan work

- **GIVEN** `clear()` has dropped in-flight and queued requests
- **WHEN** the aborted fetches reject
- **THEN** no further fetch is started for any dropped request and no dropped request re-enters the scheduler

#### Scenario: Retry-pending requests are settled on teardown

- **GIVEN** a request whose attempt failed retryably (so its `onError` was suppressed) and whose retry timer is pending
- **WHEN** `clear()` or `clearDownload()` for its download runs
- **THEN** its `onError` fires exactly once with a `cancelled` error
- **AND** a concurrent download's retry-pending requests are untouched by `clearDownload()`

### Requirement: Queue liveness under internal errors

The `RequestQueue` processing loop SHALL reschedule itself after an internal error — for example an exception thrown while reading the adaptive concurrency, looking up a domain limiter, or dequeuing — whenever schedulable work remains. An internal error MAY delay a processing cycle but SHALL NOT strand a non-empty scheduler until an unrelated enqueue or completion.

#### Scenario: Internal throw before dispatch does not strand the queue

- **GIVEN** the scheduler holds queued requests and the dequeue loop throws before starting or deferring any request
- **WHEN** the processing cycle fails internally
- **THEN** the queue schedules another processing cycle
- **AND** the queued requests proceed without waiting for an unrelated enqueue or completion

### Requirement: Paused queue performs no busy work

Pausing the queue SHALL stop all self-rescheduling processing timers in the queue and its scheduler: while paused, no timer-driven processing cycle SHALL run for queued work. Resuming SHALL restart processing of already-queued work in both the queue and the scheduler.

#### Scenario: Paused queue consumes no timers

- **GIVEN** the queue is paused while requests are queued
- **WHEN** an observation window elapses
- **THEN** neither the queue nor the scheduler runs any timer-driven processing cycle for that work

#### Scenario: Resume restarts processing

- **GIVEN** the queue is paused with queued requests
- **WHEN** `resume()` is called
- **THEN** the queued requests are processed

### Requirement: Body-read aborts are terminal

An abort or timeout that occurs while the `RequestQueue` reads a response body SHALL be classified exactly like an abort during the fetch itself: a download-cancellation abort SHALL produce a `cancelled`-category error and a request timeout SHALL produce a `timeout`-category error. Neither SHALL be retried. Raw `AbortError` / `TimeoutError` exceptions reaching the retry classifier from any layer SHALL be treated as non-retryable.

#### Scenario: Abort during body read is not retried

- **GIVEN** a request whose response headers arrived and whose body is still streaming
- **WHEN** the download is stopped and the body read rejects with an `AbortError`
- **THEN** the request settles once with a `cancelled`-category error
- **AND** no retry timer is scheduled and the URL is not fetched again

#### Scenario: Timeout during body read is not retried

- **WHEN** the request timeout fires while the body is being read
- **THEN** the request settles once with a `timeout`-category error and no retry is scheduled

### Requirement: Redirect destinations are validated

Asset fetches SHALL check the initial URL against the fetch security policy (http(s) only, private/internal hosts only when the archived document itself is on that host or a private host) before any request is sent, then issue a single `redirect: "follow"` request and check the response's FINAL URL against the same policy, discarding a response whose final URL violates it unread. Intermediate redirect hops SHALL NOT be claimed to be validated: an MV3 service worker cannot observe them (`redirect: "manual"` always yields an opaque redirect), and the hop limit is the browser's own. Cookies SHALL be sent only for URLs on the archived document's site; a credentialed response that ended off-site SHALL be dropped and re-requested cookieless. A redirected asset SHALL be fetched once (no probe-then-follow double fetch). A final URL that violates the policy SHALL fail the request with a `blocked`-category error.

#### Scenario: Public asset redirecting to a private host is refused

- **GIVEN** a page on a public site references `https://cdn.example/img.png`, which redirects to `http://192.168.1.1/admin`
- **WHEN** the queue fetches the asset
- **THEN** the response whose final URL is `192.168.1.1` is discarded unread
- **AND** the asset fails with a `blocked`-category error

#### Scenario: Allowed redirect is fetched once

- **WHEN** an asset redirects to a public http(s) destination
- **THEN** exactly one request is made and the final resource is archived
- **AND** cookies were attached only if the request and final URL are on the document's site

#### Scenario: Credentialed redirect off-site is re-requested cookieless

- **WHEN** a credentialed same-site request ends on a cross-site URL
- **THEN** that response is dropped and the asset is re-requested once without credentials
