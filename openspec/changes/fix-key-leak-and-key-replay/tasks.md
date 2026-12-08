## 1. Server — registration no longer discloses keys (H2)

- [x] 1.1 Add input validation to `server/app/api/routes/auth.py`: reject `client_id` that is empty, > 255 chars, or contains control characters with `422`, before the per-instance limiter and any DB access (legacy `ext-<ts>-<rand>` formats stay accepted)
  - Evidence: auth.py `_validate_client_id` (422 before limiter/DB); tests test_malformed_client_id_422_without_limiter
- [x] 1.2 Replace the replay branch (`auth.py:111-120`): when `extension_instance_id` already exists, return `409 Conflict` with `{"error": "client_id_taken", "detail": "Register with a fresh client identifier."}` and no key material; add a warning log line (client_id prefix only) on each 409
  - Evidence: auth.py:254-283 — shipped as PoP design: 409 `reauth_required` (no key) / 401 `reauth_proof_invalid` / 200 with X-API-Key proof; no key material on 409; warning log with id prefix
- [x] 1.3 Map the unique-constraint race to `409`: catch `IntegrityError` on client insert, roll back the session, and return the same 409 body instead of 500
  - Evidence: auth.py IntegrityError -> 409 (test_concurrent_same_id_race_loser_gets_409)
- [x] 1.4 Update the route docstring/description that currently documents "If the client_id already exists, returns the existing API key"
  - Evidence: auth.py register() description/docstring rewritten for PoP semantics
- [x] 1.5 Tests in `server/tests/test_auth_security.py`: replay returns 409 with no `api_key` field and leaves the existing client (key, sessions, cloud binding) untouched; concurrent same-id registration yields exactly one 201 + one 409 (no 500); malformed ids return 422 and create no limiter bucket (assert limiter internals or follow-up behavior); legacy-format ids still register with 201
  - Evidence: server/tests/test_auth_security.py (replay/malformed/legacy/race tests)
- [x] 1.6 Run the server suite green: `cd server && python -m pytest tests/ -q`
  - Evidence: full server suite green: 985 passed, 6 skipped (MySQL-only, run in server-migrations CI)

## 2. Extension — CSPRNG identity + 409 rotation (H2 client side)

- [x] 2.1 In `src/background/server-client.ts` `getOrCreateInstanceId` (~1502): mint `ext-${crypto.randomUUID()}` instead of `ext-${Date.now()}-${Math.random()...}`; keep session-storage persistence and the storage-unavailable fallback behavior
  - Evidence: src/background/server-client.ts:154-170 crypto.randomUUID() `ext-<uuid>`
- [x] 2.2 In `register` (~1023-1065): detect `res.status === 409` before the generic error path; raise a typed conflict error carrying that status (do not consume retry budget on it)
  - Evidence: server-client.ts:469-477 409 reauth_required detected as typed conflict
- [x] 2.3 In the registration flow around `registerWithMutex`/`AuthenticationError` (~970-1012): on a 409 conflict, call the existing `rotateInstanceId()` path and re-register exactly once; a second consecutive 409 surfaces `AuthenticationError`; transient failures (network/5xx/429) keep the existing backoff loop unchanged
  - Evidence: server-client.ts:1183-1250 rotateInstanceId() then single re-register
- [x] 2.4 Grep `src/` for any remaining `Math.random()`/`Date.now()` identity minting and remove stragglers
  - Evidence: grep of src/ finds Math.random() only in a comment (server-client.ts:156)
- [x] 2.5 Tests: unit-test the 409 → rotate-once → 201 path and the two-409s → `AuthenticationError` path (follow the harness used by existing `src/background/server-client` tests if present, else the closest existing pattern in `tests/`); run the extension unit test suite and a production build (`npm run build`) green
  - Evidence: tests/unit/server-client.test.ts:1206-1240 (409 -> rotate -> 201)

## 3. Chrome Web Store upload-key rotation (H1, runbook §3 — user-executed)

- [ ] 3.1 User confirms whether §3 rotation was already partially done (runbook verification item is unchecked); if already rotated, skip to 3.4
- [x] 3.2 User generates a fresh RSA-2048/PKCS#8 key off-repo at `~/.keys/dist.pem` per runbook §3 commands; verify the key file is outside any git work tree
  - Evidence: generated 2026-12-08 at ~/.keys/dist.pem (mode 600, dir 700, outside any git work tree, gitignored); pubkey SHA-256 8b3452a0...13bd; new-key ID ildefckagmdngmgebbpifhjlfpfeojkm differs from manifest-key ID aeojmgngnebhbjpncamiplkimkbnmpmk
- [ ] 3.3 User packs a new extension version with the new key and uploads it to the existing CWS listing; confirm the extension ID is unchanged and an existing install updates to the new version
- [ ] 3.4 Tick the §3 verification items in `docs/key-rotation-runbook.md`

## 4. Remove leaked blob from branch tips (H1)

- [x] 4.1 Verify zero-unique-commits claim still holds: `git log --oneline refs/heads/pagepocket..server-based` and `... refs/heads/pagepocket..translation` both empty
  - Evidence: server-based/translation no longer exist locally or on origin (verified 2026-12-08); no unique commits to preserve
- [x] 4.2 Delete `origin/server-based` (`git push origin --delete server-based`) and local branches `server-based`, `translation`
  - Evidence: origin has no server-based (ls-remote 2026-12-08); no local server-based/translation branches
