## Context

The monolith is one uvicorn worker in one container (`server/docker-compose.yml:35`), with a 2 GB memory limit and `oom_kill_disable: true` (`:57-61`). All tenants share one storage volume. Today's abuse controls are all per-key or per-exact-IP:

| Control                                  | Where                                    | Gap                                                                                  |
| ---------------------------------------- | ---------------------------------------- | ------------------------------------------------------------------------------------ |
| 5/min per-IP registration limiter        | `rate_limiter.py:129`, `auth.py:215`     | ~7,200 keys/IP/day; IPv6 /64 rotation bypasses it entirely                           |
| Per-instance limiter                     | `auth.py:284`                            | Only when `client_id` is sent; omitting it skips it                                  |
| 20 active / 200 per day sessions per key | `config.py:30-31`, `sessions.py:443-501` | Count-then-insert race; unbounded across keys                                        |
| 1000 MB per session                      | `config.py:18`                           | No per-client or global byte budget                                                  |
| 507 at ≥95% disk                         | `quota.py:75-102`                        | All-or-nothing: denies every tenant at once                                          |
| Aggressive cleanup                       | `cleanup.py:477-581`                     | Never evicts active sessions; pass 3 evicts the largest READY consumer first         |
| Stale-active → failed                    | `cleanup.py:278-281`                     | Inactivity-based only; a trickle upload every <30 min keeps a session active forever |

Memory: the gzip resource path holds compressed bytes, a `bytes()` copy, the inflate `bytearray` and the final `bytes()` copy at the same time (`resources.py:66,102,356-376`). The HTML chunk path holds a ≤48 MB parsed JSON string plus two `.encode()` copies (`html.py:130,149`). Both run synchronously on the event loop.

`TRUST_PROXY` production enforcement is owned by `harden-login-security` (D7). Public `/health` detail and docs are owned by `harden-prod-api-surface`. This design assumes both land and does not touch those areas.

## Goals / Non-Goals

**Goals:**

- One anonymous actor cannot push the volume to the hard limit or evict other tenants' data.
- Per-request peak memory for uploads is bounded and small (≤ a few MB above the stored bytes). Concurrent heavy uploads are bounded so worst-case memory fits the container.
- Memory exhaustion leads to a restart, not a hang.
- No client-controlled string reaches a filesystem path or `rmtree` without enum validation and confinement.

**Non-Goals:**

- Paid plans and plan-aware quotas (the v1 quotas are plan-independent, consistent with `api-abuse-hardening` D5).
- Distributed or Redis-backed rate limiting (single-worker process; in-memory remains acceptable).
- CAPTCHA or proof-of-work on registration.
- Proxy-trust enforcement (see `harden-login-security`).

## Decisions

### D1: Per-client stored-byte quota, enforced at upload time

- New setting `max_storage_per_client_mb` (default 5120). Usage is `SUM(sessions.total_size)` over the client's non-expired sessions, plus the in-flight session's measured total, which the upload paths already compute under the session lock (`lock_session_for_quota`).
- Checked at session creation (reject if already at quota) and on every resource/HTML upload (reject the upload that would cross it). The response is 507 with `error: storage_quota_exceeded`, `quota_bytes` and `used_bytes`.
- _Alternative_: lower `max_session_size_mb`. Rejected, because it hurts legitimate large pages without bounding many-session abuse.

### D2: Registration volume caps per network

- Add a per-IP **daily** registration limiter: `registration_per_ip_daily_limit`, default 20, burst 20, refilled over 24 h. It sits next to the existing 5/min burst limiter.
- Limiter keys for IPv6 addresses are normalized to the /64 prefix (`ipaddress.ip_network(f"{ip}/64", strict=False)`). This applies to the registration and session-creation limiters.
- Registration **without** `client_id` is charged against a synthetic instance bucket keyed by the normalized IP. Omitting the id therefore gives no extra budget.
- `orphaned_api_key_age_days` drops from 30 to 7 for clients that never created a session. Clients with sessions keep the current behavior.

### D3: Global soft limit for new sessions

- New setting `disk_soft_limit_new_sessions_pct` (default 85; must be below `disk_reject_uploads_threshold_pct`). At or above it, `POST /sessions` returns 507 `storage_soft_limit` with `Retry-After`. Uploads to **already-active** sessions continue until the 95% hard limit, so captures in flight can finish.
- Reuses the cached `_disk_usage_pct()` probe (fail-open, as today).

### D4: Maximum active-session lifetime

- New setting `max_active_session_age_hours` (default 6). The periodic cleanup marks any `scraping`/`uploading` session whose `created_at` is older than this as `failed` (`error_message="active session lifetime exceeded"`), regardless of recent activity. Failed sessions are evicted by the existing pass 2.
- `assembling` keeps its existing stale-assembly rule (`server-session-storage` › Server Restart Recovery).

### D5: Fair eviction order

Pass 3 of `_aggressive_cleanup` stops ranking by "largest consumer first". The new order:

1. READY sessions of clients **over** `max_storage_per_client_mb` (oldest first within the client). These are legacy rows from before the quota existed.
2. All other READY sessions by `expires_at` ascending (nearest expiry first, tenant-agnostic).

_Why_: with D1 bounding each client, being "largest" no longer signals abuse. Nearest-expiry treats tenants equally and loses the least remaining retention.

### D6: Streaming bounded decompression off the event loop

