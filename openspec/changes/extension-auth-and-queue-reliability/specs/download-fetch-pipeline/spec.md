## MODIFIED Requirements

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

## ADDED Requirements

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

### Requirement: Redirect hops are validated before being requested

Asset fetches SHALL NOT follow redirects blindly. Each redirect hop's target URL SHALL be checked against the fetch security policy (http(s) only, private/internal hosts only when the archived document itself is on that host or a private host) before any request is sent to it, cookies SHALL never be sent to a hop outside the archived document's site, and the number of hops SHALL be bounded. A hop that violates the policy SHALL fail the request with a `blocked`-category error without contacting the hop's host.

#### Scenario: Public asset redirecting to a private host is never requested

- **GIVEN** a page on a public site references `https://cdn.example/img.png`, which responds `302 Location: http://192.168.1.1/admin`
- **WHEN** the queue fetches the asset
- **THEN** no request is sent to `192.168.1.1`
- **AND** the asset fails with a `blocked`-category error

#### Scenario: Allowed redirect chain is followed

- **WHEN** an asset redirects through public http(s) hops within the hop limit
- **THEN** the final resource is fetched and archived, and cookies were attached only to same-site hops

#### Scenario: Redirect loop is bounded

- **WHEN** an asset's redirects exceed the hop limit
- **THEN** the request fails without further requests
