/**
 * Request Queue
 * Main queue implementation that coordinates scheduling, throttling, and domain limiting
 */

import {
  QueuedRequest,
  ActiveRequest,
  RequestStatus,
  ResourceType,
  RequestResult,
  RequestErrorCategory,
  RequestQueueError,
  ResponseSnapshot,
  QueueEventListeners,
  RequestQueueOptions,
  DEFAULT_QUEUE_OPTIONS,
  DEFAULT_THROTTLING_CONFIG,
  createResponseSnapshot,
  snapshotToResponse,
  extractDomain,
  getResourceTypeFromUrl,
  getPriorityForResourceType,
} from "../types/queue";
import { RequestScheduler } from "./RequestScheduler";
import { DomainLimiterFactory } from "./DomainLimiter";
import { ThrottlingManager } from "./ThrottlingManager";
import { memoryManager } from "./MemoryManager";

/** Default tick between processing cycles (only used when work is possible). */
const QUEUE_TICK_MS = 10;
/** Upper bound for a single limiter-availability wait (re-evaluate periodically). */
const MAX_SCHEDULE_DELAY_MS = 30_000;
const DEFAULT_USER_AGENT =
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36";

// ---------------------------------------------------------------------------
// Fetch security policy (credentialed cross-origin / intranet exfiltration)
//
// Resource URLs are chosen by the archived page. With <all_urls> host
// permissions every response is readable by the extension, and the archive is
// uploaded — so a hostile page could otherwise pull the user's logged-in
// responses from other sites, or intranet/router pages, into its archive.
//   (a) only http/https is ever fetched;
//   (b) loopback / private / link-local / CGNAT / unique-local IP literals and
//       localhost / *.local / *.internal / single-label hosts are refused
//       unless the archived document is itself on such a host;
//   (c) cookies are only sent to the archived document's own origin / site.
// When the request carries no `documentUrl` the safe behaviour applies
// (credentials omitted, private hosts refused).
// Limitation: a public hostname that DNS-resolves to a private address
// cannot be detected from an extension (no resolver API).
// ---------------------------------------------------------------------------

/** Hostname suffixes that only resolve inside a local network. */
const INTERNAL_HOST_SUFFIXES = [
  ".localhost",
  ".local",
  ".internal",
  ".intranet",
  ".lan",
  ".home.arpa",
] as const;

function parseIPv4(host: string): number[] | null {
  const match = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(host);
  if (!match) return null;
  const octets = match.slice(1).map(Number);
  return octets.every((o) => o <= 255) ? octets : null;
}

function isPrivateIPv4([a, b]: number[]): boolean {
  return (
    a === 0 || // "this network"
    a === 10 || // RFC 1918
    a === 127 || // loopback
    (a === 100 && b >= 64 && b <= 127) || // CGNAT (RFC 6598)
    (a === 169 && b === 254) || // link-local
    (a === 172 && b >= 16 && b <= 31) || // RFC 1918
    (a === 192 && b === 168) || // RFC 1918
    (a === 192 && b === 0) || // IETF protocol assignments (192.0.0/24 + 192.0.2/24)
    (a === 198 && (b === 18 || b === 19)) || // benchmarking
    a >= 224 // multicast + reserved + broadcast
  );
}

/** Expand an IPv6 literal (no brackets) into 8 hextets, or null. */
function parseIPv6(host: string): number[] | null {
  let text = host;
  const tail: number[] = [];
  const v4 = /(\d{1,3}(?:\.\d{1,3}){3})$/.exec(text);
  if (v4) {
    const octets = parseIPv4(v4[1]);
    if (!octets) return null;
    tail.push((octets[0] << 8) | octets[1], (octets[2] << 8) | octets[3]);
    text = text.slice(0, -v4[1].length);
    if (text.endsWith(":") && !text.endsWith("::")) text = text.slice(0, -1);
  }
  const halves = text.split("::");
  if (halves.length > 2) return null;
  const toHextets = (part: string): number[] | null => {
    if (!part) return [];
    const out: number[] = [];
    for (const piece of part.split(":")) {
      if (!/^[0-9a-f]{1,4}$/i.test(piece)) return null;
      out.push(parseInt(piece, 16));
    }
    return out;
  };
  const head = toHextets(halves[0]);
  const rest = halves.length === 2 ? toHextets(halves[1]) : [];
  if (!head || !rest) return null;
  const explicit = head.length + rest.length + tail.length;
  if (halves.length === 1) {
    return explicit === 8 ? [...head, ...tail] : null;
  }
  if (explicit > 7) return null;
  return [...head, ...new Array(8 - explicit).fill(0), ...rest, ...tail];
}

function isPrivateIPv6(h: number[]): boolean {
  const allZeroPrefix = (n: number) => h.slice(0, n).every((x) => x === 0);
  if (allZeroPrefix(8)) return true; // ::
  if (allZeroPrefix(7) && h[7] === 1) return true; // ::1
  if ((h[0] & 0xfe00) === 0xfc00) return true; // fc00::/7 unique-local
  if ((h[0] & 0xffc0) === 0xfe80) return true; // fe80::/10 link-local
  if ((h[0] & 0xffc0) === 0xfec0) return true; // fec0::/10 site-local
  if ((h[0] & 0xff00) === 0xff00) return true; // multicast
  const embedded = [h[6] >> 8, h[6] & 0xff, h[7] >> 8, h[7] & 0xff];
  // IPv4-mapped (::ffff:a.b.c.d), IPv4-compatible (::a.b.c.d), NAT64 (64:ff9b::/96)
  if (allZeroPrefix(5) && (h[5] === 0xffff || h[5] === 0)) {
    return isPrivateIPv4(embedded);
  }
  if (h[0] === 0x64 && h[1] === 0xff9b && h.slice(2, 6).every((x) => x === 0)) {
    return isPrivateIPv4(embedded);
  }
  return false;
}