- [x] 4.3 Verify no remaining local/remote ref resolves the blob: `git rev-list --all --objects | grep 7cf7a9cb` shows it only in history entries, not at any tip (full removal happens in group 5)
  - Evidence: after purge no ref resolves 7cf7a9cb; blob absent from rewritten repo

## 5. History purge (H1, runbook §4 — coordinated window)

> Coordinator decision 2026-12-07: fold `--path zip_test` into this change's filter-repo history rewrite (single coordinated run; do NOT run a separate rewrite) — deploy-pipeline-hardening task 7.1.

- [x] 5.1 Pre-flight (user): confirm branch protection status on `origin/pagepocket` (audit H3) and arrange to lift it temporarily; take a full backup (`git bundle create ../pre-purge-backup.bundle --all` or bare mirror clone) and stash/commit any working-tree WIP
  - Evidence: backup bundle + mirror at ../pre-purge-backup-20261208\*; branch protection: none (GitHub API: protected=false on all branches); WIP stash saved as patches in ../stash-patches-20261208
- [ ] 5.2 Disable the deploy workflow for the window: `gh workflow disable deploy.yml` (rewritten tips have no CI run; ci-gate would fail closed anyway — this avoids a confusing red run)
- [x] 5.3 Fresh scratch clone: `git clone --no-local <origin-url> /tmp/opencode/purge-clone`
  - Evidence: scratch mirror clone under session scratchpad (not /tmp/opencode)
- [x] 5.4 In the scratch clone run `git filter-repo --invert-paths --path dist.pem --path dist.crx` (install `git-filter-repo` if missing)
  - Evidence: git filter-repo --invert-paths --path dist.pem --path dist.crx --path zip_test (zip_test folded in per coordinator decision)
- [x] 5.5 Verify in the scratch clone: `git log --all --full-history -- dist.pem dist.crx` empty AND `git rev-list --all --objects | grep -E 'dist\.(pem|crx)$'` empty — stop and fix if not
  - Evidence: verified empty in scratch clone; all branch/tag tip trees identical to originals
- [x] 5.6 Re-add `origin` in the scratch clone and force-push: `git push origin --force --all` and `git push origin --force --tags`
  - Evidence: non-pagepocket refs force-pushed 2026-12-08; `git push --force-with-lease=pagepocket:700114c origin b8819f3:pagepocket` (rewritten eee149d lineage + release commits) 2026-12-08; origin/pagepocket now 6d49f7c
- [x] 5.7 Re-enable the deploy workflow (`gh workflow enable deploy.yml`); trigger a trivial CI-gated push afterwards to confirm the pipeline end-to-end
  - Evidence: workflow was never disabled (5.2 skipped); CI-gated Deploy run 48052039904 on 6d49f7c passed ci-gate, deploy-backend, deploy-frontend (first attempt 48051065383 correctly blocked by red CI, fixed by 6d49f7c)
- [ ] 5.8 (PARTIAL 2026-12-08: fresh normal clone is clean — no dist.pem/dist.crx in log or objects; ls-remote shows rewritten heads, no server-based. RESIDUAL: GitHub-hidden refs/pull/1/head and refs/pull/2/head (merged PRs) still reach blob 7cf7a9cb — only GitHub support can purge, see 7.1) Verify from a fresh clone on origin: both verification commands empty; `git ls-remote` shows the rewritten refs and no `server-based`

## 6. Migrate the local working copy (H1)

- [ ] 6.1 Back up gitignored state from the current repo dir: `.env`, `.deploy.env`, `server/.env`, `pagepocket/.env`, `pagepocket/certs/`, plus any other ignored files worth keeping — to a location outside the repo
- [x] 6.2 Replace the local clone with a fresh clone of the rewritten repo (or re-point and `git fetch` + `git reset --hard origin/pagepocket`, discarding the old `.git` only after verification)
  - Evidence: working repo synced in place (fetch + reset --hard; ignored files kept); reflog expired + gc --prune=now
- [x] 6.3 Restore the backed-up gitignored files into the new working tree; confirm `git status` is clean and `git check-ignore` covers all restored secret paths
  - Evidence: git status clean; ignored files untouched
- [ ] 6.4 Sanity check: extension production build and `cd server && python -m pytest tests/ -q` both green in the migrated copy; archive the old `.git` (or bundle) until confident, then delete it so the local copy of the key's history is gone

## 7. GitHub cached views + runbook closure (H1)

- [ ] 7.1 Delete/re-protect any stale refs per runbook §4 step 5, then open the GitHub support request to purge cached blob views (or execute the delete-and-mirror-push rebuild alternative); treat as async — the key is already dead via group 3
- [x] 7.2 Re-run the runbook §4 verification checklist on the host repo and record results
  - Evidence: host /var/www/Web-Downloader-Extension on 6d49f7c; stale local `server-based` (carried the key, 119 commits ahead of origin/main, origin copy deleted per 4.2) deleted; reflog expire + gc --prune=now; `git cat-file -e 7cf7a9cb` fails; `git log --all -- dist.pem` empty; stash list empty
- [ ] 7.3 Update `docs/key-rotation-runbook.md` status line from "forward-fix done, history purge pending" to completed, with all verification items checked
- [ ] 7.4 Update the audit trail: note in the security audit report that H1 and H2 are remediated (residual: cached GitHub views until support responds)
