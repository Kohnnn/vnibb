'use client';
import { useMemo, useSyncExternalStore } from 'react';
import { EMPTY_VALUE } from '@/lib/units';

/**
 * Per-source freshness panel for Settings → Data Sources.
 *
 * Reads the public freshness payload from
 * `GET /api/v1/market/data-sources/freshness` and renders one row per
 * backend table with the observation each source is judged on, its age, a
 * legacy status pill, configured cadence, and expiring schedule evidence.
 *
 * Truth rules this panel must keep (issue #305):
 * - `next_sync` is configured cadence text, never a predicted execution. A
 *   real next run is shown only from durable scheduler rows.
 * - A stopped, stale or unknown scheduler says so instead of borrowing the
 *   cadence string; absent evidence is not health.
 * - Stored instants render in UTC and date-only observations stay ICT dates,
 *   so a session date is never promoted to an instant.
 * - A future-dated observation is invalid/unknown; a future corporate event
 *   has additive timing, never a new health status.
 * - Scheduler evidence expires in the open tab at its worker-lease deadline;
 *   a job-group trigger keeps its own instant and never promises a refresh.
 * - A corporate-action calendar date is not ingestion evidence; its storage
 *   write instant is reported separately, as activity only, never coverage.
 * - Refresh only re-reads this endpoint. It never triggers ingestion.
 *
 * Status presentation (brand §13): saved/loading/warning/failed are system
 * states, so every pill is neutral or blue and the word carries the meaning.
 * Red and green are reserved for financial direction and are never used here.
 */

import { CheckCircle2, AlertTriangle, AlertCircle, RefreshCw, HelpCircle } from 'lucide-react';

import { useDataSourcesFreshness } from '@/lib/queries';
import { getDataSourcesReceipt, type DataSourcesReceipt } from '@/lib/dataSourcesReceipt';
import { cn } from '@/lib/utils';
import type { DataSourceEntry, DataSourcesFreshnessResponse } from '@/lib/api';

const EMPTY_SOURCES: readonly DataSourceEntry[] = [];

function StatusPill({ status, scope }: { status: DataSourceEntry['status']; scope?: string }) {
  // Legacy vocabulary only. Event timing is rendered separately so an older
  // bundle that knows nothing about it still receives a known status.
  const map: Record<
    DataSourceEntry['status'],
    { label: string; className: string; Icon: typeof CheckCircle2 }
  > = {
    fresh: {
      label: 'Fresh',
      className: 'border-[var(--border-strong)] bg-[var(--bg-secondary)] text-[var(--text-primary)]',
      Icon: CheckCircle2,
    },
    stale: {
      label: 'Stale',
      className: 'border-[var(--color-state-border)] bg-[var(--color-state-bg)] text-[var(--color-warning)]',
      Icon: AlertTriangle,
    },
    critical: {
      label: 'Critical',
      className: 'border-[var(--color-accent-primary)] bg-[var(--color-state-bg)] text-[var(--color-info)]',
      Icon: AlertCircle,
    },
    unknown: {
      label: 'Unknown',
      className: 'border-[var(--border-default)] bg-[var(--bg-secondary)] text-[var(--text-muted)]',
      Icon: HelpCircle,
    },
  };
  const { label, className, Icon } = map[status] ?? map.unknown;
  // Storage writes are the source's own measurement; a scheduled event date
  // never carries a status pill at all, so it has no prefix here.
  const text = scope === 'sync_storage_timestamps' ? `Storage ${label.toLowerCase()}` : label;
  return (
    <span
      className={cn(
        'inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-[0.14em]',
        className,
      )}
    >
      <Icon size={11} />
      {text}
    </span>
  );
}

/**
 * Render an observation in its own recorded basis. A `YYYY-MM-DD` value is a
 * Vietnam session day; a wall-clock publication time is local ICT; a stored
 * write instant is UTC. Never reinterpret one basis as another, and never let
 * the browser timezone decide what a stored value meant.
 */