/** Whether a host is an IP literal (as normalized by the URL parser). */
function isIpLiteral(hostname: string): boolean {
  return hostname.startsWith("[") || parseIPv4(hostname) !== null;
}

/**
 * Whether a URL hostname (as normalized by `new URL()`: lower-case, IPv4
 * shorthand/hex canonicalized, IPv6 bracketed) is loopback, private,
 * link-local, CGNAT, unique-local, or an intranet-only name.
 */
export function isPrivateOrInternalHost(rawHostname: string): boolean {
  const hostname = rawHostname.toLowerCase().replace(/\.+$/, "");
  if (!hostname) return true;
  if (hostname.startsWith("[")) {
    const hextets = parseIPv6(hostname.slice(1, -1));
    return hextets === null ? true : isPrivateIPv6(hextets);
  }
  const ipv4 = parseIPv4(hostname);
  if (ipv4) return isPrivateIPv4(ipv4);
  if (hostname === "localhost") return true;
  if (INTERNAL_HOST_SUFFIXES.some((suffix) => hostname.endsWith(suffix))) {
    return true;
  }
  // Single-label names ("router", "intranet") resolve via local search domains.
  return !hostname.includes(".");
}

function parseHttpUrl(url: string | undefined): URL | null {
  if (!url) return null;
  try {
    const parsed = new URL(url);
    return parsed.protocol === "http:" || parsed.protocol === "https:"
      ? parsed
      : null;
  } catch {
    return null;
  }
}

/**
 * Policy check for a resource URL chosen by an archived page. Returns a
 * human-readable refusal reason, or null when the fetch is allowed.
 */
export function getFetchPolicyViolation(
  resourceUrl: string,
  documentUrl?: string,
): string | null {
  const resource = parseHttpUrl(resourceUrl);
  if (!resource) {
    return "only http(s) resource URLs may be fetched";
  }
  if (!isPrivateOrInternalHost(resource.hostname)) return null;
  const document = parseHttpUrl(documentUrl);
  if (
    document &&
    (document.hostname === resource.hostname ||
      isPrivateOrInternalHost(document.hostname))
  ) {
    // The user is deliberately archiving a page on this local network.
    return null;
  }
  return `private/intranet host ${resource.hostname} is not fetched for a public page`;
}

/**
 * Whether cookies may be sent with a resource fetch: only when the resource
 * is same-origin with the archived document, or same-site in the narrow
 * sense of being the document's host (minus a leading `www.`) or one of its
 * subdomains — never to a third-party origin chosen by the page, and never
 * downgraded from https to http. Without a document URL: never.
 */
export function shouldSendCredentials(
  resourceUrl: string,
  documentUrl?: string,
): boolean {
  const resource = parseHttpUrl(resourceUrl);
  const document = parseHttpUrl(documentUrl);
  if (!resource || !document) return false;
  if (resource.origin === document.origin) return true;
  if (document.protocol === "https:" && resource.protocol !== "https:") {
    return false;
  }
  if (isIpLiteral(resource.hostname) || isIpLiteral(document.hostname)) {
    return false; // IP literals: exact origin match only
  }
  const docHost = document.hostname.replace(/\.$/, "");
  const resHost = resource.hostname.replace(/\.$/, "");
  const base = docHost.startsWith("www.") ? docHost.slice(4) : docHost;
  if (!base.includes(".")) return false;
  return resHost === base || resHost.endsWith("." + base);
}

/** Composite abort handle: the download's own signal OR the per-request timeout. */
interface CompositeAbort {
  signal: AbortSignal;
  cleanup: () => void;
}

/**
 * Build a composite abort that fires when either the external signal aborts
 * (with the caller's reason) or the timeout elapses (with a TimeoutError
 * reason), so `requestTimeout` is actually enforced on every fetch.
 */
function createCompositeAbort(
  external: AbortSignal,
  timeoutMs: number,
): CompositeAbort {
  const composite = new AbortController();

  const timer = setTimeout(() => {
    composite.abort(
      new DOMException(
        `Request timed out after ${timeoutMs}ms`,
        "TimeoutError",
      ),
    );
  }, timeoutMs);

  const onExternalAbort = () => {
    clearTimeout(timer);
    const reason =
      external.reason ??
      new DOMException("The request was aborted", "AbortError");
    composite.abort(reason);
  };

  if (external.aborted) {
    onExternalAbort();
  } else {
    external.addEventListener("abort", onExternalAbort, { once: true });
  }

  return {
    signal: composite.signal,
    cleanup() {
      clearTimeout(timer);
      external.removeEventListener("abort", onExternalAbort);
    },
  };
}

/** Classify an abort rejection as a queue error category, or null if not an abort. */
function classifyAbort(
  error: unknown,
  external: AbortSignal,
  timeoutMs: number,
): RequestQueueError | null {
  if (external.aborted) {
    return new RequestQueueError("Request cancelled", "cancelled");
  }
  if ((error as { name?: string })?.name === "TimeoutError") {
    return new RequestQueueError(
      `Request timed out after ${timeoutMs}ms`,
      "timeout",
    );
  }
  return null;
}

/** Wrap an unknown failure as a categorized queue error. */
function toRequestQueueError(
  error: unknown,
  category: RequestErrorCategory,
): RequestQueueError {
  if (error instanceof RequestQueueError) {
    return error;
  }
  const message = error instanceof Error ? error.message : String(error);
  return new RequestQueueError(message || "Network request failed", category, {
    cause: error,
  });
}

