'use client';

import Link from 'next/link';
import { useEffect, useId, useRef, useState } from 'react';
import { Activity, AlertTriangle, Clock, X } from 'lucide-react';

import type { DashboardContextValue } from '@/contexts/DashboardContext/types';
import type { FreshnessBucket } from '@/lib/api';
import { probeBackendReadiness } from '@/lib/backendHealth';
import { useMarketFreshness } from '@/lib/queries';
import { cn } from '@/lib/utils';

const SESSION_KEY = 'vnibb-freshness-banner-dismissed-hash';
const EMPTY_BUCKETS: readonly FreshnessBucket[] = [];

// Legacy vocabulary only: an older client never sees an unknown status key.
const STATUS_LABELS: Record<FreshnessBucket['status'], string> = {
  fresh: 'Fresh',
  stale: 'Delayed',
  critical: 'Degraded',
  unknown: 'Unknown',
};

function hasSettlementGap(bucket: FreshnessBucket): boolean {
  return bucket.reason !== 'future_observation' && bucket.reason !== 'observation_unavailable'
    && (bucket.raw_ahead_of_validation === true
      || bucket.reason === 'latest_sync_unsettled' || bucket.reason === 'awaiting_settlement_validation');
}

function describeBucket(bucket: FreshnessBucket) {
  if (bucket.reason === 'future_observation') {
    return 'latest observation is future-dated; sync health unknown';
  }
  if (bucket.reason === 'observation_unavailable') {
    return 'latest observation unavailable; sync health unknown';
  }
  if (hasSettlementGap(bucket)) {
    return foreignMaxima(bucket);
  }
  const age = measuredAge(bucket);
  if (!age) return 'unknown age';
  return `as of ${bucket.last_data_date} · ${age}`;
}

/**
 * The measured age of the validated observation, in the published unit. Only
 * a present date and age produce a label, so no date and no unit is invented.
 */
function measuredAge(bucket: FreshnessBucket): string | null {
  if (!bucket.last_data_date || bucket.age_days == null) return null;
  const days = Math.floor(bucket.age_days);
  const unit = ageUnit(bucket);
  if (unit === 'sessions') return `${days} session${days === 1 ? '' : 's'} old`;
  if (unit === 'unknown') {
    // The older wire used these scopes for plain calendar days.
    return `${days} old (unit unknown: market sessions or calendar days)`;
  }
  return `${days} day${days === 1 ? '' : 's'} old`;
}

/** Scopes whose older wire values were calendar days but can now be sessions. */
const SESSION_SCOPES: Record<string, true> = {
  daily_observations: true,
  validated_trade_dates: true,
  raw_stored_rows: true,
  stored_snapshots: true,
};

/**
 * `age_basis` is the only authoritative unit. Without it a session-capable
 * scope is ambiguous — the older wire used those scopes for calendar days — so
 * the unit stays unknown rather than being guessed. A scope-free legacy bucket
 * and a wall-clock publication scope keep plain day labels.
 */
function ageUnit(bucket: FreshnessBucket): 'sessions' | 'days' | 'unknown' {
  if (bucket.age_basis === 'market_sessions') return 'sessions';
  if (bucket.age_basis === 'calendar_days') return 'days';
  if (bucket.scope && SESSION_SCOPES[bucket.scope]) return 'unknown';
  return 'days';
}

/**
 * Independent maxima, named exactly; no "through" continuity is claimed.
 *
 * `raw_last_data_date` keeps the meaning every older bundle already read: the
 * latest row that carries a usable value. The unrestricted maximum is the
 * additive `latest_raw_data_date`, so a raw-only newer row is never restated
 * as continuous coverage. A wire from before that field still reported the
 * unrestricted maximum in `raw_last_data_date` next to `usable_last_data_date`;
 * read it that way rather than treating it as the usable maximum.
 */
function foreignMaxima(bucket: FreshnessBucket): string {
  const validated = bucket.settled_last_data_date ?? bucket.last_data_date ?? 'unknown';
  // The earliest wire carried no `usable` field at all: its `raw_last_data_date`
  // was filtered to non-null volume/value, so it was the usable maximum, and
  // the unrestricted maximum it never reported stays named unknown.
  if (!('usable_last_data_date' in bucket)) {
    return `latest usable ${bucket.raw_last_data_date ?? 'unknown'} · latest raw unknown · latest validated ${validated}`;
  }
  // Two later wires carried a `usable` field. The transitional one still wrote
  // the unrestricted maximum into `raw_last_data_date`; the current one writes
  // the usable alias there and the unrestricted maximum into the additive
  // `latest_raw_data_date`, which it always sends (empty as an explicit null).
  // So the additive field wins when present, and without it a wire that has a
  // `usable` field was reporting the unrestricted maximum in that slot.
  const raw = 'latest_raw_data_date' in bucket
    ? bucket.latest_raw_data_date
    : bucket.raw_last_data_date;
  return `latest raw ${raw ?? 'unknown'}`
    + ` · latest validated ${validated}`
    + ` · latest usable ${bucket.usable_last_data_date ?? 'unknown'}`;
}

