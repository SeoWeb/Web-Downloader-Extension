## 1. Auth service — constant-time failure path (timing side-channel)

- [x] 1.1 In `pagepocket/services/auth-service/servicer.py`, add a module-level dummy hash next to `pwd_context` (line ~34): `_DUMMY_HASH = pwd_context.hash(_bcrypt_truncate(<random-ish fixed string>))` — one cost-12 hash computed at import
- [x] 1.2 Restructure `Login` (~lines 388-395): when `user` is None or `user.password_hash` is NULL, run exactly one `pwd_context.verify(_bcrypt_truncate(password), _DUMMY_HASH)` with the result discarded, then fall through to the shared `UNAUTHENTICATED`/`"invalid credentials"` branch; wrong-password path keeps verifying against the real hash; no other behavior changes
- [x] 1.3 Extend `pagepocket/services/auth-service/tests/test_auth.py`: monkeypatch/counter test asserting `pwd_context.verify` is called exactly once on the unknown-email path and once on the NULL-`password_hash` path (structural — no wall-clock timing assertions); keep the existing identical-error tests passing
- [x] 1.4 Run auth-service suite: `cd pagepocket/services/auth-service && PYTHONPATH=../../shared:../../shared/proto_generated python3 -m pytest tests/`

## 2. API gateway — login per-IP limit + per-account failed-login backoff

- [x] 2.1 In `pagepocket/services/api-gateway/middleware/rate_limit.py`, add constants to the block at lines ~38-48: `LOGIN_LIMIT_PER_WINDOW = 10`, `LOGIN_FAIL_THRESHOLD = 5`, `LOGIN_FAIL_WINDOW_SECONDS = 900`, `LOGIN_RETRY_AFTER_CAP_SECONDS = 300`, plus constructor params (`login_limit`) on `RateLimitMiddleware` following the existing `share_public_limit` pattern _(implemented: constants and `login_limit` live in the new middleware/login_throttle.py, not rate_limit.py)_
- [x] 2.2 Add a helper that, for exact path `POST /api/v1/auth/login`, reads `await request.body()` with a 4 KB cap and extracts `email` from JSON (normalized `strip().lower()`, then sha256 truncated to 24 hex chars for the key); return `None` on any parse/size failure so the per-account check is skipped
- [x] 2.3 Extend `dispatch()` (~line 238): for the login path — (a) pre-check `login_ip` kind against the real client IP (separate key from the generic auth bucket, exact-path match only); (b) pre-check the per-account failure counter `ratelimit:loginacct:{hash}` and on threshold return `_rate_limited()`-shaped 429 with `Retry-After: min(remaining TTL, 300)`; (c) bind `response = await call_next(request)` without consuming the body stream
- [x] 2.4 Record outcomes after forwarding: HTTP 401 → `INCR` the account failure key and (re)arm the 900 s TTL (same bounded-expiry pattern as `RedisRateLimiter.check`); HTTP 200 → delete the key; other statuses → no-op; keep all Redis access inside the existing fail-open error handling
- [x] 2.5 Add a small counter-recording method on `RedisRateLimiter` (or a thin wrapper) for INCR+TTL-rearm / DEL / TTL-read so tests can inject fakeredis exactly as today _(implemented: counter ops use the shared limiter client inside LoginThrottleMiddleware)_
- [x] 2.6 Extend `pagepocket/services/api-gateway/tests/test_rate_limit.py` (fakeredis via `RedisRateLimiter(client=...)`, following `_build_app`): login per-IP 429 at 11/min; account backoff 429 after 5×401 with `Retry-After` ≤ 300 and no forwarding on the blocked attempt; blocked attempt does not increment; 200 resets the counter; key contains only the email hash; Redis down (`_DownRedis`) fails open for both login checks; body still reaches the login handler through the full middleware stack
- [x] 2.7 Run gateway suite: `cd pagepocket/services/api-gateway && PYTHONPATH=../../shared:../../shared/proto_generated python3 -m pytest tests/`

## 3. Monolith — compose-explicit `TRUST_PROXY` + production fail-fast

- [ ] 3.1 In `server/docker-compose.yml` `environment:` block (lines 12-29), add `- TRUST_PROXY=${TRUST_PROXY:-true}` (host `.env`/shell still wins via interpolation); add a one-line comment explaining why it is explicit
- [ ] 3.2 In `server/app/config.py`, add an `ENVIRONMENT` settings field (default `"development"`) with a comment mirroring the `trust_proxy` one
- [ ] 3.3 In `server/app/main.py` `lifespan` (top, consistent with the existing `validate_config()` checks): raise `RuntimeError` naming `TRUST_PROXY` and the fix when `ENVIRONMENT == "production"` and `settings.trust_proxy` is false; boot unaffected in development
- [ ] 3.4 Add tests (e.g. `server/tests/test_proxy_trust_failfast.py`): production + `trust_proxy=false` → startup raises; development + `trust_proxy=false` → starts normally
- [ ] 3.5 Update `scripts/prod/README.md` §2 env table row / checklist (~lines 60-67): note `TRUST_PROXY` is now compose-explicit and add the verification command `docker exec server-app-1 printenv TRUST_PROXY` with expected output `true`; same note in `server/.env.example` (line 9) that compose now defaults it
- [ ] 3.6 Run monolith suite: `cd server && python3 -m pytest tests/` (plus `pnpm test` at repo root if typecheck/tests touch shared code)

## 4. Cross-service verification

- [ ] 4.1 Full suites: `make test` in `pagepocket/` (all services) and `make test-integration` (live gateway login still works through the new middleware path)
- [x] 4.2 Update docs that describe the login limit surface: `pagepocket/README.md` rate-limit section (~lines 81, 449) gains the login-specific limits (10/min per IP, 5 failures → bounded 15-min backoff, 429 + `Retry-After`)
- [ ] 4.3 Live probes after deploy (gateway via CI, monolith manual per runbook): 6th failed login for one email returns 429; wrong-email vs wrong-password latency gap is gone; `docker exec server-app-1 printenv TRUST_PROXY` prints `true`

## 5. Stretch (optional, not required to apply)

- [ ] 5.1 CI post-deploy probe: assert monolith `TRUST_PROXY=true` after manual rebuild instructions are followed (document or script it; note `server/**` is intentionally excluded from the deploy workflow's path filter)
- [ ] 5.2 Revisit escalating backoff windows if attack traffic warrants it (design D4 records the current bounded-lockout trade-off)