/** Parse a Retry-After header (seconds or HTTP-date) into milliseconds. */
function parseRetryAfterHeader(headers: Headers): number | undefined {
  const value = headers.get("Retry-After");
  if (!value) {
    return undefined;
  }
  const seconds = Number(value);
  if (Number.isFinite(seconds) && seconds >= 0) {
    return Math.round(seconds * 1000);
  }
  const dateMs = Date.parse(value);
  if (!Number.isNaN(dateMs)) {
    return Math.max(0, dateMs - Date.now());
  }
  return undefined;
}

export class RequestQueue {
  private options: RequestQueueOptions;
  private scheduler: RequestScheduler;
  private throttlingManager: ThrottlingManager;
  private activeRequests: Map<string, ActiveRequest> = new Map();
  private isProcessing: boolean = false;
  private processingTimer: NodeJS.Timeout | null = null;
  private nextProcessingAt: number = 0;
  /** Suppresses prompt re-scheduling while deferred requests are re-queued. */
  private isRequeueingDeferred: boolean = false;
  private requestCounter: number = 0;
  /**
   * Results whose body was fetched WITH cookies. They are never put in the
   * URL-keyed dedup cache, so a credentialed response for one archived site
   * can never be served to another download that merely names the same URL.
   */
  private credentialedResults: WeakSet<RequestResult> = new WeakSet();
  /**
   * Pending detached retries (requestId → timer + request). Tracked so a
   * scoped (`clearDownload`) or full (`clear`) teardown can cancel retry
   * bookkeeping that would otherwise re-enqueue a request after its download
   * has finished — an orphan fetch whose result is never uploaded.
   */
  private retryTimers: Map<
    string,
    { timer: NodeJS.Timeout; request: QueuedRequest }
  > = new Map();

  constructor(options?: Partial<RequestQueueOptions>) {
    this.options = { ...DEFAULT_QUEUE_OPTIONS, ...options };

    // Initialize components. The scheduler receives the wrapped listeners
    // below (setupEventListeners integrates queue-level caching, retries and
    // scheduling) — passing the raw user listeners here would silently bypass
    // that integration for instances configured via the constructor.
    this.scheduler = new RequestScheduler();
    this.throttlingManager = new ThrottlingManager(this.options.throttling);

    // Set up event listeners
    this.setupEventListeners();
    this.scheduler.setEventListeners(this.options.eventListeners ?? {});

    // Start processing
    this.startProcessing();
  }

  /**
   * Add a request to the queue
   */
  public async enqueue(
    request: Omit<QueuedRequest, "id" | "status" | "queuedAt">,
  ): Promise<string> {
    // Generate unique ID
    const id = this.generateRequestId();

    // Fetch security policy: refuse non-http(s) schemes and private/intranet
    // hosts for public pages before any domain limiter (robots.txt probe) or
    // dedup-cache lookup touches the URL.
    const violation = getFetchPolicyViolation(request.url, request.documentUrl);
    if (violation) {
      const error = new RequestQueueError(
        `Blocked ${request.url}: ${violation}`,
        "blocked",
      );
      if (request.onError) {
        request.onError(error);
        return id;
      }
      throw error;
    }

    // Extract domain
    const domain = extractDomain(request.url);

    // Determine resource type if not provided
    const resourceType =
      request.resourceType || getResourceTypeFromUrl(request.url);

    // Determine priority if not provided
    const priority =
      request.priority || getPriorityForResourceType(resourceType);

    // Check for duplicates — the cached result is a snapshot-backed
    // RequestResult whose response is independently readable per consumer.
    if (this.throttlingManager.isDuplicateRequest(request.url)) {
      const cachedResult = this.throttlingManager.getCachedResult(request.url);
      if (cachedResult && request.onComplete) {
        request.onComplete(cachedResult);
      }
      return id;
    }

    // Create full request object
    const fullRequest: QueuedRequest = {
      ...request,
      id,
      status: RequestStatus.QUEUED,
      queuedAt: Date.now(),
      priority,
      resourceType,
      domain,
      retryCount: request.retryCount || 0,
      estimatedSize: request.estimatedSize || 0,
    };

    // Add to scheduler
    this.scheduler.enqueue(fullRequest);

    return id;
  }

  /**
   * Get queue statistics
   */
  public getStats(): {
    queued: number;
    active: number;
    completed: number;
    failed: number;
    adaptiveConcurrency: number;
    memoryPressureLevel: string;
    networkQuality: string;
    processingRate: number;
  } {
    const schedulerStats = this.scheduler.getStats();
    const throttlingStats = this.throttlingManager.getStats();

    return {
      queued: schedulerStats.queued,
      active: schedulerStats.active,
      completed: schedulerStats.completed,
      failed: schedulerStats.failed,
      adaptiveConcurrency: throttlingStats.adaptiveConcurrency,
      memoryPressureLevel: throttlingStats.memoryPressureLevel,
      networkQuality: throttlingStats.networkQuality,
      processingRate: schedulerStats.processingRate,
    };
  }

  /**
   * Get all queued requests
   */
  public getQueuedRequests(): QueuedRequest[] {
    return this.scheduler.getQueuedRequests();
  }

  /**
   * Get all active requests
   */
  public getActiveRequests(): ActiveRequest[] {
    return Array.from(this.activeRequests.values());
  }

  /**
   * Cancel a request
   */
  public cancelRequest(requestId: string): boolean {
    // Abort in-flight requests first — the scheduler only does bookkeeping
    // for its own active map and would otherwise swallow the cancellation.
    // The rejection path releases the queue slot and memory, and reports a
    // categorized "cancelled" error.
    const activeRequest = this.activeRequests.get(requestId);
    if (activeRequest) {
      activeRequest.controller.abort();
      return true;
    }

    // Try to cancel in scheduler (still-queued requests)
    return this.scheduler.cancelRequest(requestId);
  }

