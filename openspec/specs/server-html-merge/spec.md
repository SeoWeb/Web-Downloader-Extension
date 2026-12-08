# Server HTML Merge Specification

## Purpose

Server-side HTML chunk merging for the Website Downloader microservice. Covers incremental chunk storage, linked page separation, full merge on finalization, complexity analysis, and output validation.

## Requirements

### Requirement: Incremental HTML Chunk Merging

The server SHALL merge HTML chunks incrementally as they are uploaded, using a skeleton-and-chunks approach similar to the client-side HtmlAssembler. The merge is performed when the session transitions from `uploading` to `assembling` status (triggered by finalization after scrape-complete). When the skeleton is reconstructed from the first chunk (after a server restart), that chunk SHALL be marked as consumed so it is not emitted a second time as body content.

#### Scenario: First chunk initializes skeleton

- **WHEN** the first HTML chunk is uploaded to a session
- **THEN** the server stores it as the HTML skeleton document
- **AND** identifies the insertion point (default: before `</body>`)

#### Scenario: Subsequent chunks are queued

- **WHEN** additional HTML chunks are uploaded
- **THEN** the server stores them as queued chunks associated with the session
- **AND** tracks the total accumulated size

#### Scenario: Restart-during-upload does not duplicate the first scroll

- **WHEN** the server restarts during a scrape and the merge reconstructs the skeleton from the scrollIndex-0 chunk
- **THEN** that chunk is excluded from the chunk list applied into the skeleton
- **AND** the merged HTML contains the first scroll's content exactly once

#### Scenario: Chunk deduplication by hash and scrollIndex

- **WHEN** an HTML chunk has the same content hash AND scrollIndex as a previously uploaded chunk for the same session and page (main or linked)
- **THEN** the server skips the duplicate chunk and does not increase the total size
- **AND** returns a response indicating the chunk was deduplicated
- **AND** chunks with the same hash but different scrollIndex are NOT deduplicated (the same content may appear at different scroll positions; this strategy favors correctness for network retries at the cost of potential duplication in the merged HTML)

### Requirement: Linked Page HTML Merge

The server SHALL merge HTML chunks for linked pages separately from the main page, producing a separate merged HTML document per linked page.

#### Scenario: Linked page chunk storage

- **WHEN** HTML chunks are uploaded with `pageType: linked` and a `pageUrl` identifier
- **THEN** the server stores them in a separate chunk list per `pageUrl`
- **AND** deduplication applies independently per page

#### Scenario: Linked page merge on finalization

- **WHEN** the session is finalized
- **THEN** each linked page's chunks are merged independently using the same skeleton-and-chunks algorithm
- **AND** each linked page produces a separate merged HTML document for the `pages/` directory

### Requirement: Full HTML Merge on Finalization

The server SHALL produce a complete merged HTML document when the session is finalized, combining the skeleton and all chunks. The merge SHALL NOT produce duplicated body content.

#### Scenario: Skeleton with body insertion point

- **WHEN** the session is finalized and the skeleton contains a `</body>` tag
- **THEN** all chunks are inserted before the `</body>` tag in the skeleton
- **AND** the resulting HTML is a valid, well-formed document

#### Scenario: Skeleton without body tag

- **WHEN** the session is finalized and the skeleton does not contain a `</body>` tag
- **THEN** the chunks are appended at the end of the HTML
- **AND** a warning is logged about the missing insertion point

#### Scenario: Safe merge fallback for complex HTML

- **WHEN** the merge produces content exceeding the configured maximum HTML size
- **THEN** the server falls back to a safe merge that concatenates only body content
- **AND** truncates with a comment if the combined content exceeds limits
- **AND** the safe merge SHALL deduplicate chunk body content that is identical to or a subset of the skeleton body content

#### Scenario: Safe merge skips duplicate body content

- **WHEN** the safe merge is triggered and a chunk's body content is identical to the skeleton body
- **THEN** the chunk's body content SHALL be skipped
- **AND** the merged output SHALL contain the skeleton body content exactly once

#### Scenario: Safe merge skips subset body content

- **WHEN** the safe merge is triggered and a chunk's body content is a substring of the skeleton body
- **THEN** the chunk's body content SHALL be skipped
- **AND** only chunks with genuinely new body content SHALL be appended

### Requirement: HTML Complexity Analysis

The server SHALL analyze HTML complexity using per-document analysis to detect potential exponential growth scenarios before merging.

#### Scenario: Excessive element count detected

- **WHEN** the combined element count across skeleton and chunks exceeds 100,000 elements
- **THEN** the server uses the safe merge strategy instead of DOM-based merging

#### Scenario: Deeply nested structure detected

- **WHEN** ANY individual document (skeleton or any chunk file) contains elements with more than 50 levels of nesting
- **THEN** the server uses the safe merge strategy

#### Scenario: Large table detected

- **WHEN** ANY individual document (skeleton or any chunk file) contains a table with more than 5,000 rows
- **THEN** the server uses the safe merge strategy

#### Scenario: Excessive nested tables

- **WHEN** ANY individual document (skeleton or any chunk file) contains more than 10 nested tables
- **THEN** the server uses the safe merge strategy

#### Scenario: Early-exit on element threshold

- **WHEN** the running element count total exceeds 100,000 during per-chunk counting
- **THEN** the server immediately returns `is_complex=True` without processing remaining chunks

### Requirement: DOM Merge Superset Detection

The DOM merge SHALL detect when all chunk body content is a subset of the skeleton body content and return the skeleton as-is without appending.

#### Scenario: All chunks identical to skeleton

- **WHEN** the DOM merge runs and all chunk body content is identical to the skeleton body content
- **THEN** the skeleton HTML SHALL be returned unchanged
- **AND** no chunk body content SHALL be appended

