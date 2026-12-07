## Why

The monolith (`server/`) is about to face untrusted public traffic, and a pre-launch audit found that a single anonymous actor can exhaust shared disk and memory, deny service to every other user, and reach a path-traversal `rmtree`. Registration is open and cheap, per-key limits multiply without bound across keys, and the only global guard (507 at 95% disk) punishes everyone at once. These must be closed before the public launch.

## What Changes

**Disk exhaustion (HIGH)** — verified:

- `POST /api/v1/auth/register` (`server/app/api/routes/auth.py:171`) is unauthenticated and only rate limited at 5/min per IP (`server/app/api/rate_limiter.py:129`, ~7,200 keys/IP/day). Each key may hold 20 active sessions × 1000 MB and create 200 sessions/day, retained up to 30 days (`server/app/config.py:18,21,30,31`). No per-client byte quota, per-IP storage cap or global cap exists.
- At ≥95% disk, `ensure_disk_capacity` (`server/app/services/quota.py:75-102`) returns 507 to **every** client. Aggressive cleanup never evicts active sessions (`server/app/services/cleanup.py:490`), and pass 3 evicts READY sessions of the **largest** consumer first (`cleanup.py:550-573`), punishing legitimate heavy users while the attacker keeps their sessions active.
- Adds: a per-client stored-byte quota, per-IP daily registration caps (IPv6 keyed per /64), a global **soft** limit that refuses new sessions before the hard 507 limit, a maximum lifetime for active sessions, and fairer eviction ordering.

**Memory exhaustion (HIGH)** — verified:

- The gzip resource path (`server/app/api/routes/resources.py:355-418`) buffers up to 50 MB compressed into a `bytearray`, copies it with `bytes(compressed)`, inflates into another `bytearray`, then copies again with `bytes(out)` (`resources.py:66,102`). That is ~150-200 MB per request, synchronously on the event loop.
- HTML chunk uploads accept 48 MB JSON bodies (`config.py:120`). The handler holds the body plus several copies of it (`server/app/api/routes/html.py:130,149`, `.encode()` twice).
- `server/docker-compose.yml:57-61` sets `memory: 2g` and `oom_kill_disable: true`. Memory exhaustion therefore **hangs** the container instead of restarting it.
- Adds: streaming decompression in a worker thread, a concurrency semaphore for heavy uploads, lower JSON/chunk ceilings, and removal of `oom_kill_disable`.

**Path traversal (MEDIUM)** — verified:

- `HtmlChunkRequest.pageType` is a free `str` (`html.py:39-42`). The DB/file path uses the mapped enum (`html.py:151,240`), but the raw string goes to `html_merger_service.get_or_create_job(page_type=body.pageType)` (`html.py:362-367`). That function joins it into `chunk_dir` (`server/app/services/html_merger.py:170-176`), and `_cleanup_chunk_files` calls `shutil.rmtree(job.chunk_dir)` with no confinement (`html_merger.py:408-410`).
- Adds: `pageType: Literal["main", "linked"]` and `confine_path` on every `rmtree` site.

**Multipart spooling (MEDIUM)**: Starlette's `UploadFile` spools parts >1 MB to the container's `/tmp`. That location is outside `storage_root`, so `ensure_disk_capacity` never sees it. The 512 MB per-request cap (`config.py:119`) does not bound the number of concurrent requests.

**LOW**:

- Registration without `client_id` skips the per-instance limiter (`auth.py:237,284`). The IP limiter is keyed per exact address, which IPv6 /64 rotation bypasses. Unused client rows are kept for 30 days (`config.py:58`).
- The session-quota check counts and then inserts (`server/app/api/routes/sessions.py:443-501`), so concurrent creates can overshoot the caps.
- The code default DB DSN is `root:password` (`config.py:12`, mirrored in `server/.env.example:13`).
- `server/.env.example:28` sets `CORS_ALLOWED_ORIGINS=["chrome-extension://*"]`. That value has no effect, because exact-match origins do not glob, and extension origins are already covered by `cors_extension_origin_regex`.
- `TRUST_PROXY` defaults to `False` (`config.py:101`). This is **already covered by `harden-login-security`** (design D7: compose-explicit `TRUST_PROXY` + production fail-fast) and is not duplicated here.

**Out of scope / referenced**: `/docs`, `/openapi.json` and the unauthenticated `/health` detail are covered by `harden-prod-api-surface`. Restart, compose topology, migrations and event-loop blocking during zip assembly are in the sibling change `server-runtime-reliability`.

## Capabilities

### New Capabilities

- `server-storage-quotas`: Per-client stored-byte quota, per-IP registration volume caps (IPv6 /64 aggregation), global soft limit for new sessions, maximum active-session lifetime.
- `server-upload-memory-bounds`: Bounded per-request memory for gzip resource and HTML chunk uploads, a heavy-upload concurrency limit, and multipart spooling inside the guarded storage volume.

### Modified Capabilities

- `server-resource-guards`: The **Docker memory limit enforcement** requirement drops `oom_kill_disable` (the container is restarted on OOM). The **Disk-space-aware cleanup** requirement changes eviction to be fair (quota-exceeders and nearest-expiry first, not the largest consumer). Adds race-free session-quota admission and secure configuration defaults.
- `server-html-merge`: Adds closed-enum `pageType` validation and confined deletion of chunk directories.

## Impact

- **Code**:
  - `server/app/config.py`: new quota, soft-limit, semaphore and lifetime settings, lower JSON/chunk caps, no credential default.
  - `server/app/api/routes/auth.py`, `server/app/api/rate_limiter.py`: per-IP daily cap, /64 keying.
  - `server/app/api/routes/sessions.py`: quota admission under lock, client byte quota, soft limit.
  - `server/app/api/routes/resources.py`: streaming gzip in a thread, semaphore.
  - `server/app/api/routes/html.py`: `Literal` pageType, semaphore.
  - `server/app/services/quota.py`, `server/app/services/cleanup.py`: soft limit, active lifetime, eviction order.
  - `server/app/services/html_merger.py`, `server/app/services/session_manager.py`: confined `rmtree`.
  - `server/app/middleware/body_limit.py`.
- **Deployment**: `server/docker-compose.yml` (drop `oom_kill_disable`, `TMPDIR` under the storage volume), `server/.env.example`. `deploy-pipeline-hardening` also edits `server/docker-compose.yml` (db memory limit, cert mount/`group_add`), so the second change to land must rebase onto the first. Container restarts after OOM rely on the restart-recovery work in `server-runtime-reliability`.
- **API**: new 429/507 error codes (`storage_quota_exceeded`, `server_busy`, `storage_soft_limit`). The extension already treats 429/507 as retryable or terminal by status. **BREAKING** only for callers sending a `pageType` other than `main`/`linked` (now 422; the extension only sends these two).
- **Tests**: new server tests for quotas, eviction order, traversal rejection, streaming decompression memory and the concurrency limiter.
