## ADDED Requirements

### Requirement: Streaming bounded gzip decompression

The server SHALL decompress gzip-encoded resource uploads incrementally, without holding the whole compressed or inflated payload in memory. The compressed stream MUST be written to a temporary file inside the session's storage directory. Decompression MUST run in a worker thread, not on the event loop. It MUST write inflated output directly to disk in bounded pieces while counting bytes against the inflate cap (the minimum of `max_resource_inflate_mb` and the remaining session budget). Multi-member gzip streams MUST remain supported. Crossing the cap MUST abort with 413 `inflated_size_exceeded`. A malformed or truncated stream MUST yield 400 `decompression_failed`. Temporary files MUST be removed on every outcome.

#### Scenario: Large gzip resource uses bounded memory

- **WHEN** a client uploads a gzip resource that inflates to 45 MB with a 50 MB cap
- **THEN** the resource is stored with the correct inflated content
- **AND** peak additional process memory attributable to the request stays under 8 MB

#### Scenario: Gzip bomb aborted mid-stream

- **WHEN** a 100 KB gzip payload would inflate past the inflate cap
- **THEN** the server responds 413 `inflated_size_exceeded`
- **AND** no partial resource file or temporary file remains on disk

#### Scenario: Event loop stays responsive during decompression

- **WHEN** a large gzip resource is being decompressed
- **THEN** a concurrent `GET /api/v1/health` request completes without waiting for the decompression to finish

### Requirement: Heavy-upload concurrency limit

The server SHALL bound the number of memory- or disk-heavy upload requests processed at the same time. Gzip resource uploads, HTML chunk uploads, and multipart parts larger than the spool threshold MUST acquire a process-wide slot (`max_concurrent_heavy_uploads`, default 4) before reading the body. A request that cannot get a slot within `heavy_upload_wait_seconds` (default 10) MUST receive 503 with `error: "server_busy"` and a `Retry-After` header, and MUST NOT have persisted anything.

#### Scenario: Burst beyond the limit waits then proceeds

- **WHEN** 6 heavy uploads arrive together with a limit of 4 and the first ones finish within the wait window
- **THEN** all 6 complete successfully

#### Scenario: Sustained overload sheds load

- **WHEN** 4 heavy uploads hold their slots longer than the wait window and a 5th arrives
- **THEN** the 5th receives 503 `server_busy` with `Retry-After`

### Requirement: Bounded JSON upload bodies

The server SHALL keep the in-memory size of JSON upload bodies small. `max_json_body_mb` and `max_html_chunk_size_cap_mb` MUST be bounded (SUPERSEDED: defaults are 48 and 32 so the deployed extension's unsplit pages still upload; the chunk cap MUST stay below the body cap, and concurrency is bounded by the large-body gate and heavy-upload semaphore). The HTML chunk handler MUST encode the chunk to bytes at most once per request, reusing the result for size accounting and content hashing.

#### Scenario: Oversized JSON body rejected before parsing

- **WHEN** a client sends a 25 MB JSON body to the HTML chunk endpoint
- **THEN** the server responds 413 before parsing the body

### Requirement: Multipart spooling on the guarded volume

Temporary files created while parsing multipart uploads SHALL reside on the storage volume measured by the disk guard. The process temp directory MUST be set to a directory under `storage_root` that is created at startup. Leftover temporary files older than one hour MUST be removed by the periodic cleanup.

#### Scenario: Spooled part counted by the disk guard

- **WHEN** a 20 MB multipart resource upload is being parsed
- **THEN** its spooled bytes are written under `storage_root`
- **AND** the storage-volume usage reading used by the 507 guard includes them

#### Scenario: Leftover spool files removed

- **WHEN** the periodic cleanup runs and the temp directory contains a file last modified 2 hours ago
- **THEN** the file is deleted