#### Scenario: All chunks are subsets of skeleton

- **WHEN** the DOM merge runs and each chunk's body content is a substring of the skeleton body content
- **THEN** the skeleton HTML SHALL be returned unchanged
- **AND** no chunk body content SHALL be appended

#### Scenario: First-child match but remaining content differs

- **WHEN** the DOM merge runs and the first body child of the combined chunks matches the skeleton's first body child
- **AND** the combined chunks contain body children NOT present in the skeleton
- **THEN** the new body children SHALL be appended to the skeleton
- **AND** the existing skeleton body content SHALL NOT be duplicated

### Requirement: Merged HTML Validation

The server SHALL validate the merged HTML output to ensure it is well-formed.

#### Scenario: Valid merged output

- **WHEN** the merge is complete and the output passes validation
- **THEN** the merged HTML is stored as the session's final HTML content under `<storage_root>/<session_id>/output/merged.html`
- **AND** all chunk files are deleted from `<storage_root>/<session_id>/chunks/` to reclaim disk space
- **AND** the HTML chunk records in the database are marked as merged (or deleted)

#### Scenario: Invalid merged output

- **WHEN** the merge produces malformed HTML
- **THEN** the server attempts a safe merge as fallback
- **AND** if the safe merge also fails, marks the session as `failed` with an error message

### Requirement: Same-index chunk replacement

When an HTML chunk is uploaded at a (page, scroll index) that already holds a chunk with different content, the server SHALL replace the superseded chunk: the database rows are swapped in the same transaction as the replacement insert, the chunk count is unchanged, and the merged output contains that scroll position's content exactly once. When the replaced index is the skeleton-source chunk (the chunk the page's skeleton was initialized from), the server SHALL regenerate the skeleton from the new content instead of registering the replacement as an appended chunk, so the merged output contains the first scroll's new content exactly once and the superseded first-scroll content is gone. Exact retransmissions (same content hash and scroll index) remain deduplicated without replacement.

#### Scenario: Non-zero index replacement swaps the registration

- **GIVEN** a page with chunks registered at scroll indexes 0 and 1
- **WHEN** a chunk with different content is uploaded at scroll index 1
- **THEN** the superseded chunk's registration is replaced, not appended
- **AND** the merged HTML contains the new index-1 content exactly once and never the superseded content

#### Scenario: Skeleton-source replacement regenerates the skeleton

- **GIVEN** a page whose skeleton was initialized from the scroll-index-0 chunk
- **WHEN** a chunk with different content is uploaded at scroll index 0
- **THEN** the skeleton is regenerated from the new content
- **AND** the merged HTML contains the new first-scroll content exactly once
- **AND** the superseded first-scroll content does not appear in the merged output

#### Scenario: Skeleton-source replacement after in-memory job eviction

- **GIVEN** the in-memory assembly job was evicted and reloaded from disk, with the skeleton-source chunk excluded from the chunk list
- **WHEN** a chunk with different content is uploaded at scroll index 0
- **THEN** the skeleton is regenerated from the new content
- **AND** the merged output does not duplicate the first scroll

#### Scenario: Exact retransmission stays deduplicated

- **WHEN** a chunk is uploaded with the same content hash and scroll index as an existing chunk
- **THEN** the upload is deduplicated and no replacement occurs

### Requirement: Chunk body text survives DOM merge

The DOM-based merge SHALL carry chunk body text — not only child elements — into the merged output. A chunk whose body is bare text with no element wrapper, alone or mixed with elements, SHALL appear in the merged HTML at the body insertion position. Bare-text content already contained in the skeleton SHALL NOT be duplicated.

#### Scenario: Text-only chunk is not dropped

- **GIVEN** a skeleton with element children and a chunk whose body is bare text with no element wrapper
- **WHEN** the DOM merge runs
- **THEN** the merged HTML contains the chunk's text

#### Scenario: Mixed text and elements are both preserved

- **GIVEN** a chunk whose body contains leading bare text followed by an element
- **WHEN** the DOM merge runs
- **THEN** the merged HTML contains both the text and the element

#### Scenario: Bare text already in the skeleton is not duplicated

- **GIVEN** a chunk whose bare-text body is already contained in the skeleton body
- **WHEN** the DOM merge runs
- **THEN** the skeleton is returned unchanged without duplicating the text

### Requirement: HTML chunk page type is a closed set

The HTML chunk upload endpoint SHALL accept `pageType` only as one of `main` or `linked`. Any other value, including path segments such as `../`, MUST be rejected with 422 before any database or filesystem access. The merger service MUST receive the validated enum value, never the raw request string. It MUST itself refuse to create a job whose page type is outside the closed set.

#### Scenario: Valid page types accepted

- **WHEN** a client uploads a chunk with `pageType` `main` or `linked`
- **THEN** the chunk is processed normally

#### Scenario: Traversal page type rejected

- **WHEN** a client uploads a chunk with `pageType` `../../other-session/chunks/main`
- **THEN** the server responds 422
- **AND** no merger job, chunk row, or file is created

### Requirement: Confined recursive deletion

Every recursive directory deletion performed by the server SHALL be confined to the storage root. This covers chunk directories after merge, session directories on delete, expiry and eviction, and orphaned directories. Before deleting, the target MUST be resolved through the path-confinement helper against `storage_root`. A target that resolves outside `storage_root`, or to `storage_root` itself, MUST NOT be deleted and MUST be logged at ERROR level.

#### Scenario: Escaping target refused

- **WHEN** a deletion is requested for a path that resolves outside `storage_root`
- **THEN** nothing is deleted and an ERROR log entry records the refused path

#### Scenario: Normal chunk cleanup still works

- **WHEN** a session's main page is merged successfully
- **THEN** its `chunks/main/main` directory under the session directory is removed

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
