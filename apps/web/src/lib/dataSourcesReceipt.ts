import { replaceEqualDeep } from '@tanstack/react-query';

export interface DataSourcesReceipt {
  readonly wallTime: number;
  readonly monotonicTime: number;
}

const receipts = new WeakMap<object, DataSourcesReceipt>();
const requestStarts = new WeakMap<object, DataSourcesReceipt>();

export function getDataSourcesReceipt(data: object): DataSourcesReceipt | undefined {
  return receipts.get(data);
}

/**
 * Capture the instant a freshness request starts, before the transport awaits
 * anything. The server's `timestamp` dates the evidence itself; this anchor
 * dates how long the tab has already been waiting to read it, so a slow
 * response cannot hand an already-expired claim a fresh lease.
 */
export function beginDataSourcesFreshnessRequest(): DataSourcesReceipt {
  return { wallTime: Date.now(), monotonicTime: performance.now() };
}

/** Attach that start instant to the payload the transport hands back. */
export function attachDataSourcesFreshnessRequest(data: object, startedAt: DataSourcesReceipt): void {
  requestStarts.set(data, startedAt);
}

// Stamp the stored object, not the incoming one: an identical refetch must
// keep its original anchor, even if React Query advances dataUpdatedAt. The
// transport's start instant is resolved before the merge, because a partial
// structural share builds a new object that the incoming payload cannot name.
// A payload with no transport anchor (in-process fixture or legacy read) is
// stamped at insertion, the only receipt that read carries; the server
// timestamp is still required, so a payload that dates nothing stays expired.
export function shareDataSourcesFreshness(previous: unknown, incoming: unknown): unknown {
  const startedAt = typeof incoming === 'object' && incoming !== null
    ? requestStarts.get(incoming)
    : undefined;
  const cached = replaceEqualDeep(previous, incoming);
  if (cached === previous || cached === null || typeof cached !== 'object') return cached;
  if (!receipts.has(cached)) {
    receipts.set(cached, startedAt ?? { wallTime: Date.now(), monotonicTime: performance.now() });
  }
  return cached;
}