/**
 * A settlement qualifier names what was not validated, not which receipt is
 * missing: the payload may hold a completed settlement for the newer raw date
 * while the row still fails the usability predicate. Older payloads carried
 * detail that said otherwise, so this line is replaced rather than repeated.
 */
function settlementDetail(bucket: FreshnessBucket): string | null {
  if (!hasSettlementGap(bucket)) {
    return bucket.detail;
  }
  const validated = bucket.settled_last_data_date ?? bucket.last_data_date ?? null;
  return validated
    ? 'Newer raw rows were not validated by the evidence examined; no continuity is implied.'
    : 'No validated observation date was found in the evidence examined; no continuity is implied.';
}

/**
 * Event-only classification, kept apart from its timing. A corporate-action
 * calendar date says nothing about ingestion, so such a bucket never measures
 * freshness — but its timing may still be explicitly unknown, which is not the
 * same as being past and must never be inferred as one.
 */
const EVENT_SCOPE = 'scheduled_events';
/** The calendar column the event source publishes, never an observation clock. */
const EVENT_TIMESTAMP_BASIS = 'event_date';

function isEventOnly(bucket: FreshnessBucket): boolean {
  if (bucket.event_timing != null) return true;
  if (bucket.reason === 'future_event_date'
    || bucket.reason === 'current_event_date'
    || bucket.reason === 'event_date_only') return true;
  return bucket.scope === EVENT_SCOPE || bucket.timestamp_basis === EVENT_TIMESTAMP_BASIS;
}

/** Calendar timing of a scheduled event; never a sync measurement. */
function eventTiming(bucket: FreshnessBucket): string | null {
  switch (bucket.event_timing) {
    case 'upcoming': return 'upcoming scheduled event';
    case 'current': return 'scheduled today';
    case 'past': return 'past scheduled event';
    case 'unknown': return 'scheduled event date; timing unknown';
    default: break;
  }
  switch (bucket.reason) {
    case 'future_event_date': return 'upcoming scheduled event';
    case 'current_event_date': return 'scheduled today';
    case 'event_date_only': return 'past scheduled event';
    default: break;
  }
  // An event-only bucket whose timing the wire did not classify stays unknown:
  // the date alone cannot tell upcoming from past without inventing "today".
  return isEventOnly(bucket) ? 'scheduled event date; timing unknown' : null;
}

/** ISO instant, with the offset optional: an absent offset means UTC, not local. */
const ISO_INSTANT = /^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}(?::\d{2}(?:\.\d{1,9})?)?)(Z|[+-]\d{2}:?\d{2})?$/i;

/**
 * Crawl maxima are UTC instants. The API sends either an explicit offset/Z
 * instant or a zone-less UTC datetime; a zone-less value must never be read as
 * browser-local wall time, which shifts the instant and can cross a DST edge.
 * Anything else is unusable rather than guessed at.
 */
function normalizeCrawlInstant(value: string): Date | null {
  const match = ISO_INSTANT.exec(value.trim());
  if (!match) return null;

  const [, date, clock, offset] = match;
  const [year, month, day] = date.split('-').map(Number);
  const [hour, minute] = clock.split(':').map(Number);
  const probe = new Date(`${date}T${clock}Z`);
  // A calendar-invalid wall time rolls over (Feb 30 → Mar 2) instead of failing.
  const valid = !Number.isNaN(probe.getTime())
    && probe.getUTCFullYear() === year
    && probe.getUTCMonth() + 1 === month
    && probe.getUTCDate() === day
    && probe.getUTCHours() === hour
    && probe.getUTCMinutes() === minute;
  if (!valid) return null;

  const parsed = new Date(`${date}T${clock.replace(/(\.\d{3})\d+$/, '$1')}${offset ?? 'Z'}`);
  return Number.isNaN(parsed.getTime()) ? null : parsed;
}

