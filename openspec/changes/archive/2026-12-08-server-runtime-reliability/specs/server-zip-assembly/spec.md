## ADDED Requirements

### Requirement: Archive writing does not block the event loop

The server SHALL perform archive file writing and compression (ZIP entries and single-file output) in a worker thread, not on the asyncio event loop. The worker MUST receive an immutable assembly plan: entries, paths, and HTML/text payloads already computed. The worker MUST NOT use the database session. Progress MUST be reported back to the event loop, which persists progress updates under the existing batching rules. Errors raised in the worker MUST propagate to the existing assembly error handling unchanged.

#### Scenario: Other requests served during assembly

- **WHEN** a session with 500 MB of resources is being assembled
- **THEN** a concurrent `GET /api/v1/health` responds within 1 second

#### Scenario: Progress still reported

- **WHEN** archive writing is in progress in the worker thread
- **THEN** the session's assembly progress advances through the existing progress field at the batched update cadence

#### Scenario: Worker failure handled

- **WHEN** writing an entry raises an exception in the worker thread
- **THEN** the session is marked failed via the existing assembly error handling and the partial archive is removed
