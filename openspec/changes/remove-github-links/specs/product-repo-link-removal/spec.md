# product-repo-link-removal (NEW) — Delta Spec

## ADDED Requirements

### Requirement: No Source-Repository Links in Product Surfaces

Product-facing surfaces — marketing pages, served MDX content, JSON-LD structured data, and the Chrome Web Store listing source text — MUST NOT contain links to or visible references of the project's source repository URL (`github.com/SeoWeb/Web-Downloader-Extension`), so that changing the repository's visibility never breaks a user-facing destination.

#### Scenario: Marketing pages render without repository links

- **WHEN** any marketing page renders (footer, about, homepage, pricing, privacy, terms, changelog)
- **THEN** the rendered HTML contains no link to the source repository

#### Scenario: Served content has no repository links

- **WHEN** the docs or changelog MDX content renders
- **THEN** no link target references the source repository

#### Scenario: Structured data omits the repository

- **WHEN** the site-wide Organization JSON-LD renders
- **THEN** `sameAs` MUST NOT include the source repository URL

#### Scenario: Store listing source text omits the repository

- **WHEN** `description/en.md` is reviewed
- **THEN** it contains no URL to the source repository

### Requirement: Support Routed Through Chrome Web Store

User support flows — issue reports, account-deletion requests, Pro upgrade contact, and dispute contact — SHALL direct users to the Chrome Web Store listing's support tab (`https://chromewebstore.google.com/detail/web-page-downloader/aeojmgngnebhbjpncamiplkimkbnmpmk/support`).

#### Scenario: Footer report-an-issue

- **WHEN** a visitor clicks "Report an issue" in the marketing footer
- **THEN** the Chrome Web Store support tab opens

#### Scenario: Privacy account-deletion channel

- **WHEN** a visitor reads the privacy page's data-deletion section
- **THEN** the named deletion-request channel is the Chrome Web Store support tab

#### Scenario: Pricing Pro upgrade path

- **WHEN** a visitor reads the pricing page's Pro upgrade instructions
- **THEN** the instructed contact channel is the Chrome Web Store support tab

#### Scenario: Terms and troubleshooting contact

- **WHEN** the terms dispute clause or the troubleshooting docs name a contact channel
- **THEN** the named channel is the Chrome Web Store support tab
