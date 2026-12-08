# Tasks: remove-github-links

## 1. Shared constants + JSON-LD

- [x] 1.1 In `pagepocket/frontend/src/components/marketing/site-json-ld.ts`: remove `GITHUB_REPO_URL` and its `sameAs` entry; add `CHROME_WEB_STORE_SUPPORT_URL` (`https://chromewebstore.google.com/detail/web-page-downloader/aeojmgngnebhbjpncamiplkimkbnmpmk/support`) next to the existing `CHROME_WEB_STORE_URL` and export it for reuse
- [x] 1.2 Update `site-json-ld.test.ts` to assert `sameAs` contains the Chrome Web Store URL and no GitHub URL

## 2. Marketing pages

- [x] 2.1 Footer (`src/app/(marketing)/layout.tsx`): remove the "GitHub" link; point "Report an issue" at `CHROME_WEB_STORE_SUPPORT_URL`
- [x] 2.2 About (`about/page.tsx`): remove `GITHUB_URL` and the repo links; rewrite the "Open source" pillar without public-code claims; reword the honesty sentence (line ~196); keep the store-listing link
- [x] 2.3 Homepage (`(marketing)/page.tsx`): rewrite the FAQ answer (~line 280) without the repo URL / "open source" phrasing; change the "Open an issue" link (~line 764) to the support tab (or remove it)
- [x] 2.4 Pricing (`pricing/page.tsx`): reword both the FAQ answer (~line 90) and the CTA section (~lines 238–245) so the Pro-upgrade contact channel is the Chrome Web Store support tab
- [x] 2.5 Privacy (`privacy/page.tsx`): reword the account-deletion channel (~line 100) and the Contact section (~lines 110–115) to the support tab; drop the repo URL
- [x] 2.6 Terms (`terms/page.tsx`): remove the source-code disclosure links (~lines 51–56); reword the dispute-resolution clause (~line 130) to the support tab
- [x] 2.7 Changelog page (`changelog/page.tsx`): reword the lede (~line 46) to drop the "browse the open-source repository" link

## 3. Served MDX content

- [x] 3.1 `content/docs/troubleshooting.mdx`: replace the GitHub repository support/deletion link (~line 118) with the Chrome Web Store support tab
- [x] 3.2 `content/changelog/2026-10-20-website-relaunch.mdx`: remove the repo link from the entry (~line 18), keeping the substance

## 4. Store listing source

- [x] 4.1 `description/en.md`: remove the "Open Source" URL block (~line 45) — no other locale touches the repo
- [ ] 4.2 Manual operator step (not repo code): update the live Chrome Web Store listing description in the store console to remove the Open Source URL block

## 5. Verification

- [x] 5.1 Repo-wide source grep for `SeoWeb/Web-Downloader-Extension` over `pagepocket/frontend/src`, `pagepocket/frontend/content`, `description/` → zero hits (third-party GitHub URLs like SingleFile/peazip must remain untouched; `openspec/changes/archive/**` and internal docs excluded by design)
- [x] 5.2 Frontend build + tests green (`site-json-ld.test.ts` and the marketing suite pass)
- [ ] 5.3 Post-deploy: rendered marketing pages (footer, about, pricing, privacy, terms, changelog, docs/troubleshooting) contain no `github.com/SeoWeb` and all footer links resolve
- [ ] 5.4 Sequence check: repository visibility is flipped to private only after 5.3 passes and the store listing (4.2) is updated