function formatObserved(
  iso: string | null | undefined,
  basis: 'ict_date' | 'ict_wall_clock' | 'utc_instant' | 'unknown' = 'unknown',
): string {
  if (!iso) return 'Unknown';
  if (!/^\d{4}-\d{2}-\d{2}/.test(iso)) return 'Unknown';
  const day = iso.slice(0, 10);
  const clock = iso.match(/^(\d{4}-\d{2}-\d{2})[T ](\d{2}):(\d{2})/);
  if (basis === 'unknown') {
    // A value with no recorded basis is rendered verbatim; never relabelled.
    return clock ? `${clock[1]} ${clock[2]}:${clock[3]} (basis unknown)` : `${day} (basis unknown)`;
  }
  if (/^\d{4}-\d{2}-\d{2}$/.test(iso) || basis === 'ict_date') return `${day} ICT date`;
  if (!clock) return `${day} ICT date`;
  if (basis === 'ict_wall_clock') return `${clock[1]} ${clock[2]}:${clock[3]} ICT`;
  // A known UTC instant is normalized here, not parsed as browser-local.
  const utc = /(Z|[+-]\d{2}:\d{2})$/.test(iso) ? iso : `${iso}Z`;
  const parsed = new Date(utc);
  if (Number.isNaN(parsed.getTime())) return `${day} ${clock[2]}:${clock[3]} UTC`;
  return `${parsed.toISOString().slice(0, 10)} ${parsed.toISOString().slice(11, 16)} UTC`;
}

/**
 * A legacy response omits `value_basis`. Infer the recorded basis from the
 * source's own known column metadata — never from the browser timezone.
 */
function observedBasis(src: DataSourceEntry): 'ict_date' | 'ict_wall_clock' | 'utc_instant' | 'unknown' {
  if (src.value_basis) return src.value_basis;
  if (src.key === 'market_news') return 'ict_wall_clock';
  if (['daily_prices', 'foreign_trading', 'rs_rating', 'screener_snapshot', 'company_events'].includes(src.key)) {
    return 'ict_date';
  }
  if (['company_news', 'financial_ratios', 'shareholders'].includes(src.key)) return 'utc_instant';
  return 'unknown';
}

/**
 * Scopes the API ages in market sessions. The older wire used these same
 * scopes for plain calendar days, so a missing `age_basis` is ambiguous.
 */
const SESSION_SCOPES: Record<string, true> = {
  daily_observations: true,
  raw_stored_rows: true,
  stored_snapshots: true,
};

/**
 * `age_basis` is the only authoritative unit of `age_days`. Without it a
 * session-capable scope stays unknown instead of being guessed; a known
 * wall-clock or storage source keeps plain day labels.
 */
function ageUnit(src: DataSourceEntry): 'sessions' | 'days' | 'unknown' {
  if (src.age_basis === 'market_sessions') return 'sessions';
  if (src.age_basis === 'calendar_days') return 'days';
  return src.scope && SESSION_SCOPES[src.scope] ? 'unknown' : 'days';
}

function formatAgeDays(src: DataSourceEntry): string {
  const age = src.age_days;
  if (age === null || age === undefined) return EMPTY_VALUE;
  const unit = ageUnit(src);
  if (unit === 'unknown') {
    return age < 1
      ? 'today or the current session (unit unknown)'
      : `${Math.floor(age)} old (unit unknown: market sessions or calendar days)`;
  }
  if (unit === 'sessions') {
    if (age < 1) return 'current session';
    if (age < 2) return '1 session ago';
    return `${Math.floor(age)} sessions ago`;
  }
  if (age < 1) return 'today';
  if (age < 2) return '1 day ago';
  return `${Math.floor(age)} days ago`;
}

const HEARTBEAT_SKEW_MS = 60_000;
const HEARTBEAT_WINDOW_MS = 90_000;

/**
 * Scheduler evidence, judged at the server's own response instant. Only a
 * parseable heartbeat inside the running-skew window attests a current worker:
 * a lone server expiry is just a bound, never proof that something ran, and a
 * future heartbeat is tolerated only for a running claim. `bound` is the
 * earliest worker-lease instant — heartbeat+90s or the server's own
 * `schedule_expires_at`, which bounds that heartbeat alone and never the
 * independently dated job-group trigger.
 */