/** Independent crawl maximum, rendered in UTC; no instant means no time shown. */
function CrawlMaximum({ value }: { value: string }) {
  const instant = normalizeCrawlInstant(value);
  if (!instant) return null;
  const iso = instant.toISOString();
  const dateTime = iso.replace(/\.000Z$/, 'Z');
  return (
    <p className="text-[var(--text-secondary)]">
      Dataset crawl maximum (UTC) <time dateTime={dateTime}>{`${iso.slice(0, 10)} ${iso.slice(11, 16)}`}</time>
    </p>
  );
}

type BackendState = 'checking' | 'healthy' | 'degraded' | 'offline';

const BACKEND_LABELS: Record<BackendState, string> = {
  checking: 'Checking',
  healthy: 'Reachable',
  degraded: 'Degraded',
  offline: 'Unreachable',
};

const SYNC_MESSAGES: Record<DashboardContextValue['backendSync']['status'], string> = {
  idle: 'Saved on this device',
  syncing: 'Syncing dashboard changes…',
  synced: 'Synced to the cloud',
  local: 'Saved on this device',
  error: 'Cloud sync failed. Check your connection and refresh to try again.',
};

interface DashboardHealthProps {
  backendSync: DashboardContextValue['backendSync'];
  migrationNotice?: DashboardContextValue['migrationNotice'];
  onDismissMigrationNotice?: () => void;
}

