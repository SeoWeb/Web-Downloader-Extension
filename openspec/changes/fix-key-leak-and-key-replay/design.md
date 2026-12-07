## Context

The 2026-10-27 security audit flagged two high-severity findings; this change fixes both.

**H2 — key disclosure via `client_id` replay.** `POST /api/v1/auth/register` (`server/app/api/routes/auth.py:111-120`) looks up `Client.extension_instance_id` and, on hit, returns `existing.api_key` (plaintext) to an unauthenticated caller. The identifier is the _only_ input — it is not a secret. Aggravator: the extension mints ids as `` `ext-${Date.now()}-${Math.random().toString(36).slice(2,10)}` `` (`src/background/server-client.ts:1502-1521`), so ids are partly predictable; the per-instance limiter is keyed on the guessed id, so each guess gets a fresh bucket and is never throttled (only the per-IP limiter binds guessing, ~5/min). Mitigating fact discovered in the audit: **nothing legitimately depends on replay** — the extension stores both the key and the instance id in `chrome.storage.session` (memory-only, cleared on browser restart), so every browser session mints a _new_ id and creates a _new_ client row. The replay path exists only as a "convenience" that happens to be the vulnerability. Existing tests (`server/tests/test_auth_security.py`) cover hashing/throttling/cleanup but have **no test for the replay path**.

**H1 — leaked CRX signing key.** `dist.pem` (real RSA-2048 CWS upload/signing key, blob `7cf7a9cb`) was committed in `4a7ddcc4` (2024-04-12) and removed from the `main`/`pagepocket` lineage in `6afa269` (forward-fix, done). It is still retrievable from: (a) the **tip** of pushed `origin/server-based` (`af4257e`) and local `server-based`/`translation`; (b) the full history of every branch; (c) GitHub-cached views until purged/support-cleared. Branch analysis: `server-based` (local `257b84c`, origin `af4257e`) and `translation` (`5c5d888`, **local-only**) have **zero unique commits** vs `refs/heads/pagepocket` — they can be deleted with no work loss. Because `translation` exists only locally, a fresh-clone `filter-repo` can never remove it; it must be handled on this machine. `docs/key-rotation-runbook.md` documents all of this: §3 (CWS upload-key rotation) is _prescribed but unverified_, §4 (history purge via `git filter-repo`) is _pending_. The repo working directory also holds gitignored secrets (`.env`, `.deploy.env`, `pagepocket/.env`, `pagepocket/certs/`) and had uncommitted modifications at audit time — the local working copy must be migrated, not just re-cloned blindly.

Constraints: production deploys auto-trigger on push to `pagepocket` via `.github/workflows/deploy.yml` (CI-gated, fail-closed); `pagepocket` branch protection status on GitHub is unknown (audit H3); the CWS console is accessible only to the user.

## Goals / Non-Goals

**Goals:**

- The leaked key can no longer be fetched from any ref on `origin` (tips first, then rewritten history).
- The monolith register endpoint never discloses an existing client's API key to anyone.
- The extension survives the new `409` contract transparently (fresh identity, definitive termination).
- Both runbook sections (§3 rotation, §4 purge) are executed and their verification checklists checked off.
- The change lands without breaking production deploys or orphaning the local working copy.

**Non-Goals:**

- Hashing the plaintext `api_key` column at rest (audit L1 — separate change; this change does not alter key storage).
- Fixing other monolith findings (body-size caps, backslash zip-slip, etc. — audit waves M2+).
- Rotating the manifest key in `public/manifest.json` (public by design; rotation would change the extension ID and orphan all installs).
- Purging any historical blobs other than `dist.pem`/`dist.crx` (audit found nothing else sensitive in history).
- Changing PagePocket gateway/auth (audit verified those clean).

## Decisions

**D1 — Register returns `409 Conflict` on a known identifier; the key is granted exactly once.**
Alternatives: (a) keep replay — rejected, it _is_ the vulnerability; (b) require the caller to present the old key to re-fetch it — rejected, a caller holding the key is already authenticated, so it protects no one while complicating the contract; (c) require a registration secret — rejected as a bigger protocol change; the threat model (identifier is not a secret, identity is session-scoped) is fully addressed by refusing disclosure. The extension's restart-always-reregisters lifecycle means the `409` case is an anomaly (id collision or a leaked/guessed id), and the correct response is a fresh identity, not the old key. Concurrent-register race: the `IntegrityError` from the unique index is mapped to `409` (catch at the route, rollback the session) instead of surfacing `500`.

**D2 — Extension rotates the instance id on `409` and retries registration exactly once.**
The `401`-recovery machinery already does this (`registerWithMutex({ freshInstance: true })` → `rotateInstanceId()`), so `409` reuses the same proven path. A bare retry of the same body would fail 3× with backoff and then brick the session behind `AuthenticationError` — worse than useless for a condition that self-heals with a new id. Bounded to one rotation: two consecutive `409`s indicate something structurally wrong; surface the error rather than loop. Transient failures (network, 5xx, 429) keep the existing backoff-retry behavior unchanged.

