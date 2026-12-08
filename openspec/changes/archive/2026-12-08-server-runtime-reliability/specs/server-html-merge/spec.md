## ADDED Requirements

### Requirement: Merger state survives server restart

The HTML merger SHALL treat the persisted chunk files and skeleton as authoritative whenever its in-memory state for a page is missing. Before applying a newly uploaded chunk to a page with no in-memory job, the server MUST rebuild that page's job from disk: restore the persisted skeleton and its source scroll index, and register all previously persisted chunks. Only if nothing is persisted for that page may it start a blank job. At finalization, the merge MUST include every page that has persisted chunks, rebuilding from disk any page missing from memory, even when other pages of the same session are present in memory.

#### Scenario: Restart between chunks of the main page

- **WHEN** chunks 0-4 of the main page were uploaded, the server restarted, and chunks 5-9 are uploaded afterwards
- **THEN** chunk 5 is registered as body content, not used as the skeleton
- **AND** the finalized `index.html` contains the content of chunks 0-9 in scroll order

#### Scenario: Restart with linked pages partly in memory

- **WHEN** a linked page received chunks before a restart, the main page receives chunks only after the restart, and the session is finalized
- **THEN** the merge includes both the main page and the linked page
- **AND** finalization does not fail with "No main page HTML found"

#### Scenario: Genuinely first chunk

- **WHEN** the first chunk for a page arrives and nothing is persisted for that page
- **THEN** it initializes the skeleton as before