- The compressed stream is written in chunks to a temp file **inside the session directory** (`<session>/.incoming/<uuid>.gz`), still counted against `inflate_cap`. Decompression then runs in `asyncio.to_thread`. It reads 64 KB at a time through `zlib.decompressobj(MAX_WBITS|16)`, keeps multi-member handling, and writes each inflated piece straight to the final temp path with a running byte counter. Crossing `inflate_cap` aborts and unlinks the file. The existing `_GzipBombError`/`zlib.error`/`EOFError` → 413/400 mapping is preserved.
- Peak memory is O(64 KB × window) instead of O(4 × 50 MB).

### D7: Heavy-upload concurrency semaphore

- One process-wide `asyncio.Semaphore(max_concurrent_heavy_uploads)` (default 4) covers gzip resource uploads, HTML chunk uploads and multipart parts above a threshold.
- Acquisition waits at most `heavy_upload_wait_seconds` (default 10). On timeout the server returns 503 `server_busy` with `Retry-After: 5`. The extension already backs off on Retry-After (`upload-timeouts` › Bounded Retry-After backoff).

### D8: Smaller JSON / chunk ceilings

- (SUPERSEDED: reverted to 48/32, see tasks 6.1.) `max_json_body_mb` goes from 48 to 20 and `max_html_chunk_size_cap_mb` from 32 to 16. The `content_hash` and `chunk_size` paths reuse a single `encode()` result.
- Worst case is then 4 × ~3 × 20 MB ≈ 240 MB, well under the 2 GB container limit.

### D9: OOM → restart, not hang

- Remove `oom_kill_disable: true` from `server/docker-compose.yml`. Keep `memory: 2g`, `mem_swappiness: 0` and `restart: always`. The kernel OOM killer ends the process and compose restarts it. Restart recovery is covered by `server-runtime-reliability`.

### D10: Multipart spooling stays on the guarded volume

- Set `TMPDIR=/app/storage/.tmp` in compose and create the directory at startup. Starlette's `SpooledTemporaryFile` rollover then lands on the volume that `ensure_disk_capacity` measures.
- The cleanup loop removes `.tmp` files older than 1 h. The D7 semaphore bounds concurrent multipart spools.

### D11: Closed-enum pageType + confined rmtree

- `HtmlChunkRequest.pageType: Literal["main", "linked"] = "main"` makes Pydantic reject anything else with 422. The handler passes `page_type.value` (not the raw body) to `get_or_create_job`.
- Every `shutil.rmtree` site resolves its target through `confine_path(storage_root, target)` and refuses (and logs at ERROR) when the result is `None`. Sites: `html_merger.py:410`, `session_manager.py:319`, `cleanup.py:97`, `sessions.py:749`. Defence in depth: `get_or_create_job` itself asserts `page_type in {"main","linked"}`.

### D12: Race-free session quota admission

- Before the counts, lock the client row with `SELECT ... FROM clients WHERE id=:id FOR UPDATE` in the same transaction, then count, insert and commit. Concurrent creates for one client serialize. Different clients do not contend. SQLite tests do not support row locks; there the lock is a no-op and the race test runs against MySQL in the migration CI job (see `server-runtime-reliability`).

### D13: Secure configuration defaults

- `mysql_connection_string` gets no default (a required field). The app fails at startup with a clear message when it is unset. `.env.example` uses placeholders (`<user>:<password>`) instead of `root:password`.
- `.env.example` sets `CORS_ALLOWED_ORIGINS=[]` and adds a comment that extension origins are handled by `CORS_EXTENSION_ORIGIN_REGEX`.

## Risks / Trade-offs

- [Per-client quota blocks a legitimate power user] → The 5 GB default is configurable. The 507 body carries `used_bytes`/`quota_bytes`, so the extension can surface "delete old downloads".
- [IPv6 /64 aggregation over-limits users behind a shared /64 (e.g., some mobile carriers)] → The 20/day registration cap is generous for real installs. Each install registers once.
- [Soft limit refuses new sessions while the disk is filled by legitimate active captures] → Intended: refusing new work before failing in-flight work. Cleanup runs at 80%, below the 85% soft limit.
- [Active lifetime of 6 h kills a genuinely huge capture] → Configurable. The extension's resume flow (`server-session-resume`) can create a fresh session.
- [Semaphore 503s under legitimate bursts] → The wait window absorbs bursts. Only sustained heavy concurrency sees 503, and clients retry.
- [Removing `oom_kill_disable` loses in-memory merger state on OOM] → Addressed by `server-runtime-reliability` (merger state rebuilt from disk).
- [Lowering `max_json_body_mb` rejects existing large chunks] → Verify the extension's actual chunk sizes before shipping (task 6.1). The extension's adaptive chunker already caps at 10% of its HTML limit.

## Migration Plan

1. Ship the code and config defaults. No DB schema change: all new checks use existing columns (`sessions.total_size`, `created_at`, `expires_at`, `clients.created_at`).
2. Before rollout, run a one-off report on production of per-client usage against the 5 GB default to confirm no legitimate client exceeds it. Raise the default if needed.
3. The compose change (drop `oom_kill_disable`, add `TMPDIR`) needs a monolith container recreate. It follows the runbook rebuild step and only happens on the user's explicit order.
4. Rollback: revert the image. The config settings are additive and have no persistent state.

## Open Questions

- Final defaults for `max_storage_per_client_mb` and `registration_per_ip_daily_limit` depend on the production usage distribution (Migration step 2).
- Should the extension surface `storage_quota_exceeded` with a dedicated UI message? (Extension follow-up; not required for server safety.)