**D3 — `crypto.randomUUID()` for identifier entropy, loose server-side validation.**
Client: `ext-<crypto.randomUUID()>` — CSPRNG, available in MV3 service workers (manifest floor is Chrome 116, far above the UUID API's Chrome 92). Server: reject empty, > 255 chars (DB column width), or control-character identifiers with `422` **before** limiter bucket creation or DB access — but do _not_ enforce a strict `ext-<uuid>` pattern, because un-updated extension versions in the wild still send the legacy `ext-<ts>-<rand>` format and must keep registering successfully.

**D4 — Stale branches are deleted, not rewritten.**
`server-based` and `translation` provably contain zero commits outside `refs/heads/pagepocket`, so deletion removes the leaked blob from the most exposed surface (branch tips on `origin`) with zero work loss and no filter-repo complexity. Deletion happens **before** the history rewrite as a standalone, immediately-verifiable step.

**D5 — History purge follows runbook §4 verbatim, in a scratch clone, with the deploy workflow disabled.**
Mechanics: fresh `git clone --no-local` into a scratch dir (e.g. `/tmp/opencode/purge-clone`) → `git filter-repo --invert-paths --path dist.pem --path dist.crx` → verify in-clone (`git log --all --full-history` / `rev-list --all --objects` both empty) → re-add `origin` → `git push origin --force --all` + `--tags`. Never run filter-repo in the live working directory. Force-pushing rewritten `pagepocket` would trigger `deploy.yml` whose ci-gate finds no CI run for the rewritten SHA → fails closed after a 30-minute poll → no deploy, but a confusing red run; instead, disable the workflow (`gh workflow disable deploy.yml`) for the window and re-enable after. Branch protection on `pagepocket` (if configured) must be temporarily lifted — user action, doubles as the H3 check.

**D6 — Local working copy is migrated explicitly, with secrets preserved.**
The live repo dir holds gitignored credentials and uncommitted work. Sequence: user commits or stashes WIP → copy `.env`, `.deploy.env`, `server/.env`, `pagepocket/.env`, `pagepocket/certs/` (and any other gitignored state) to a backup dir → replace the clone (fresh clone of the rewritten repo, or `git fetch` + `reset --hard origin/pagepocket` after re-pointing) → restore the copied files → verify extension build + server tests still pass. The old `.git` is discarded only after the new clone verifies.

**D7 — GitHub-cached blob cleanup is treated as hygiene, not the security boundary.**
Even after ref deletion, GitHub can serve blobs from cached commit views until GC/support action (runbook §4 step 5: stale-ref deletion, support ticket / mirror-push). The real security boundary is the §3 key rotation — once the CWS upload key is replaced, the leaked key cannot sign anything that matters. Ref deletion and support cleanup proceed in parallel regardless.

**D8 — CWS rotation (§3) is a user-executed task with repo-side verification.**
Generate the fresh key off-repo (`~/.keys/dist.pem`, never inside any repo), pack a new version, upload to the existing listing (ID unchanged). The repo's job: keep key material out of the tree, update the runbook status/checklists, and confirm via build artifacts that nothing key-shaped lands in git. Whether §3 was partially done earlier is an open question for the user before that task runs.

## Risks / Trade-offs

- **[Breaking the register contract for an unknown consumer]** → The 409 body names the remedy (`client_id_taken` — register with a fresh identifier); a warning log line on every 409 makes any real-world trip visible; the shipped extension is updated in the same change; legacy id formats remain accepted so in-flight old versions are unaffected (they mint fresh ids each session anyway).
- **[Filter-repo mistake destroys history]** → Runbook precondition: full backup (bundle/mirror) before touching anything; operate only on a scratch clone; verification gates the force-push; the live working dir is untouched until D6.
- **[Force-push disrupts collaborators/other clones]** → Only this machine is known to hold clones; runbook collaborator instructions (`reset --hard` / re-clone) are included in the runbook already; rewritten SHAs may stale-link a few doc references — accepted, docs reference the runbook, not SHAs.
- **[409-vs-replay race during rollout]** → An updated server with an old extension: old extensions never replay within a session (fresh id per session), so no regression window. A _downgraded_ server with new extension: 409 never arrives, rotation path simply idle. No ordering hazard.
- **[Cached GitHub blobs outlive the purge]** → Treated as accepted residual risk (D7); key rotation is the boundary. Support ticket may take days; verification checklist notes it as async.
- **[CWS rotation invalidates the packaging pipeline]** → New key lives off-repo at a documented path; `npm run build` + pack flow unchanged except `--pack-extension-key` input; runbook §3 captures the exact commands.

## Migration Plan

1. Land code changes via the normal CI-gated `pagepocket` flow — **server first** (409 + validation + tests), then the extension (UUID ids + 409 rotation). Server deploys through the existing pipeline; extension ships via CWS.
2. User completes runbook §3 (CWS upload-key rotation + new version upload), ticks the §3 verification items.
3. Delete `origin/server-based` and local `server-based`/`translation`; verify no ref resolves blob `7cf7a9cb` anymore (tips gone; history still has it).
4. Coordinated purge window: backup → disable `deploy.yml` → scratch-clone filter-repo → verify → force-push all refs → re-enable workflow → D6 working-copy migration.
5. Open the GitHub support request for cached-view cleanup; tick runbook §4 verification as results come in; flip the runbook status line.
6. Rollback: code changes are ordinary reverts (additive tests included); the history rewrite is one-way — the backup bundle is the rollback artifact; branch deletion of `server-based`/`translation` is safe by the zero-unique-commits proof, restore = re-branch from `pagepocket`.

## Open Questions

- Was the CWS upload-key rotation of runbook §3 perhaps already performed once (its verification item is unchecked)? User confirms before step 2.
- Is branch protection configured on `origin/pagepocket` (and who can lift it)? Also resolves audit H3 — user checks in GitHub settings.
- Should the GitHub cached-blob cleanup go through support or a delete-and-mirror-push rebuild? Decide at step 5 based on how quickly the ticket moves.