export function DashboardHealth({ backendSync, migrationNotice, onDismissMigrationNotice }: DashboardHealthProps) {
  const { data, isLoading, isError } = useMarketFreshness();
  const [connection, setConnection] = useState<BackendState>('checking');
  const [dismissedHash, setDismissedHash] = useState<string | null>(null);
  const [open, setOpen] = useState(false);
  const disclosure = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const details = useRef<HTMLElement>(null);
  const detailsId = useId();

  useEffect(() => {
    try {
      setDismissedHash(sessionStorage.getItem(SESSION_KEY));
    } catch (error) {
      if (!(error instanceof DOMException)) throw error;
    }
  }, []);

  useEffect(() => {
    let active = true;
    const checkBackend = async () => {
      const { healthOk, dataOk } = await probeBackendReadiness();
      if (active) setConnection(!healthOk ? 'offline' : dataOk ? 'healthy' : 'degraded');
    };
    void checkBackend();
    const timer = window.setInterval(checkBackend, 60_000);
    return () => {
      active = false;
      window.clearInterval(timer);
    };
  }, []);

  useEffect(() => {
    if (!open) return;
    details.current?.focus();

    function handlePointerDown(event: PointerEvent) {
      if (event.target instanceof Node && !disclosure.current?.contains(event.target)) setOpen(false);
    }
    document.addEventListener('pointerdown', handlePointerDown);
    return () => document.removeEventListener('pointerdown', handlePointerDown);
  }, [open]);

  const buckets = data?.buckets ?? EMPTY_BUCKETS;
  // A scheduled event's timing is calendar information, not a health status.
  // Event-only buckets are excluded from every freshness measurement, so an
  // event date can never raise or clear a warning.
  const measured = buckets.filter((bucket) => !isEventOnly(bucket));
  const warnings = measured.filter((bucket) => bucket.status !== 'fresh');
  const hasMeasured = measured.length > 0;
  const noMeasurements = !isError && buckets.length > 0 && !hasMeasured;
  const critical = warnings.some((bucket) => bucket.status === 'critical');
  const measuredAggregate = critical ? 'critical' : warnings.length > 0 ? 'stale' : 'fresh';
  const wireAggregate = data?.overall;
  const eventOnlyPresent = measured.length < buckets.length;
  // Legacy reports can count an unknown or stale event in the aggregate.
  // Discount only that explainable uplift; event timing itself proves nothing.
  const eventExplainsStale = measuredAggregate === 'fresh' && wireAggregate === 'stale'
    && buckets.some((bucket) => isEventOnly(bucket) && (bucket.status === 'stale' || bucket.status === 'unknown'))
    && !buckets.some((bucket) => bucket.status === 'critical');
  const unexplained = buckets.length > 0 && wireAggregate !== measuredAggregate && !eventExplainsStale;
  // Preserve tab-session dismissal identity across the banner-to-control change.
  const currentHash = [measuredAggregate, ...[...measured]
    .sort((a, b) => a.label.localeCompare(b.label))
    .map((bucket) => {
      const qualifier = bucket.reason ?? (hasSettlementGap(bucket) ? 'raw_ahead_of_validation' : 'none');
      return `${bucket.label}:${bucket.status}:${qualifier}`;
    })].join('|');
  // A prior dismissal covers only the unmixed measured warning it described; an
  // unexplained escalation is never dismissible, so it cannot be hidden.
  const dismissed = warnings.length > 0 && !unexplained && currentHash === dismissedHash;
  const warning = (warnings.length > 0 && !dismissed) || unexplained;
  const unsettled = warnings.some(hasSettlementGap);
  // Only the measured warning itself can be dismissed; an unexplained aggregate
  // never offers a control that could not hide it.
  const canDismiss = warnings.length > 0 && !unexplained && !dismissed;
  const unavailable = isError || (!hasMeasured && !noMeasurements) || unexplained;
  const freshnessLabel = isLoading ? 'Checking' : unavailable ? 'Unavailable'
    : warning ? (critical ? 'Degraded' : 'Delayed') : dismissed ? 'Dismissed'
      : noMeasurements ? 'Unmeasured' : 'Fresh';
  // Event-only rows are listed but never measured, so a fresh claim must not
  // silently count them as tracked-and-fresh sources.
  const allFreshMessage = eventOnlyPresent
    ? 'All tracked data sources with sync measurements report fresh data.'
    : 'All tracked data sources report fresh data.';
  const message = isLoading ? 'Checking data freshness…'
    : unavailable ? (warnings.length > 0 ? 'Freshness status unavailable; last reported warnings:' : 'Freshness status unavailable.')
      : noMeasurements ? 'Only scheduled-event records were reported; none measures data sync.'
          : warning ? `${unsettled ? 'Data validation' : 'Data sync'} ${freshnessLabel.toLowerCase()}.`
            : dismissed ? 'Freshness warning dismissed for this session.'
              : allFreshMessage;
  // Readiness, persistence and source observations are independent signals.
  // A successful probe covers one endpoint; it doesn't establish freshness.
  const syncMessage = SYNC_MESSAGES[backendSync.enabled ? backendSync.status : 'local'];
  const incident = connection === 'offline' ? 'Backend unreachable'
    : connection === 'degraded' ? 'Backend degraded'
      : backendSync.enabled && backendSync.status === 'error' ? 'Sync issue'
        : migrationNotice?.tone === 'warning' ? 'Storage notice' : null;
  const attention = Boolean(incident) || (!isLoading && (warning || unavailable || noMeasurements));
  const label = incident ?? freshnessLabel;
  const Icon = attention ? AlertTriangle : isLoading ? Clock : Activity;

  function close() {
    setOpen(false);
    trigger.current?.focus();
  }

  function dismiss() {
    setDismissedHash(currentHash);
    try {
      sessionStorage.setItem(SESSION_KEY, currentHash);
    } catch (error) {
      if (!(error instanceof DOMException)) throw error;
    }
    close();
  }

  return (
    <div
      ref={disclosure}
      className="shrink-0"
      onBlur={(event) => {
        if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) setOpen(false);
      }}
      onKeyDown={(event) => {
        if (!open || event.key !== 'Escape') return;
        event.preventDefault();
        event.stopPropagation();
        close();
      }}
    >
      <button
        ref={trigger}
        type="button"
        aria-label={`Workspace health: ${label}`}
        aria-expanded={open}
        aria-controls={open ? detailsId : undefined}
        onClick={() => open ? close() : setOpen(true)}
        className={cn(
          'inline-flex h-11 min-w-11 items-center justify-center gap-1.5 rounded-md border px-2 text-xs font-semibold transition-colors hover:bg-[var(--bg-hover)] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--focus-ring-color)]',
          attention
            ? 'border-[var(--color-state-border)] bg-[var(--color-state-bg)] text-[var(--color-warning)]'
            : 'border-[var(--border-strong)] bg-[var(--bg-tertiary)] text-[var(--text-secondary)]',
        )}
      >
        <Icon size={15} aria-hidden="true" />
        <span className="hidden xl:inline">{label}</span>
      </button>
      <span role="status" className="sr-only">{incident ? `${incident}. ` : ''}{message}</span>
      {open && (
        <section
          id={detailsId}
          ref={details}
          aria-label="Workspace health details"
          tabIndex={-1}
          className="absolute right-2 top-full z-[120] mt-1 max-h-[min(28rem,65dvh)] w-[min(24rem,calc(100%-1rem))] overflow-y-auto overscroll-contain rounded-md border border-[var(--border-strong)] bg-[var(--bg-elevated)] p-3 text-xs leading-5 text-[var(--text-primary)] shadow-lg focus-visible:outline-2 focus-visible:outline-[var(--focus-ring-color)]"
        >
          <div className="flex items-center justify-between gap-2">
            <h2 className="text-sm font-semibold">Workspace health</h2>
            <button type="button" onClick={close} aria-label="Close workspace health" className="grid size-11 shrink-0 place-items-center rounded-md hover:bg-[var(--bg-hover)]">
              <X size={16} aria-hidden="true" />
            </button>
          </div>
          <dl className="mb-3 space-y-1 text-[var(--text-secondary)]">
            <div>
              <dt className="inline font-semibold text-[var(--text-primary)]">API reachability: </dt>
              <dd className="inline">
                {BACKEND_LABELS[connection]}
                <span className="block">Only checks HTTP responses from the health and VNM ratios endpoints. It does not verify data availability or freshness.</span>
              </dd>
            </div>
            <div><dt className="inline font-semibold text-[var(--text-primary)]">Layout storage: </dt><dd className="inline">{syncMessage}</dd></div>
          </dl>
          {backendSync.enabled && backendSync.loadPaused && (
            <p className="mb-2 text-[var(--text-secondary)]">
              Changes are uploaded, but this device won&apos;t automatically pull layouts while you have custom workspaces.
            </p>
          )}
          {migrationNotice && (
            <div className="mb-3 rounded-md border border-[var(--border-default)] p-2">
              <h3 className="font-semibold">{migrationNotice.message}</h3>
              <p className="text-[var(--text-secondary)]">{migrationNotice.detail}</p>
              {onDismissMigrationNotice && (
                <button type="button" onClick={() => { onDismissMigrationNotice(); close(); }} className="min-h-11 underline underline-offset-2">
                  Dismiss storage notice
                </button>
              )}
            </div>
          )}
          <h3 className="font-semibold">Data freshness</h3>
          <p className="text-[var(--text-secondary)]">{message}</p>
          {buckets.length > 0 && (
            <ul className="my-2 divide-y divide-[var(--border-subtle)] border-y border-[var(--border-subtle)]">
              {buckets.map((bucket) => {
                const eventOnly = isEventOnly(bucket);
                const detail = settlementDetail(bucket);
                const settlement = hasSettlementGap(bucket);
                // The measured age of the validated receipt is a separate fact
                // from the independent raw/usable/validated maxima.
                const measuredLabel = eventOnly ? null : measuredAge(bucket);
                return (
                  <li key={bucket.label} className="py-2">
                    <p className="font-medium">{bucket.label}{bucket.scope ? ` (${bucket.scope.replaceAll('_', ' ')})` : ''}:</p>
                    {eventOnly ? (
                      // A scheduled event date is calendar information: its date
                      // and timing are shown, but never an age or health status.
                      <>
                        <p className="text-[var(--text-secondary)]">Event timing: {eventTiming(bucket)}</p>
                        {bucket.last_data_date && (
                          <p className="text-[var(--text-secondary)]">Scheduled date <time dateTime={bucket.last_data_date}>{bucket.last_data_date}</time></p>
                        )}
                      </>
                    ) : (
                      <>
                        <p className="text-[var(--text-secondary)]">{STATUS_LABELS[bucket.status] ?? 'Unknown'} · <span>{describeBucket(bucket)}</span></p>
                        {settlement && measuredLabel && (
                          <p className="text-[var(--text-secondary)]">
                            Measured age <time dateTime={bucket.last_data_date ?? undefined}>{bucket.last_data_date}</time>: {measuredLabel}
                          </p>
                        )}
                      </>
                    )}
                    {bucket.fetched_at && <CrawlMaximum value={bucket.fetched_at} />}
                    {detail && <p className="text-[var(--text-secondary)]">{detail}</p>}
                  </li>
                );
              })}
            </ul>
          )}
          <div className="flex flex-wrap items-center justify-between gap-x-3">
            <Link href="/settings" className="inline-flex min-h-11 items-center font-medium underline underline-offset-2">View sources</Link>
            {canDismiss && !isLoading && (
              <button type="button" onClick={dismiss} className="min-h-11 rounded-md px-2 font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-hover)]" aria-label="Dismiss freshness warning for this session">
                Dismiss for this session
              </button>
            )}
          </div>
        </section>
      )}
    </div>
  );
}