  /**
   * Pause processing
   */
  public pause(): void {
    this.isProcessing = false;
    if (this.processingTimer) {
      clearTimeout(this.processingTimer);
      this.processingTimer = null;
      this.nextProcessingAt = 0;
    }
    // Stop the scheduler's 1 ms self-rescheduling loop too — a paused queue
    // must not keep a busy timer alive while work is queued (design D3).
    this.scheduler.pause();
  }

  /**
   * Resume processing
   */
  public resume(): void {
    this.isProcessing = true;
    // Restart the scheduler's loop, then the queue's own — both loops pick
    // up already-queued work (design D3).
    this.scheduler.resume();
    this.scheduleProcessing();
  }

  /**
   * Clear all requests (global teardown).
   *
   * ONLY safe when no other download is active — callers gate this on the
   * active-downloads tracking (see download-core's finally). It aborts every
   * in-flight request and drops every queued request of ALL downloads.
   */
  public clear(): void {
    // Cancel pending detached retries first — a cleared request must never
    // re-enqueue itself after teardown (orphan fetch).
    for (const entry of this.retryTimers.values()) {
      clearTimeout(entry.timer);
    }
    this.retryTimers.clear();

    // Design D2 — settle before dropping. Settle every in-flight request
    // BEFORE removing its map entry, and release the domain-limiter slot it
    // holds. Each aborted fetch rejects later, but its failRequest /
    // completeRequest early-returns (map entry already gone) make that late
    // rejection a no-op BY CONSTRUCTION — the early-return is the
    // double-settlement guard, so a late rejection can neither re-fire
    // onError nor re-release the limiter slot.
    const settledIds = new Set<string>();
    for (const activeRequest of this.activeRequests.values()) {
      settledIds.add(activeRequest.request.id);
      activeRequest.controller.abort();
      if (activeRequest.request.onError) {
        activeRequest.request.onError(
          new RequestQueueError("Request queue cleared", "cancelled"),
        );
      }
      DomainLimiterFactory.getLimiter(
        activeRequest.request.domain,
      ).completeRequest();
    }
    this.activeRequests.clear();

    // Clear scheduler; settle the dropped queued requests so awaiting
    // handlers resolve instead of hanging on a promise that never settles.
    // The scheduler's active entries are the same objects settled above —
    // the settledIds guard keeps this idempotent should the two maps ever
    // diverge.
    const dropped = this.scheduler.clear();
    // Defense in depth for design D2 ("exactly once"): a duplicate entry in
    // `dropped` (same id in queue AND active) must never settle twice.
    const droppedSeen = new Set<string>();
    for (const request of dropped) {
      if (settledIds.has(request.id) || droppedSeen.has(request.id)) {
        continue;
      }
      droppedSeen.add(request.id);
      if (request.onError) {
        request.onError(
          new RequestQueueError("Request queue cleared", "cancelled"),
        );
      }
    }
  }

  /**
   * Scoped teardown for ONE download (concurrent-downloads spec / design D7).
   *
   * Purges ONLY the per-download state tagged with `downloadId`:
   *  - pending detached retry timers,
   *  - still-queued / deferred requests (their error callbacks settle),
   *  - in-flight requests (aborted so they settle via their own error path).
   *
   * Global concerns — domain limiters, throttling/congestion signals,
   * scheduler concurrency, and the URL-keyed dedup cache — are untouched, so
   * a finishing download can never destroy another active download's state.
   */
  public clearDownload(downloadId: string): void {
    if (!downloadId) {
      return;
    }

    // 1. Cancel this download's pending detached retries.
    for (const [requestId, entry] of this.retryTimers) {
      if (entry.request.downloadId === downloadId) {
        clearTimeout(entry.timer);
        this.retryTimers.delete(requestId);
      }
    }

    // 2. Abort this download's in-flight requests — each settles through the
    //    normal cancellation path (fetch rejects → failRequest → release).
    for (const activeRequest of this.activeRequests.values()) {
      if (activeRequest.request.downloadId === downloadId) {
        activeRequest.controller.abort();
      }
    }

    // 3. Purge this download's still-queued requests, settling their error
    //    callbacks so awaiting handlers resolve instead of hanging.
    const purged = this.scheduler.removeQueuedForDownload(downloadId);
    for (const request of purged) {
      if (request.onError) {
        request.onError(
          new RequestQueueError("Download finished", "cancelled"),
        );
      }
    }
  }

  /**
   * Shutdown the queue
   */
  public shutdown(): void {
    this.clear();
    this.pause();
    this.scheduler.shutdown();
    this.throttlingManager.shutdown();
  }

  /**
   * Get current event listeners
   */
  public getEventListeners(): QueueEventListeners | undefined {
    return this.options.eventListeners;
  }

  /**
   * Set event listeners
   */
  public setEventListeners(listeners: QueueEventListeners): void {
    this.options.eventListeners = listeners;
    // Re-wrap listeners to ensure queue integration
    this.setupEventListeners();
    // Update scheduler with wrapped listeners
    this.scheduler.setEventListeners(this.options.eventListeners);
    // Update throttling manager
    this.throttlingManager.setEventListeners(this.options.eventListeners);
  }

  /**
   * Update configuration
   */
  public updateConfig(options: Partial<RequestQueueOptions>): void {
    this.options = { ...this.options, ...options };

    if (options.throttling) {
      this.throttlingManager.updateConfig(options.throttling);
    }
  }

