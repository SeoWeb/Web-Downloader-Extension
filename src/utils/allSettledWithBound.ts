/**
 * Promise.allSettled with a safety bound.
 *
 * SHARED helper for the bounded asset waits on every scrape path:
 * - download-core's main-page category wait (D7 / task 1.3) keeps its own
 *   local copy for now; when that file is next owned for edits it should
 *   re-point at this module (the signatures match).
 * - the linked-page scraper's image/CSS/JS/document wait
 *   (asset-wait-bounds / task 4.4) imports it from here. The scraper cannot
 *   import the helper from download-core — that would be a module cycle
 *   (download-core imports LinkedPageScraper).
 *
 * Behaves like Promise.allSettled while every promise settles within
 * `boundMs`. If the bound elapses first, the wait is RELEASED: entries
 * that already settled keep their real outcome, entries that have not
 * settled are reported as REJECTED with a synthetic timeout error, so a
 * single stalled entry (e.g. a request queue paused forever) cannot hold
 * the caller hostage. Late settle/reject of an abandoned entry is recorded
 * into the local array and otherwise ignored (no unhandled rejection).
 * The timer is cleared in `finally` — no stray timer outlives the wait.
 *
 * `label` names the wait in the synthetic timeout error so the log tells
 * you WHICH wait tripped ("Asset-category" / "Linked-page asset").
 */
export async function allSettledWithBound<T>(
  promises: Promise<T>[],
  boundMs: number,
  label = "Asset-category",
): Promise<PromiseSettledResult<T>[]> {
  const results: Array<PromiseSettledResult<T> | undefined> = new Array(
    promises.length,
  );
  const trackers = promises.map((promise, index) =>
    promise.then(
      (value) => {
        results[index] = { status: "fulfilled", value };
      },
      (reason) => {
        results[index] = { status: "rejected", reason };
      },
    ),
  );

  let boundTimer: ReturnType<typeof setTimeout> | undefined;
  const bound = new Promise<PromiseSettledResult<T>[]>((resolve) => {
    boundTimer = setTimeout(() => {
      // NB: build the output from the INDICES — a plain results.map() would
      // preserve the empty slots of the sparse array as holes instead of
      // running the fallback for them.
      resolve(
        promises.map((_promise, index) => {
          const result: PromiseSettledResult<T> | undefined = results[index];
          return (
            result ?? {
              status: "rejected",
              reason: new Error(`${label} wait exceeded its safety bound`),
            }
          );
        }),
      );
    }, boundMs);
  });

  const allSettled = Promise.all(trackers).then(
    () => results as PromiseSettledResult<T>[],
  );

  try {
    return await Promise.race([allSettled, bound]);
  } finally {
    clearTimeout(boundTimer);
  }
}
