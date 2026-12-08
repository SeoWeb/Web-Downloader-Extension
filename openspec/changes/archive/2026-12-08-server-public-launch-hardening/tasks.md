## 1. Configuration and defaults

- [x] 1.1 Add settings to `server/app/config.py`: `max_storage_per_client_mb=5120`, `registration_per_ip_daily_limit=20`, `disk_soft_limit_new_sessions_pct=85`, `max_active_session_age_hours=6`, `max_concurrent_heavy_uploads=4`, `heavy_upload_wait_seconds=10`; lower `max_json_body_mb` to 20 and `max_html_chunk_size_cap_mb` to 16 (SUPERSEDED: reverted to 48/32, see 6.1); lower `orphaned_api_key_age_days` to 7
- [x] 1.2 Remove the `root:password` default from `mysql_connection_string` (required field) and add a startup check that fails with a clear message when unset; update tests/fixtures that relied on the default
- [x] 1.3 Validate at startup that `disk_soft_limit_new_sessions_pct < disk_reject_uploads_threshold_pct` when both are > 0
- [x] 1.4 Update `server/.env.example`: placeholder DSN credentials, `CORS_ALLOWED_ORIGINS=[]` with a comment pointing to `CORS_EXTENSION_ORIGIN_REGEX`, document all new settings (leave `TRUST_PROXY` to `harden-login-security`)

## 2. Storage quotas and registration caps

- [x] 2.1 Add a client-usage helper in `server/app/services/quota.py` (SUM of `total_size` over non-expired sessions) and enforce it in `POST /sessions` (`server/app/api/routes/sessions.py`) with 507 `storage_quota_exceeded`
- [x] 2.2 Enforce the client quota in the resource upload (`resources.py`) and HTML chunk (`html.py`) pre-write gates, under the existing session lock, before any file is created
- [x] 2.3 Add the soft-limit check (`storage_soft_limit` 507 + Retry-After) to session creation only, reusing `_disk_usage_pct()` fail-open
- [x] 2.4 Add an IPv6 /64 key-normalization helper and apply it to the registration limiters' keys (`server/app/api/rate_limiter.py`, `auth.py`)
- [x] 2.5 Add the daily per-network registration limiter and charge no-`client_id` registrations to a network-keyed instance bucket (`auth.py:237-297`)
- [x] 2.6 Lock the client row (`SELECT … FOR UPDATE`) before the quota counts in `sessions.py:443-501` so count+insert is atomic per client

## 3. Cleanup fairness and active lifetime

- [x] 3.1 In `server/app/services/cleanup.py`, mark `scraping`/`uploading` sessions older than `max_active_session_age_hours` (by `created_at`) as `failed` during periodic and startup cleanup
- [x] 3.2 Rewrite `_aggressive_cleanup` pass 3 (`cleanup.py:550-573`): over-quota clients' READY sessions first, then all READY by `expires_at` ascending; update the docstring
- [x] 3.3 Remove `.tmp` spool files older than 1 h under `storage_root` in the periodic cleanup

## 4. Upload memory bounds

- [x] 4.1 Replace the gzip buffering path (`resources.py:355-418`, `_decompress_bounded` at `:50-102`) with spool-to-session-temp-file plus streaming decompression in `asyncio.to_thread`, writing to disk with a running cap; preserve 413/400 error mapping and multi-member support; unlink temps on every path
- [x] 4.2 Add the process-wide heavy-upload semaphore with timed acquisition → 503 `server_busy` + `Retry-After`; apply it to gzip resource, HTML chunk and large multipart uploads
- [x] 4.3 In `html.py`, encode the chunk once and reuse the bytes for `chunk_size` and `content_hash`
- [x] 4.4 Set `TMPDIR=/app/storage/.tmp` in `server/docker-compose.yml` and create the directory at startup (`server/app/main.py` lifespan)
- [x] 4.5 Remove `oom_kill_disable: true` from `server/docker-compose.yml` (keep the memory limit, `mem_swappiness: 0`, restart policy)

## 5. Path traversal

- [x] 5.1 Change `HtmlChunkRequest.pageType` to `Literal["main", "linked"]` (`html.py:39-42`) and pass `page_type.value` to `get_or_create_job` (`html.py:362-367`)
- [x] 5.2 Make `HtmlMergerService.get_or_create_job` reject page types outside `{"main","linked"}` (`html_merger.py:160-187`)
- [x] 5.3 Add a `safe_rmtree(storage_root, target)` helper using `confine_path` (`server/app/services/path_safety.py`) that refuses escaping targets or the root itself, and use it at `html_merger.py:410`, `session_manager.py:319`, `cleanup.py:97`, `sessions.py:749`

## 6. Verification

- [ ] 6.1 (REOPENED, corrected by pagepocket-edge-and-share-fixes follow-up) Measure the largest HTML chunk the extension produces (adaptive chunker in `src/utils/AdaptiveMemoryManager.ts`) and confirm it is under the new 16 MB cap; adjust defaults if not
  - Verdict: **not under the cap — unbounded.** `CHUNK_SIZE_LIMIT` (5 MB) is dead code for chunking; the scroll path sends the full serialized DOM (`src/client/fn.ts:141` → `src/background/server-client.ts:601`) with no size guard, and the linked-page path never splits a single large element. No default constant can fix this; the extension needs an upload-path enforcement guard (~14 MB cap with splitting). **Follow-up change required (extension-side, out of scope here).**
  - Correction: this task was ticked incorrectly. The measurement showed the cap could NOT be lowered safely, yet task 1.1 lowered it anyway, so deployed extension 5.1.0.0 pages of 16-32 MB got 413 (non-retryable). Defaults restored to `max_json_body_mb=48` / `max_html_chunk_size_cap_mb=32` (`server/app/config.py`), with `_validate_body_caps` keeping chunk cap < body cap; memory is bounded by the ASGI large-body gate + heavy-upload semaphore instead. Task 1.1's "lower ... to 20 / 16" is superseded. Stays unticked until the extension enforces a client-side size guard.
- [x] 6.2 Tests: per-client quota (session creation + upload refusal, expired excluded), soft limit (creation refused, in-flight upload allowed), IPv6 /64 bucketing, no-client_id budget, daily registration cap
- [x] 6.3 Tests: eviction order (over-quota first, then nearest expiry; heavy in-quota client not evicted first), active-lifetime expiry, tmp spool cleanup
- [x] 6.4 Tests: streaming gzip (correct output, bomb aborted with no leftovers, malformed → 400, tracemalloc peak bound), semaphore 503 on timeout
- [x] 6.5 Tests: `pageType` traversal → 422 with no side effects; `safe_rmtree` refuses outside/root targets
- [x] 6.6 Concurrent session-creation race test (run against MySQL in the migration CI job from `server-runtime-reliability`; skipped on SQLite)
- [x] 6.7 Run the full server test suite (`cd server && pytest`) and confirm it passes