  /**
   * Set up event listeners
   */
  private setupEventListeners(): void {
    // Override scheduler event listeners to integrate with queue
    const originalListeners = this.options.eventListeners || {};

    const wrappedListeners: QueueEventListeners = {
      ...originalListeners,

      onQueued: (request) => {
        if (originalListeners.onQueued) {
          originalListeners.onQueued(request);
        }
        // Deferred re-queues schedule their own limiter-availability wait; a
        // prompt tick here would degenerate into the old 10ms busy-spin.
        if (!this.isRequeueingDeferred) {
          this.scheduleProcessing();
        }
      },

      onStart: (request) => {
        if (originalListeners.onStart) {
          originalListeners.onStart(request);
        }
      },

      onComplete: (result) => {
        // Cache successful results (large bodies are skipped by the manager).
        // Credentialed bodies are never shared through the URL-keyed cache.
        if (!this.credentialedResults.has(result)) {
          this.throttlingManager.cacheRequestResult(result.url, result);
        }

        if (originalListeners.onComplete) {
          originalListeners.onComplete(result);
        }
      },

      onError: (request, error) => {
        // Handle retries - only retry transient errors, not permanent ones.
        // This MUST be the same decision `failRequest` gates the handler
        // settlement on: both derive from `shouldRetryRequest` so retry
        // scheduling and the terminal-outcome gate cannot disagree (design
        // D1 — retry owns the failure signal).
        if (this.shouldRetryRequest(request, error)) {
          this.retryRequest(request);
        } else {
          if (originalListeners.onError) {
            originalListeners.onError(request, error);
          }
        }
      },

      onEmpty: () => {
        if (originalListeners.onEmpty) {
          originalListeners.onEmpty();
        }
      },
    };

    this.options.eventListeners = wrappedListeners;
  }

  /**
   * Start processing loop
   */
  private startProcessing(): void {
    this.isProcessing = true;
    this.scheduleProcessing();
  }

  /**
   * Schedule the next processing cycle.
   *
   * Coalesced: the earliest requested run wins so completion ticks stay
   * prompt, while a long limiter-availability wait is not broken by a storm
   * of prompt ticks from deferred re-queues.
   */
  private scheduleProcessing(delayMs: number = QUEUE_TICK_MS): void {
    if (!this.isProcessing) {
      return;
    }

    const desiredAt = Date.now() + Math.max(0, delayMs);

    if (this.processingTimer) {
      if (this.nextProcessingAt <= desiredAt) {
        return; // An earlier (or equal) run is already scheduled
      }
      clearTimeout(this.processingTimer);
    }

    this.nextProcessingAt = desiredAt;
    this.processingTimer = setTimeout(
      () => {
        this.processingTimer = null;
        this.processQueue();
      },
      Math.max(0, desiredAt - Date.now()),
    );
  }

  /**
   * Re-queue deferred requests without triggering prompt processing ticks.
   */
  private requeueDeferred(requests: QueuedRequest[]): void {
    if (requests.length === 0) {
      return;
    }
    this.isRequeueingDeferred = true;
    try {
      for (const request of requests) {
        this.scheduler.enqueue(request);
      }
    } finally {
      this.isRequeueingDeferred = false;
    }
  }

  /**
   * Process the queue.
   *
   * Fair scheduling: the loop scans past requests whose domain limiter is
   * saturated and starts requests to ready domains. When every queued
   * request is limiter-blocked, it waits on the nearest limiter availability
   * instead of polling at a fixed interval.
   */
  private async processQueue(): Promise<void> {
    if (!this.isProcessing) {
      return;
    }

    let deferredCount = 0;
    let globalThrottleBlocked = false;
    let nearestDomainWaitMs = Number.POSITIVE_INFINITY;
    const requestsToStart: QueuedRequest[] = [];
    const deferred: QueuedRequest[] = [];

    try {
      // Get adaptive concurrency limit
      const maxConcurrency = this.throttlingManager.getAdaptiveConcurrency();

      while (
        this.activeRequests.size + requestsToStart.length <
        maxConcurrency
      ) {
        const request = this.scheduler.getNextRequest();

        if (!request) {
          break; // No more processable requests
        }

        // Check if we should throttle globally (memory/network pressure)
        if (this.throttlingManager.shouldThrottleRequest()) {
          deferred.push(request);
          globalThrottleBlocked = true;
          break;
        }

        // Check domain rate limiting — remember when this domain frees up
        // and keep scanning so other domains are not starved (no
        // head-of-line blocking).
        const domainLimiter = DomainLimiterFactory.getLimiter(request.domain);
        if (!domainLimiter.canMakeRequest()) {
          nearestDomainWaitMs = Math.min(
            nearestDomainWaitMs,
            Math.max(domainLimiter.getWaitTime(), 1),
          );
          deferred.push(request);
          deferredCount++;
          continue;
        }

        requestsToStart.push(request);
      }
    } catch (error) {
      // An internal throw (adaptive concurrency, throttle check, limiter
      // lookup, dequeue) must never strand a non-empty scheduler: log it and
      // re-schedule so the queue gets another cycle.
      console.warn("RequestQueue: processing cycle failed", error);
      this.scheduleProcessing();
    }

    // Requests whose head domain is saturated go back, order preserved.
    this.requeueDeferred(deferred);

    // Start all eligible requests in parallel
    for (const request of requestsToStart) {
      // Start the request without awaiting to avoid blocking the queue processing
      this.startRequest(request).catch(() => {
        // Ignore
      });
    }

    if (!this.isProcessing || this.scheduler.isEmpty()) {
      return;
    }

    if (globalThrottleBlocked) {
      // Retry after the throttle delay has elapsed
      const throttleDelay = Math.max(
        this.throttlingManager.getThrottleDelay(),
        QUEUE_TICK_MS,
      );
      this.scheduleProcessing(throttleDelay);
    } else if (requestsToStart.length === 0 && deferredCount > 0) {
      // Nothing was started and every queued request is blocked by its
      // domain limiter — wait for the nearest limiter availability instead
      // of busy-spinning. (If requests WERE started, their completion
      // callbacks trigger the next processing cycle.)
      const waitMs = Math.min(
        Math.max(nearestDomainWaitMs, QUEUE_TICK_MS),
        MAX_SCHEDULE_DELAY_MS,
      );
      this.scheduleProcessing(waitMs);
    }
    // else: requests were started (or nothing is deferrable) — their
    // completion callbacks trigger the next processing cycle.
  }