interface WorkerEvidence {
  /** Response-relative heartbeat age in ms, or null when unusable/absent. */
  heartbeatAge: number | null;
  bound: number | null;
}

function workerEvidence(src: DataSourceEntry, responseTime: number): WorkerEvidence {
  const bounds: number[] = [];
  let heartbeatAge: number | null = null;
  if (src.worker_heartbeat_at) {
    const beat = Date.parse(src.worker_heartbeat_at);
    const running = src.schedule_status === 'running' || src.schedule_status === 'group_unobserved';
    const allowedSkew = running ? HEARTBEAT_SKEW_MS : 0;
    if (!Number.isNaN(beat) && beat <= responseTime + allowedSkew) {
      heartbeatAge = responseTime - beat;
      bounds.push(beat + HEARTBEAT_WINDOW_MS);
    }
  }
  if (src.schedule_expires_at) {
    const expires = Date.parse(src.schedule_expires_at);
    if (!Number.isNaN(expires)) bounds.push(expires);
  }
  return { heartbeatAge, bound: bounds.length > 0 ? Math.min(...bounds) : null };
}

/** A heartbeat that attests the worker right now: age inside -60s..+90s. */
function heartbeatAttested(age: number | null): boolean {
  return age !== null && age >= -HEARTBEAT_SKEW_MS && age <= HEARTBEAT_WINDOW_MS;
}

/**
 * Every instant at which this row's rendering actually changes. A worker claim
 * lapses at its heartbeat/expiry bound; a trigger named for an active running
 * group lapses when it comes due; a current stop lapses at stopped_at+90s
 * whatever the heartbeat has left. Instants that cannot change any line are not
 * scheduled, so the panel never wakes itself pointlessly.
 */
function evidenceDeadlines(src: DataSourceEntry, responseTime: number): number[] {
  const boundaries: number[] = [];
  const { heartbeatAge, bound } = workerEvidence(src, responseTime);
  if (bound !== null) boundaries.push(bound);
  // A trigger line is rendered only while an active running group is attested
  // and the worker bound is still open, so it can lapse only before that bound.
  const triggerAt = src.scheduled_next_run_at ? Date.parse(src.scheduled_next_run_at) : Number.NaN;
  if (!Number.isNaN(triggerAt) && src.source_eligibility === 'active'
      && src.schedule_status === 'running'
      && bound !== null && bound > responseTime
      && triggerAt > responseTime && triggerAt < bound) {
    boundaries.push(triggerAt);
  }
  // Only a stop that is current at response time has a transition to observe:
  // its own +90s cap, which stands independently of a fresher heartbeat.
  if (src.stopped_at) {
    const stop = Date.parse(src.stopped_at);
    // The same non-future heartbeat that makes a stop current decides whether
    // its own +90s cap is a real transition; a stop we cannot show as current
    // never had one.
    if (!Number.isNaN(stop) && heartbeatAge !== null && heartbeatAge >= 0
        && heartbeatAttested(heartbeatAge)
        && stop <= responseTime && stop + HEARTBEAT_WINDOW_MS > responseTime) {
      boundaries.push(stop + HEARTBEAT_WINDOW_MS);
    }
  }
  return boundaries;
}

/**
 * Configured cadence and scheduler evidence are separate lines. A cadence is
 * configuration; a next run is a job-group trigger, never a promise that this
 * source will be refreshed. Only a heartbeat inside the running-skew window,
 * judged at the server response instant, attests a current worker; a lone
 * server expiry bounds that claim but never creates it.
 */
