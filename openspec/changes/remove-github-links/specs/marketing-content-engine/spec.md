# marketing-content-engine (MODIFIED) — Delta Spec

## MODIFIED Requirements

### Requirement: Docs, Changelog, About

The site SHALL expose documentation, a changelog, and an about page.

#### Scenario: Docs

- **WHEN** a visitor opens `/docs`
- **THEN** a docs index MUST link pages covering: getting started, saving pages, collections, full-text search, sharing, and troubleshooting
- **AND** each docs page MUST render from MDX with a canonical URL and be in the sitemap

#### Scenario: Changelog

- **WHEN** a visitor opens `/changelog`
- **THEN** entries MUST render newest-first with dates and product improvements, sourced from existing release notes

#### Scenario: About

- **WHEN** a visitor opens `/about`
- **THEN** the page MUST describe the project and link the Chrome Web Store listing
- **AND** the page MUST NOT link to or claim public availability of the source repository

### Requirement: Content Honesty Policy

All public content SHALL be verifiable.

#### Scenario: No fabricated proof

- **WHEN** any marketing page renders
- **THEN** it MUST NOT contain fabricated testimonials, invented metrics, or unverifiable claims
- **AND** social proof MUST be limited to verifiable sources: real screenshots and the Chrome Web Store listing

#### Scenario: Link hygiene

- **WHEN** the change ships
- **THEN** every header/footer link MUST resolve (no 404s), including `/privacy`, `/terms`, and the Chrome Web Store URL
- **AND** no marketing link MAY reference the source repository

### Requirement: Store Description Brand Alignment

The Chrome Web Store descriptions SHALL match the product and brand.

#### Scenario: English listing

- **WHEN** `description/en.md` is reviewed
- **THEN** it MUST brand as PagePocket, MUST NOT claim "100% local processing" or "no accounts", MUST describe cloud save, full-text search, and share links accurately, and MUST NOT reference the source repository

#### Scenario: Locale propagation

- **WHEN** the English listing is updated
- **THEN** every other `description/*.md` locale MUST at minimum have the brand name corrected and the local-processing/no-accounts claim removed, with a note that full re-translation is a follow-up