  /**
   * Start a request
   */
  private async startRequest(request: QueuedRequest): Promise<void> {
    const startTime = Date.now();
    const controller = new AbortController();

    // Create active request
    const activeRequest: ActiveRequest = {
      request,
      controller,
      startTime,
      progress: {
        requestId: request.id,
        bytesDownloaded: 0,
        totalBytes: request.estimatedSize,
        progress: 0,
        downloadSpeed: 0,
        eta: 0,
      },
    };

    this.activeRequests.set(request.id, activeRequest);

    // Update domain limiter. Read the pending wait BEFORE recording the
    // dispatch — otherwise the just-recorded timestamp would count against
    // this very request and add a spurious full rate-window delay.
    const domainLimiter = DomainLimiterFactory.getLimiter(request.domain);
    const domainDelay = domainLimiter.getWaitTime();
    domainLimiter.startRequest();

    try {
      // Notify start
      if (this.options.eventListeners?.onStart) {
        this.options.eventListeners.onStart(request);
      }

      // Apply throttle delay if needed
      const throttleDelay = this.throttlingManager.getThrottleDelay();
      if (throttleDelay > 0) {
        await this.delay(throttleDelay);
      }

      // Apply domain rate limit delay if needed
      if (domainDelay > 0) {
        await this.delay(domainDelay);
      }

      // Execute the request
      const result = await this.executeRequest(request, controller);

      // Memory accounting: usage increases when the response is received
      // (actual byte length), and is released in `finally` below.
      memoryManager.trackResourceAllocation(request.id, result.size, {
        url: request.url,
        type: request.resourceType,
      });

      // Record success
      const duration = Date.now() - startTime;
      this.throttlingManager.recordRequest(duration, true);
      domainLimiter.adjustRateLimit(result.snapshot.status);

      // Complete the request
      this.completeRequest(request.id, result);
    } catch (error) {
      // Record failure
      const duration = Date.now() - startTime;
      this.throttlingManager.recordRequest(duration, false);

      // Adjust the domain limiter, threading Retry-After hints from
      // 429/Retry-After responses into the rate adjustment.
      const status =
        error instanceof RequestQueueError ? (error.status ?? 0) : 0;
      const retryAfterMs =
        error instanceof RequestQueueError ? error.retryAfterMs : undefined;
      domainLimiter.adjustRateLimit(status, retryAfterMs);

      // Fail the request
      this.failRequest(
        request.id,
        error instanceof Error ? error : new Error(String(error)),
      );
    } finally {
      // Memory accounting is bound to the request lifecycle: every exit path
      // (completed, failed, cancelled) releases the allocation.
      memoryManager.releaseResource(request.id);
    }
  }