function scheduleText(src: DataSourceEntry, responseTime: number, now: number): string[] {
  const status = src.schedule_status ?? 'unknown';
  const pending = src.source_eligibility === 'pending';
  const eligible = src.source_eligibility === 'active';
  const lines: string[] = [];
  if (pending) lines.push('Refresh by the scheduled job is not verified for this source');
  const { heartbeatAge, bound } = workerEvidence(src, responseTime);
  // A claimed present must be attested by a heartbeat inside the skew window
  // and must not outlive the earliest heartbeat/server-expiry bound.
  const attested = heartbeatAttested(heartbeatAge) && bound !== null && bound > now;
  // A recorded stop instant counts only if it was a real past instant when the
  // response was produced. A stop the server dated in the future stays invalid
  // as this tab's clock advances, and an unparseable or absent instant is no
  // evidence at all.
  const stopInstant = src.stopped_at ? Date.parse(src.stopped_at) : Number.NaN;
  const validStop = !Number.isNaN(stopInstant) && stopInstant <= responseTime;
  const datedStop = validStop
    ? `Last observed scheduler state: stopped (recorded ${formatObserved(src.stopped_at, 'utc_instant')}); current state unknown, next run unknown`
    : null;
  // A stop needs a parseable, non-future heartbeat to be current at all: the
  // running-skew tolerance is for a running worker, never for a stop claim. It
  // also lapses at stopped_at+90s whatever that heartbeat has left, so a stale
  // stop instant is never carried forward by fresher worker evidence.
  const nonFutureBeat = heartbeatAge !== null && heartbeatAge >= 0;
  const currentStop = validStop && nonFutureBeat && attested
    && stopInstant + HEARTBEAT_WINDOW_MS > now;
  const stoppedStatus = status === 'stopped' || status === 'last_observed_stopped';
  const running = status === 'running' || status === 'group_unobserved';
  if (stoppedStatus) {
    lines.push(currentStop ? 'Scheduler stopped; no next run'
      : datedStop ?? 'Scheduler state not verified; current state and next run unknown');
  } else if (running) {
    if (!attested) {
      // An expired or absent bound leaves the present unverified. A recorded
      // trigger alone never attests that the worker is up.
      lines.push(bound === null || !Number.isFinite(now)
        ? 'Scheduler evidence absent; current scheduler state unknown'
        : 'Scheduler evidence expired; current scheduler state unknown');
    } else if (eligible && status === 'running') {
      const triggerAt = src.scheduled_next_run_at ? Date.parse(src.scheduled_next_run_at) : Number.NaN;
      // A trigger that has come due while the worker is still attested leaves an
      // explicit "next trigger unknown" line rather than a stale instant or none.
      if (triggerAt > now && src.scheduled_next_run_at) {
        lines.push(`Next job-group trigger ${formatObserved(src.scheduled_next_run_at, 'utc_instant')} (not a source guarantee)`);
      } else {
        lines.push('Scheduler running; next job-group trigger unknown');
      }
    } else {
      // Worker state only. A `group_unobserved` worker exposes no trigger, and a
      // source without verified eligibility cannot promise a refresh.
      lines.push(status === 'group_unobserved'
        ? 'Worker heartbeat observed; job group not observed; no trigger is promised'
        : pending
          ? 'Worker heartbeat observed; source refresh not verified; no trigger is promised'
          : 'Worker heartbeat observed; source eligibility unknown; no trigger is promised');
    }
  } else if (status === 'stale') {
    lines.push('Worker heartbeat stale; next run unknown');
  } else {
    lines.push(datedStop ?? 'Scheduler state unknown; next run unknown');
  }
  // Configured cadence is configuration, never evidence, and stays its own line.
  if (src.next_sync) lines.push(`Configured cadence: ${src.next_sync}`);
  return lines.length > 0 ? lines : [EMPTY_VALUE];
}

function thresholds(src: DataSourceEntry): string | null {
  if (src.stale_after_days == null || src.critical_after_days == null) return null;
  // Thresholds are read in the same unit as the age itself; an ambiguous unit
  // is named as unknown rather than defaulted to sessions or days.
  const unit = ageUnit(src);
  const label = (value: number) => unit === 'sessions'
    ? `${value} session${value === 1 ? '' : 's'}`
    : unit === 'days' ? `${value}d` : `${value} (unit unknown)`;
  const [stale, critical] = [src.stale_after_days, src.critical_after_days].map(label);
  return `Stale ≥${stale} · critical ≥${critical}`;
}

