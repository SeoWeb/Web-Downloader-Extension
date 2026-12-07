## ADDED Requirements

### Requirement: Asset waits are bounded on every scrape path

Every phase that awaits a batch of asset handler promises — the main-page category wait and the linked-page image/CSS/JS/document waits — SHALL carry a safety bound sized from the remaining workload, and SHALL return promptly after a user stop once the request queue has settled the download's dropped requests. No asset wait SHALL be unbounded, and a stop SHALL NOT have to wait for the safety bound to elapse when every request has been settled as cancelled.

#### Scenario: Stop on a linked-page crawl returns promptly

- **GIVEN** a multi-page download is fetching a linked page's images, some of which are in retry backoff
- **WHEN** the user presses Stop
- **THEN** the linked page's image wait resolves as soon as the queue settles the cancelled requests
- **AND** the download reaches its cancellation/salvage report without waiting for any per-resource timeout

#### Scenario: Linked-page asset wait has a safety bound

- **GIVEN** a linked page's asset handler promise never settles because of an unforeseen defect
- **WHEN** the safety bound elapses
- **THEN** the remaining assets are recorded as failed and the crawl proceeds