  /**
   * Delay helper
   */
  private delay(ms: number): Promise<void> {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  /**
   * Execute a request with fallback strategies for CORS-blocked resources.
   *
   * - Enforces `requestTimeout` via a composite abort (external signal + timeout).
   * - Credentials (cookies) are sent only when the resource is same-origin /
   *   same-site with the archived document (`request.documentUrl`); otherwise
   *   and when no document URL is known, `credentials: "omit"`. A credentialed
   *   4xx is retried once cookieless; a credentialed redirect is not followed
   *   with cookies but re-requested cookieless.
   * - A response whose final (redirected) URL violates the fetch policy
   *   (non-http(s) / private host for a public page) is refused unread.
   * - Opaque (`no-cors`) responses are flagged on the result, never read.
   * - The no-cors fallback is kept only for images (cacheable/usable); the
   *   spec-illegal navigate-mode fallback has been removed.
   */
  private async executeRequest(
    request: QueuedRequest,
    controller: AbortController,
  ): Promise<RequestResult> {
    const startTime = Date.now();

    // Extract origin from request URL for Referer header
    let referer = "";
    try {
      const urlObj = new URL(request.url);
      referer = urlObj.origin + "/";
    } catch {
      // If URL parsing fails, skip referer
    }

    // Split caller hints that are not fetch-init properties
    const requestFetchOptions: Record<string, unknown> = {
      ...(request.fetchOptions ?? {}),
    };
    const timeoutHint =
      typeof requestFetchOptions.timeout === "number"
        ? requestFetchOptions.timeout
        : undefined;
    delete requestFetchOptions.timeout;
    delete requestFetchOptions.retries;
    const userHeaders = (requestFetchOptions.headers ?? {}) as Record<
      string,
      string
    >;
    delete requestFetchOptions.headers;

    // Enforce requestTimeout (callers may pass a per-request hint)
    const timeoutMs =
      timeoutHint ??
      this.options.throttling?.requestTimeout ??
      DEFAULT_THROTTLING_CONFIG.requestTimeout;
    const composite = createCompositeAbort(controller.signal, timeoutMs);

    const buildInit = (
      credentials: RequestCredentials,
      mode: RequestMode,
      redirect: RequestRedirect = "follow",
    ): RequestInit => ({
      method: "GET",
      headers: {
        "User-Agent": DEFAULT_USER_AGENT,
        Accept: this.getAcceptHeader(request.resourceType),
        "Cache-Control": "no-cache",
        Referer: referer,
        Origin: referer ? referer.replace(/\/$/, "") : "",
        ...userHeaders,
      },
      ...requestFetchOptions,
      // Security-relevant init always wins over caller fetch options: the
      // credentials policy, mode/redirect handling, and the composite signal
      // (timeout and cancellation cannot be bypassed).
      mode,
      redirect,
      credentials,
      signal: composite.signal,
    });

    // Cookies only for the archived document's own origin/site (security
    // policy (c)); third-party and document-less requests go cookieless.
    const credentialed = shouldSendCredentials(
      request.url,
      request.documentUrl,
    );

    /** Refuse a response whose final (post-redirect) URL violates policy. */
    const assertFinalUrlAllowed = (res: Response): void => {
      const finalUrl = res.url;
      if (!finalUrl || finalUrl === request.url) return;
      const violation = getFetchPolicyViolation(finalUrl, request.documentUrl);
      if (violation) {
        throw new RequestQueueError(
          `Blocked redirect ${request.url} -> ${finalUrl}: ${violation}`,
          "blocked",
        );
      }
    };

    let response: Response | undefined;
    let opaque = false;
    /** Whether the response finally used carries cookie-authenticated data. */
    let usedCredentials = false;

    try {
      try {
        if (credentialed) {
          usedCredentials = true;
          // Credentialed fetch so session cookies reach the archived site's
          // own logged-in/private assets. Redirects are NOT followed with
          // cookies attached (a same-site open redirect must not carry them
          // to another site): a redirect is re-requested cookieless below.
          response = await fetch(
            request.url,
            buildInit("include", "cors", "manual"),
          );
          if (response.type === "opaqueredirect") {
            usedCredentials = false;
            response = await fetch(request.url, buildInit("omit", "cors"));
          } else if (
            !response.ok &&
            response.status >= 400 &&
            response.status < 500
          ) {
            // One cookieless retry — some servers reject requests that
            // carry cookies they do not recognize.
            usedCredentials = false;
            response = await fetch(request.url, buildInit("omit", "cors"));
          }
        } else {
          response = await fetch(request.url, buildInit("omit", "cors"));
        }
        assertFinalUrlAllowed(response);

        if (!response.ok) {
          throw new RequestQueueError(
            `HTTP ${response.status}: ${response.statusText}`,
            "http",
            {
              status: response.status,
              retryAfterMs: parseRetryAfterHeader(response.headers),
            },
          );
        }
      } catch (error) {
        // Timeout and download-cancellation aborts are terminal.
        const abortError = classifyAbort(error, controller.signal, timeoutMs);
        if (abortError) {
          throw abortError;
        }

        // A definitive HTTP response (already retried cookieless on 4xx) is
        // terminal: the no-cors fallback exists for network/CORS-type
        // failures only, and re-requesting a 404/410/5xx would just add
        // fetches the spec forbids ("one cookieless retry on 4xx").
        if (
          error instanceof RequestQueueError &&
          (error.category === "http" || error.category === "blocked")
        ) {
          throw error;
        }

        // Network-level failure. Keep the no-cors fallback for images only
        // (cacheable/usable cases) — never for text or documents.
        if (request.resourceType !== ResourceType.IMAGE) {
          throw toRequestQueueError(error, "network");
        }

        try {
          usedCredentials = false;
          response = await fetch(request.url, buildInit("omit", "no-cors"));
          opaque = response.type === "opaque";
          if (!opaque) assertFinalUrlAllowed(response);
          if (!opaque && !response.ok) {
            throw new RequestQueueError(
              `HTTP ${response.status}: ${response.statusText}`,
              "http",
              { status: response.status },
            );
          }
        } catch (fallbackError) {
          const fallbackAbort = classifyAbort(
            fallbackError,
            controller.signal,
            timeoutMs,
          );
          throw fallbackAbort ?? toRequestQueueError(fallbackError, "network");
        }
      }

      if (!response) {
        throw new RequestQueueError(
          `Failed to fetch ${request.url}: all strategies exhausted`,
          "network",
        );
      }

      // Read the body exactly once and keep an immutable snapshot; every
      // consumer gets an independently readable result. Opaque bodies are
      // never read — they are flagged instead.
      let bytes: Uint8Array | null = null;
      if (!opaque) {
        bytes = new Uint8Array(await response.arrayBuffer());
      }

      const snapshot: ResponseSnapshot = createResponseSnapshot(
        response,
        bytes,
      );
      if (opaque) {
        snapshot.type = "opaque";
      }

      const result: RequestResult = {
        requestId: request.id,
        url: request.url,
        duration: Date.now() - startTime,
        size: bytes ? bytes.byteLength : 0,
        fromCache: false,
        snapshot,
        type: snapshot.type,
        get response() {
          // Fresh Response per access — consumers never share a consumed body.
          return snapshotToResponse(snapshot);
        },
      };

      if (usedCredentials) {
        this.credentialedResults.add(result);
      }

      return result;
    } finally {
      composite.cleanup();
    }
  }

  /**
   * Complete a request
   */
  private completeRequest(requestId: string, result: RequestResult): void {
    const activeRequest = this.activeRequests.get(requestId);
    if (!activeRequest) {
      return;
    }

    // Update domain limiter
    const domainLimiter = DomainLimiterFactory.getLimiter(
      activeRequest.request.domain,
    );
    domainLimiter.completeRequest();

    // Remove from active requests
    this.activeRequests.delete(requestId);

    // Complete in scheduler
    this.scheduler.completeRequest(requestId, result);

    // Call completion callback
    if (activeRequest.request.onComplete) {
      activeRequest.request.onComplete(result);
    }

    // Trigger next processing cycle
    this.scheduleProcessing();
  }

  /**
   * Fail a request
   */
  private failRequest(requestId: string, error: Error): void {
    const activeRequest = this.activeRequests.get(requestId);
    if (!activeRequest) {
      return;
    }

    // Design D1 — retry owns the failure signal. Decide retry vs terminal
    // BEFORE `scheduler.failRequest` fires the wrapped onError listener:
    // for a retryable error that listener schedules the detached retry,
    // which increments retryCount and would flip this decision. The
    // handler's onError fires ONLY on the terminal outcome; when a retry is
    // scheduled the handler stays pending and is settled later by the
    // retry's final outcome (success → completeRequest → onComplete,
    // exhaustion → terminal failRequest → onError).
    const willRetry = this.shouldRetryRequest(activeRequest.request, error);

    // Update domain limiter
    const domainLimiter = DomainLimiterFactory.getLimiter(
      activeRequest.request.domain,
    );
    domainLimiter.completeRequest();

    // Remove from active requests
    this.activeRequests.delete(requestId);

    // Fail in scheduler — fires the wrapped onError listener, which
    // schedules the detached retry for retryable errors using the same
    // `shouldRetryRequest` decision computed above (same pre-increment
    // state, so the two can never disagree).
    this.scheduler.failRequest(requestId, error);

    // Call error callback ONLY when the outcome is terminal
    if (!willRetry && activeRequest.request.onError) {
      activeRequest.request.onError(error);
    }

    // Trigger next processing cycle
    this.scheduleProcessing();
  }

  /**
   * Single source of truth for the retry decision (design D1). Both the
   * wrapped onError listener (retry scheduling) and `failRequest` (the
   * terminal-outcome gate on handler settlement) derive from this, so they
   * cannot disagree. Must be evaluated on the PRE-increment retryCount —
   * `retryRequest` increments only afterwards.
   */
  private shouldRetryRequest(request: QueuedRequest, error: Error): boolean {
    const maxRetries =
      this.options.throttling?.maxRetries ??
      DEFAULT_THROTTLING_CONFIG.maxRetries;
    return request.retryCount < maxRetries && this.isRetryableError(error);
  }

  /**
   * Check if an error is retryable (transient) or permanent
   * Permanent errors like 404, 403 should not be retried as they will always fail
   */
  private isRetryableError(error: Error): boolean {
    if (error instanceof RequestQueueError) {
      switch (error.category) {
        case "cancelled":
          // The download was stopped on purpose — never retry.
          return false;
        case "blocked":
          // Refused by the fetch security policy — permanent.
          return false;
        case "timeout":
          // A full requestTimeout already elapsed on the attempt and the
          // download has moved on (the asset is recorded as failed). A
          // detached retry would fire after finalization as an orphan fetch
          // whose result is never uploaded — terminal, like cancellation.
          return false;
        case "http": {
          const statusCode = error.status ?? 0;

          // 4xx Client Errors - generally not retryable. Exceptions:
          // 408 Request Timeout and 429 Too Many Requests.
          if (statusCode >= 400 && statusCode < 500) {
            return statusCode === 408 || statusCode === 429;
          }

          // 5xx server errors and anything else are transient.
          return true;
        }
        default:
          // Timeouts and network failures are transient.
          return true;
      }
    }

    // Legacy message-based classification for errors from other layers
    const message = error.message;

    const httpMatch = message.match(/HTTP (\d+)/);
    if (httpMatch) {
      const statusCode = parseInt(httpMatch[1]);

      if (statusCode >= 400 && statusCode < 500) {
        return statusCode === 408 || statusCode === 429;
      }
      if (statusCode >= 500) {
        return true;
      }
    }

    return true;
  }

  /**
   * Retry a request
   */
  private retryRequest(request: QueuedRequest): void {
    // Increment retry count
    request.retryCount++;

    // Calculate backoff delay
    const baseDelay =
      this.options.throttling?.backoffBase ??
      DEFAULT_THROTTLING_CONFIG.backoffBase;
    const maxDelay =
      this.options.throttling?.maxBackoffDelay ??
      DEFAULT_THROTTLING_CONFIG.maxBackoffDelay;
    const delay = Math.min(
      baseDelay * Math.pow(2, request.retryCount - 1),
      maxDelay,
    );

    // Schedule retry — tracked so a scoped/full clear can cancel it (an
    // untracked timer would re-enqueue after the download finished).
    const timer = setTimeout(() => {
      this.retryTimers.delete(request.id);
      // Re-queue the request
      this.scheduler.enqueue(request);

      // Notify retry
      if (this.options.eventListeners?.onRetry) {
        this.options.eventListeners.onRetry(request, request.retryCount);
      }
    }, delay);
    this.retryTimers.set(request.id, { timer, request });
  }

  /**
   * Generate unique request ID
   */
  private generateRequestId(): string {
    return `req-${Date.now()}-${++this.requestCounter}-${Math.random().toString(36).substr(2, 9)}`;
  }

  /**
   * Get Accept header for resource type
   */
  private getAcceptHeader(resourceType: ResourceType): string {
    switch (resourceType) {
      case ResourceType.HTML:
        return "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8";

      case ResourceType.CSS:
        return "text/css,*/*;q=0.1";

      case ResourceType.JS:
        return "application/javascript,text/javascript,*/*;q=0.1";

      case ResourceType.IMAGE:
        return "image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8";

      case ResourceType.FONT:
        return "font/woff2,font/woff,font/ttf,font/otf,application/font-woff,*/*;q=0.1";

      case ResourceType.DOCUMENT:
        return "application/pdf,application/msword,application/vnd.openxmlformats-officedocument.wordprocessingml.document,*/*;q=0.5";

      default:
        return "*/*";
    }
  }
}

// Singleton instance
export const requestQueue = new RequestQueue();