function foreignEvidence(src: DataSourceEntry): string[] {
  if (src.key !== 'foreign_trading') return [];
  // All three maxima are the same trade_date column, so they share the
  // source's recorded basis; a session date must never print as an instant.
  const basis = observedBasis(src);
  const lines: string[] = [];
  // The older settings wire had no additive fields and its `last_updated` was
  // the non-null raw maximum. An explicit null on today's wire means unknown.
  const raw = 'raw_last_updated' in src ? src.raw_last_updated : src.last_updated;
  if ('usable_last_updated' in src && src.usable_last_updated) {
    lines.push(`Latest usable (non-null net volume or value) ${formatObserved(src.usable_last_updated, basis)}`);
  } else {
    lines.push('Latest usable unknown');
  }
  lines.push(raw ? `Latest raw ${formatObserved(raw, basis)}` : 'Latest raw unknown');
  const validated = 'validated_last_updated' in src ? src.validated_last_updated : null;
  lines.push(validated ? `Latest validated (completed settlement date) ${formatObserved(validated, basis)}` : 'Latest validated unknown');
  return lines;
}

/**
 * The observation the foreign row's age and status are measured on. On the
 * current wire that is the validated settlement date; the older wire measured
 * the raw maximum. `age_days` is null exactly when that date is absent, so the
 * measured date and the maxima list never disagree.
 */
function measuredObservation(src: DataSourceEntry): string | null {
  if (src.key === 'foreign_trading') {
    if ('validated_last_updated' in src) return src.validated_last_updated ?? null;
    return src.last_updated;
  }
  return src.last_updated;
}

/**
 * Names which observation this row's age and status are measured on. Only the
 * foreign source reports more than one candidate date, so only it needs the
 * disambiguation; every other row is measured on the single observation shown.
 */
function measureLabel(src: DataSourceEntry): string | null {
  if (src.key !== 'foreign_trading') return null;
  // The additive field's presence, not its value, identifies the new wire.
  return 'validated_last_updated' in src
    ? 'validated settlement date (status and age use this, not the raw maximum)'
    : 'raw maximum (older wire; no validated date was reported)';
}

function reasonText(src: DataSourceEntry): string | null {
  switch (src.reason) {
    case 'future_observation':
      return 'Future-dated observation; sync health unknown';
    case 'future_event_date':
      return 'Scheduled future event; this date does not measure sync health';
    case 'current_event_date':
      return 'Event scheduled today; this date does not measure sync health';
    case 'event_date_only':
      return 'Past event date; this date does not measure sync health';
    case 'awaiting_settlement_validation':
    case 'latest_sync_unsettled':
      // Names what the evidence did not validate. Whether a settlement receipt
      // exists is not implied either way, so the older stronger wording is not
      // repeated here (it could contradict the payload).
      return src.validated_last_updated
        ? 'Newer raw rows were not validated by the evidence examined; no continuity is implied.'
        : 'No validated observation date was found in the evidence examined; no continuity is implied.';
    case 'observation_unavailable':
      return 'Observation unavailable; health unknown';
    default:
      return null;
  }
}

function eventTimingText(src: DataSourceEntry): string | null {
  // A delivered timing is classified; an event-dated row without one is
  // explicitly unknown rather than assumed past.
  if (src.event_timing === 'upcoming') return 'Upcoming scheduled event';
  if (src.event_timing === 'current') return 'Scheduled today';
  if (src.event_timing === 'past') return 'Past scheduled event';
  // Event-dated rows are identified by scope, recorded basis or event reason;
  // ordinary observation sources never get a timing line.
  return isEventDated(src) ? 'Event timing unknown' : null;
}

/**
 * A corporate-action calendar date is not ingestion evidence. Its row shows
 * the date and its timing but never an age or a health status, so a legacy
 * status pill cannot contradict the same row's unknown timing.
 */
