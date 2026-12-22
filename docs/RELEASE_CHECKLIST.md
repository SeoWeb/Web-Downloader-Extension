# Release Checklist

Release-time obligations outside the automated pipeline (spec: `openspec/changes/deploy-pipeline-hardening/specs/release-process/spec.md`). Work through every section before tagging a release; record the evidence in the release log at the bottom.

## 1. Extension release (Chrome Web Store)

### 1.1 Version bump — BEFORE packaging

- [ ] `public/manifest.json` `version` is **strictly greater** than the version currently live in the Chrome Web Store (live: **5.1.0.2** — published; this release: **5.1.0.3**). A package built with the live version will be rejected by the store.
- [ ] Record both versions in the release log (§4): manifest version + live store version.

### 1.2 Build, package, upload

- [ ] Build prerequisite: the gitignored `.env` sets `VITE_SERVER_URL` (`https://server.pagepocket.app`) and `VITE_GOOGLE_CLIENT_ID` — the public OAuth client for store ID `aeojmgngnebhbjpncamiplkimkbnmpmk` (`860809069482-oi0q8fd1v1t5soa1e411asuvmnc6g4u6.apps.googleusercontent.com`; see `.env.example`). `vite.config.ts` refuses a production build when either is missing (or the client ID does not end with `.apps.googleusercontent.com`): without the client ID the "Continue with Google" button is hidden and, with Google-only sign-in since 5.1.0.3, nobody can sign in.
- [ ] `npm run build` — Vite builds the extension into `dist/`; the `zip-dist-contents` plugin in `vite.config.ts` automatically packages it as `zip/pagepocket<manifest.version>.zip` (version is read from `public/manifest.json`).
- [ ] Upload `zip/pagepocket<manifest.version>.zip` to the Chrome Web Store dashboard.
  - If the upload key was rotated, pack/verify per `docs/key-rotation-runbook.md` §3 (plain zip upload is equally fine; the upload key lives off-repo at `~/.keys/dist.pem` — never commit key material, `.gitignore` blocks `*.pem`).
- [ ] Do NOT commit the built archive: `*.zip` is gitignored everywhere, and test builds land in the gitignored `zip_test/` (see §2). `npm run build:test` also produces `zip_test/pagepocket<version>.zip` for local installs only.
- [ ] Post-build check: load the `npm run build:test` build (unpacked `dist/` or `zip_test/pagepocket<version>.zip`) in Chrome, open the side panel signed out, and confirm the **Continue with Google** button is shown.

### 1.3 Store listing & privacy — when sign-in or permissions change

- [ ] Release notes for this version exist in `docs/release-notes-<manifest.version>.md`.
- [ ] Manifest `permissions` / `optional_permissions` / `host_permissions` are identical to the live package (diff against the live CRX), unless a new install-time permission warning is intended. `identity` stays in `optional_permissions`.
- [x] 5.1.0.3 (Google-only sign-in): the PagePocket privacy policy (`pagepocket/frontend/src/app/(marketing)/privacy/page.tsx`, served at https://pagepocket.app/privacy) said account data is "your email address and a password" — updated for Google-only sign-in (fcc455c, live on https://pagepocket.app/privacy since the 2026-12-22 deploy of 6527bb2; frontend release, not part of the extension zip).
- [ ] 5.1.0.3: in the Chrome Web Store dashboard, review the store description and the Privacy practices tab (permission justification for the optional `identity` permission; data-use disclosures) for any email/password sign-in wording. The repo copies in `description/*.md` do not mention sign-in.

## 2. Clean-tree checks (before tagging)

- [ ] No release archives tracked: `git ls-files '*.zip'` prints nothing.
- [ ] No known zero-byte junk files tracked (old shell-redirect artifacts): `git ls-files -- 'pagepocket/frontend/frontend@0.1.0' 'pagepocket/frontend/next'` prints nothing.
- [ ] No pending OpenSpec work: `git status --porcelain openspec/` is empty (commit or deliberately discard pending `openspec/changes/*` edits first).

## 3. Monolith release (server/)

- [ ] Follow the **Monolith release** checklist in `scripts/prod/README.md` (§Monolith release) — it covers PREV_SHA, pre-migration backup, the one-time `chown -R 10001:10001 server/storage`, `docker compose build app`, `alembic upgrade head` (irreversible `009_client_api_key_hash_only`, dedup `010_html_chunks_page_scroll_unique`), container recreation, health + round-trip, and the deploy-log entry. Do not duplicate it here.
- [ ] Reminder: CI does not deploy `server/**` — a monolith change is never released implicitly (the deploy workflow warns when `server/**` changed).

## 3a. Admin DB grants (after every backend deploy and every grant-script run)

The admin dashboard DB user `pagepocket_admin` has one canonical grant set (`scripts/prod/lib-admin-grants.sh`). The 2026-12-21 incident shipped with every admin mail endpoint returning 500 because a REVOKE-first grant script stripped `mail_db` and the post-deploy probe only hit `/api/admin/users`. On the host (`/var/www/Web-Downloader-Extension`, as siim, no sudo), after the deploy's health gate passed:

- [ ] `bash scripts/prod/verify-admin-grants.sh` — expect `VERDICT: OK — zero drift`, exit 0. Drift → `bash scripts/prod/create-admin-db-user.sh` (dry-run) → `--yes`, then re-run this check.
- [ ] `bash scripts/prod/smoke-admin.sh` — expect every check PASS (all 200, quota fields present), `VERDICT: PASS`, exit 0. Exit 2 (`INCOMPLETE`, e.g. zero users) is NOT a pass: record the WARNING.
- [ ] The same two commands after ANY run of `create-admin-db-user.sh`, `rotate-db-users.sh` or `create-mail-db.sh` (runbook `scripts/prod/README.md` §19a).
- [ ] Record both verdicts in the release log (§4).

## 4. Release log

Record per release (append below):

```
## <date> — extension v<manifest.version> (live store: v<live-version>)
- Deploy SHA: <sha>
- Monolith released (if server/** changed): see scripts/prod/README.md deploy-log entry
- Clean-tree checks (§2): PASS/FAIL
- Admin grants verify + smoke: PASS/FAIL
```

## 2026-12-22 — backend/frontend deploy 6527bb2 (harden-admin-grants; extension v5.1.0.3 not yet uploaded, live store: v5.1.0.2)

- Deploy SHA: 6527bb2 (CI 51029542331 green, Deploy 51029542529 green)
- Monolith released (if server/** changed): n/a — no server/** change
- Clean-tree checks (§2): n/a (no extension upload in this entry)
- Admin grants verify + smoke: PASS — pre-converge zero drift + 9/9 PASS; after `create-admin-db-user.sh --yes`: zero drift + 9/9 PASS (runbook §19a deploy record)