function isEventDated(src: DataSourceEntry): boolean {
  return src.event_timing === 'upcoming'
    || src.event_timing === 'current'
    || src.event_timing === 'past'
    || src.event_timing === 'unknown'
    || src.key === 'company_events'
    || src.scope === 'scheduled_events'
    || src.timestamp_basis === 'event_date'
    || src.reason === 'future_event_date'
    || src.reason === 'current_event_date'
    || src.reason === 'event_date_only';
}

// Subtract time already covered by the evidence timestamp, without comparing
// server and browser wall clocks. Older payloads conservatively charge all wait.
function evidenceClock(
  deadlines: readonly number[], responseTime: number,
  receipt?: DataSourcesReceipt, evidenceReadMs?: number,
) {
  let listeners: (() => void)[] = [];
  let timer: number | undefined;
  const anchor = Number.isFinite(responseTime) ? receipt : undefined;
  const list = [...new Set(deadlines)].sort((a, b) => a - b);
  const alreadyCounted = typeof evidenceReadMs === 'number'
    && Number.isSafeInteger(evidenceReadMs) && evidenceReadMs >= 0 ? evidenceReadMs : 0;
  const currentTime = () => anchor
    ? responseTime + Math.max(0,
        Math.max(Date.now() - anchor.wallTime, performance.now() - anchor.monotonicTime) - alreadyCounted,
      )
    : Infinity;
  let crossed = anchor ? responseTime : Infinity;

  const read = () => {
    const current = currentTime();
    for (const deadline of list) {
      if (deadline > current) break;
      if (deadline > crossed) crossed = deadline;
    }
    return crossed;
  };
  const arm = () => {
    if (timer !== undefined) return;
    const next = list.find((deadline) => deadline > read());
    if (next === undefined) return;
    const delay = Math.max(0, next - currentTime());
    timer = window.setTimeout(() => {
      timer = undefined;
      read();
      for (const listener of listeners) listener();
      arm();
    }, Math.min(delay, 2_147_483_647));
  };
  const subscribe = (listener: () => void) => {
    listeners = [...listeners, listener];
    arm();
    return () => {
      listeners = listeners.filter((candidate) => candidate !== listener);
      if (listeners.length === 0 && timer !== undefined) {
        window.clearTimeout(timer);
        timer = undefined;
      }
    };
  };
  return { subscribe, getSnapshot: read, getServerSnapshot: () => Infinity };
}

// React Query retains the response object for cache hits and identical reads.
// Keep its first clock and crossed deadlines even if the panel remounts.
const evidenceClocks = new WeakMap<DataSourcesFreshnessResponse, ReturnType<typeof evidenceClock>>();

function useEvidenceWakeup(data: DataSourcesFreshnessResponse | undefined, responseTime: number): number {
  const clock = useMemo(() => {
    if (!data) return evidenceClock([], responseTime);
    const existing = evidenceClocks.get(data);
    if (existing) return existing;
    const deadlines = data.sources.flatMap((src) => evidenceDeadlines(src, responseTime));
    const created = evidenceClock(deadlines, responseTime, getDataSourcesReceipt(data), data.evidence_read_ms);
    evidenceClocks.set(data, created);
    return created;
  }, [data, responseTime]);
  return useSyncExternalStore(clock.subscribe, clock.getSnapshot, clock.getServerSnapshot);
}

export function DataSourcesHealthPanel() {
  const { data, isLoading, error, refetch, isFetching } = useDataSourcesFreshness();
  const sources = data?.sources ?? EMPTY_SOURCES;
  // Only the server's own response instant dates heartbeat evidence and stops.
  // Without it there is no reference clock, so nothing can be labelled current.
  const respondedAt = data ? Date.parse(data.timestamp) : Number.NaN;
  const responseTime = Number.isNaN(respondedAt) ? Number.NEGATIVE_INFINITY : respondedAt;
  const now = useEvidenceWakeup(data, responseTime);

  return (
    <div className="@container rounded-md border border-[var(--border-default)] bg-[var(--bg-secondary)] px-4 py-3">
      <div className="flex items-center justify-between gap-3">
        <div>
          <div className="text-sm font-bold text-[var(--text-primary)]">
            Pipeline Health
          </div>
          <div className="mt-0.5 text-[11px] text-[var(--text-muted)]">
            Latest observation per scope: session dates, stored update times and scheduled
            event dates. Sampled dataset maxima — a single recent row does not certify the
            universe. Scheduler evidence reflects durable worker heartbeats only. Polls every
            10 min; refresh re-reads this view and never starts ingestion.
          </div>
        </div>
        <button
          type="button"
          onClick={() => refetch()}
          disabled={isFetching}
          className="inline-flex shrink-0 items-center gap-1 rounded-md border border-[var(--border-default)] px-2 py-1 text-[10px] font-semibold uppercase tracking-[0.16em] text-[var(--text-secondary)] hover:text-[var(--text-primary)] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--focus-ring-color)] disabled:cursor-not-allowed disabled:opacity-60"
          title="Refresh per-source freshness"
        >
          <RefreshCw aria-hidden="true" size={11} className={cn(isFetching ? 'motion-safe:animate-spin' : '')} />
          Refresh
        </button>
      </div>

      {isLoading ? (
        <div className="mt-3 text-xs text-[var(--text-muted)]">Loading freshness data…</div>
      ) : error ? (
        <div className="mt-3 rounded-md border border-[var(--color-state-border)] bg-[var(--color-state-bg)] px-3 py-2 text-xs text-[var(--color-info)]">
          Could not load freshness: {(error as Error).message}
        </div>
      ) : !data ? null : (
        <div className="mt-3 overflow-hidden rounded border border-[var(--border-default)]">
          <table role="table" className="w-full border-collapse text-xs [overflow-wrap:anywhere] @max-[36rem]:block">
            <thead className="bg-[var(--bg-primary)] text-[10px] uppercase tracking-[0.14em] text-[var(--text-muted)] @max-[36rem]:sr-only">
              <tr>
                <th className="px-3 py-2 text-left font-semibold">Source</th>
                <th className="px-3 py-2 text-left font-semibold">As-of / basis</th>
                <th className="px-3 py-2 text-left font-semibold">Fetched / crawled</th>
                <th className="px-3 py-2 text-left font-semibold">Basis age</th>
                <th className="px-3 py-2 text-left font-semibold">Status</th>
                <th className="px-3 py-2 text-left font-semibold">Schedule evidence</th>
              </tr>
            </thead>
            <tbody role="rowgroup" className="divide-y divide-[var(--border-default)] bg-[var(--bg-primary)]/40 @max-[36rem]:block">
              {sources.map((src) => {
                const reason = reasonText(src);
                const limit = thresholds(src);
                const schedule = scheduleText(src, responseTime, now);
                // Use the same status-specific heartbeat window as the scheduler line.
                const { heartbeatAge, bound } = workerEvidence(src, responseTime);
                const attested = heartbeatAttested(heartbeatAge) && bound !== null && bound > now;
                const eventTiming = eventTimingText(src);
                const eventDated = isEventDated(src);
                const foreign = foreignEvidence(src);
                const measuredLabel = measureLabel(src);
                const crawled = src.crawler_last_seen ?? src.fetched_at ?? null;
                // Corporate-action storage is a separate clock from the event
                // calendar: a write proves storage activity, never a sync or
                // coverage, and an absent instant stays named unknown rather
                // than being inferred from the scheduled date.
                const eventStorageWritten = src.key === 'company_events'
                  ? src.event_storage_last_written_at ?? null
                  : undefined;
                // The older news wire carried the same two maxima without the
                // additive scope, so the label follows the source itself.
                const datasetMaxima = src.publication_scope === 'dataset_maxima'
                  || src.publication_scope == null && (src.key === 'market_news' || src.key === 'company_news');
                return (
                  <tr key={src.key} role="row" className="@max-[36rem]:grid @max-[36rem]:grid-cols-2">
                    <td role="cell" className="px-3 py-2 align-top @max-[36rem]:col-span-2">
                      <div className="font-semibold text-[var(--text-primary)]">{src.label}</div>
                      <div className="mt-0.5 text-[10px] leading-4 text-[var(--text-muted)]">
                        {src.description}
                      </div>
                      {src.scope && <div className="mt-0.5 text-[10px] text-[var(--text-muted)]">Scope: {src.scope.replaceAll('_', ' ')}</div>}
                      {datasetMaxima && (
                        <div className="mt-0.5 text-[10px] text-[var(--text-muted)]">Publication and crawl times are dataset-wide maxima</div>
                      )}
                      {eventTiming && <div className="mt-0.5 text-[10px] text-[var(--text-muted)]">{eventTiming}</div>}
                      {reason && <div className="mt-0.5 text-[10px] leading-4 text-[var(--text-secondary)]">{reason}</div>}
                    </td>
                    <td role="cell" className="px-3 py-2 align-top font-mono text-[var(--text-secondary)]">
                      <span aria-hidden="true" className="mb-1 hidden font-sans font-semibold @max-[36rem]:block">As-of / basis</span>
                      <span className="block">{formatObserved(measuredObservation(src), observedBasis(src))}</span>
                      <div className="mt-1 text-[10px] text-[var(--text-muted)]">
                        {src.timestamp_basis ?? 'Timestamp basis unknown'}
                        {/* A scheduled event date measures nothing, so it names no measured basis. */}
                        {!eventDated && measuredLabel && <span className="block">Measured: {measuredLabel}</span>}
                      </div>
                      {foreign.map((line) => (
                        <div key={line} className="mt-1 text-[10px] text-[var(--text-muted)]">{line}</div>
                      ))}
                    </td>
                    <td role="cell" className="px-3 py-2 align-top font-mono text-[var(--text-secondary)]">
                      <span aria-hidden="true" className="mb-1 hidden font-sans font-semibold @max-[36rem]:block">Fetched / crawled</span>
                      {formatObserved(crawled, 'utc_instant')}
                      {eventStorageWritten !== undefined && (
                        <div className="mt-1 text-[10px] text-[var(--text-muted)]">
                          {eventStorageWritten
                            ? `Latest storage write ${formatObserved(eventStorageWritten, 'utc_instant')}`
                            : 'Latest storage write unknown'}
                        </div>
                      )}
                    </td>
                    <td role="cell" className="px-3 py-2 align-top text-[var(--text-secondary)]">
                      <span aria-hidden="true" className="mb-1 hidden font-semibold @max-[36rem]:block">Basis age</span>
                      {eventDated ? EMPTY_VALUE : formatAgeDays(src)}
                    </td>
                    <td role="cell" className="px-3 py-2 align-top">
                      <span aria-hidden="true" className="mb-1 hidden font-semibold @max-[36rem]:block">Status</span>
                      {eventDated ? (
                        // A scheduled event date is calendar information, not a
                        // sync measurement: no age, threshold, or health pill.
                        <span className="text-[10px] text-[var(--text-muted)]">Not a sync measurement</span>
                      ) : (
                        <>
                          <StatusPill status={src.status} scope={src.scope} />
                          {limit && <div className="mt-1 text-[10px] text-[var(--text-muted)]">{limit}</div>}
                        </>
                      )}
                    </td>
                    <td role="cell" className="px-3 py-2 align-top text-[10px] leading-4 text-[var(--text-muted)] @max-[36rem]:col-span-2">
                      <span aria-hidden="true" className="mb-1 hidden text-xs font-semibold text-[var(--text-secondary)] @max-[36rem]:block">Schedule evidence</span>
                      {schedule.map((line) => (
                        <div key={line}>{line}</div>
                      ))}
                      {src.worker_heartbeat_at && (
                        <div className="mt-1">
                          {attested ? 'Worker heartbeat' : 'Last observed worker heartbeat'}{' '}
                          {formatObserved(src.worker_heartbeat_at, 'utc_instant')}
                        </div>
                      )}
                      {src.last_job_outcome_at && attested && (
                        <div>Last job outcome ({src.last_job_outcome ?? 'unknown'}) {formatObserved(src.last_job_outcome_at, 'utc_instant')}</div>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

export default DataSourcesHealthPanel;
