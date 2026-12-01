import { fireEvent, render, screen, within } from '@testing-library/react';

import { DashboardHealth } from './DashboardHealth';
import { probeBackendReadiness } from '@/lib/backendHealth';
import { useMarketFreshness } from '@/lib/queries';
import type { UseQueryResult } from '@tanstack/react-query';
import type { FreshnessBucket, FreshnessResponse } from '@/lib/api';

jest.mock('@/lib/backendHealth', () => ({ probeBackendReadiness: jest.fn() }));
jest.mock('@/lib/queries', () => ({ useMarketFreshness: jest.fn() }));

const LOCAL_SYNC = { enabled: false, status: 'idle', loadPaused: false } as const;
const mockProbe = jest.mocked(probeBackendReadiness);
const mockFreshness = jest.mocked(useMarketFreshness);

/** The wire's event-only markers: timing, event reasons, event scopes/columns. */
function isEventBucket(bucket: Partial<FreshnessBucket>) {
  return bucket.event_timing != null
    || bucket.reason === 'future_event_date'
    || bucket.reason === 'current_event_date'
    || bucket.reason === 'event_date_only'
    || bucket.scope === 'scheduled_events'
    || bucket.timestamp_basis === 'event_date';
}

function setBuckets(buckets: Partial<FreshnessBucket>[], overall?: 'fresh' | 'stale' | 'critical') {
  const full = buckets.map((bucket) => ({
    label: 'Bucket',
    last_data_date: null,
    age_days: null,
    status: 'fresh' as const,
    detail: null,
    ...bucket,
  }));
  mockFreshness.mockReturnValue({
    data: {
      timestamp: '2026-11-25T03:00:00Z',
      // Event timing is not a health signal, so it never decides `overall`.
      overall: overall ?? (() => {
        const measured = full.filter((b) => !isEventBucket(b));
        return measured.some((b) => b.status === 'critical') ? 'critical'
          : measured.every((b) => b.status === 'fresh') ? 'fresh' : 'stale';
      })(),
      buckets: full,
    },
    isLoading: false,
    isError: false,
  } as UseQueryResult<FreshnessResponse, Error>);
}

function openDetails() {
  fireEvent.click(screen.getByRole('button', { name: /^Workspace health:/ }));
  return screen.getByRole('region', { name: 'Workspace health details' });
}

beforeEach(() => {
  sessionStorage.clear();
  mockProbe.mockReset();
  mockProbe.mockImplementation(() => new Promise(() => {}));
});

it('qualifies a future observation instead of reporting it fresh', () => {
  setBuckets([
    {
      label: 'Prices', status: 'unknown', age_days: null, last_data_date: null,
      reason: 'future_observation',
      detail: 'Future-dated observation; sync health unknown.',
    },
  ]);

  render(<DashboardHealth backendSync={LOCAL_SYNC} />);
  const details = openDetails();

  expect(within(details).getByText(/latest observation is future-dated; sync health unknown/)).toBeInTheDocument();
  expect(within(details).getByText(/Future-dated observation; sync health unknown\./)).toBeInTheDocument();
  expect(within(details).getByText((_, node) => node?.tagName === 'P' && (node.textContent ?? '').startsWith('Unknown · '))).toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Workspace health: Delayed' })).toBeInTheDocument();
});

it('never treats an upcoming corporate event as a freshness warning', () => {
  setBuckets([
    { label: 'Daily prices', status: 'fresh', age_days: 0, last_data_date: '2026-11-25' },
    {
      label: 'Corporate actions',
      status: 'unknown',
      age_days: null,
      last_data_date: '2027-02-23',
      reason: 'future_event_date',
      event_timing: 'upcoming',
      scope: 'scheduled_events',
      detail: 'Event date only; this date does not measure sync health.',
    },
  ]);

  render(<DashboardHealth backendSync={LOCAL_SYNC} />);

  expect(screen.getByRole('button', { name: 'Workspace health: Fresh' })).toBeInTheDocument();
  expect(screen.getByRole('status')).toHaveTextContent(/all tracked data sources with sync measurements report fresh data/i);
  const details = openDetails();
  // Scope every assertion to the event bucket's own listitem: the sibling
  // fresh prices bucket legitimately carries a day-old age.
  const events = within(within(details).getByText('Corporate actions (scheduled events):').closest('li')!);
  expect(events.getByText('Event timing: upcoming scheduled event')).toBeInTheDocument();
  expect(events.getByText('2027-02-23')).toBeInTheDocument();
  expect(events.queryByText(/day|session/i)).not.toBeInTheDocument();
  expect(events.queryByText(/^Unknown · /)).not.toBeInTheDocument();
  expect(events.getByText(/this date does not measure sync health/)).toBeInTheDocument();
});

it('keeps an explicit unknown event timing unknown instead of inferring a past event', () => {
  setBuckets([
    { label: 'Daily prices', status: 'fresh', age_days: 0, last_data_date: '2026-11-25' },
    {
      // Event-only by scope and column, but the wire classified no timing and
      // sent no `event_timing` field at all.
      label: 'Corporate actions', status: 'unknown', age_days: null,
      last_data_date: '2027-02-23', scope: 'scheduled_events',
      timestamp_basis: 'event_date', detail: null,
    },
  ]);

  render(<DashboardHealth backendSync={LOCAL_SYNC} />);

  expect(screen.getByRole('button', { name: 'Workspace health: Fresh' })).toBeInTheDocument();
  const details = openDetails();
  const events = within(within(details).getByText('Corporate actions (scheduled events):').closest('li')!);
  // Unknown timing is stated, never silently rendered as a past event.
  expect(events.getByText('Event timing: scheduled event date; timing unknown')).toBeInTheDocument();
  expect(events.queryByText(/past scheduled event/)).not.toBeInTheDocument();
  expect(events.queryByText(/upcoming scheduled event/)).not.toBeInTheDocument();
  expect(events.getByText('2027-02-23')).toBeInTheDocument();
  expect(events.queryByText(/day|session/i)).not.toBeInTheDocument();
});

it('keeps a wire-classified unknown event timing distinct from past', () => {
  setBuckets([
    { label: 'Daily prices', status: 'fresh', age_days: 0, last_data_date: '2026-11-25' },
    {
      label: 'Corporate actions', status: 'unknown', age_days: null,
      last_data_date: null, event_timing: 'unknown', scope: 'scheduled_events',
      reason: 'observation_unavailable',
      detail: 'Event calendar probe unavailable.',
    },
  ]);

  render(<DashboardHealth backendSync={LOCAL_SYNC} />);

  const details = openDetails();
  const events = within(within(details).getByText('Corporate actions (scheduled events):').closest('li')!);
  expect(events.getByText('Event timing: scheduled event date; timing unknown')).toBeInTheDocument();
  expect(events.queryByText(/past scheduled event|upcoming scheduled event/)).not.toBeInTheDocument();
  // A date-less event bucket never invents a scheduled date.
  expect(events.queryByText(/Scheduled date/)).not.toBeInTheDocument();
});

it('does not render overall Fresh when only event-only buckets were reported', () => {
  setBuckets([
    {
      label: 'Corporate actions', status: 'unknown', age_days: null,
      last_data_date: '2027-02-23', reason: 'future_event_date',
      event_timing: 'upcoming', scope: 'scheduled_events',
      detail: 'Event date only; this date does not measure sync health.',
    },
  ], 'fresh');

  render(<DashboardHealth backendSync={LOCAL_SYNC} />);

  // Zero measured buckets is not evidence of freshness.
  expect(screen.getByRole('button', { name: 'Workspace health: Unmeasured' })).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Workspace health: Fresh' })).not.toBeInTheDocument();
  expect(screen.getByRole('status')).toHaveTextContent(/only scheduled-event records were reported/i);
  expect(screen.getByRole('status')).not.toHaveTextContent(/report fresh data/i);
  openDetails();
  // An event-only report is not a dismissible freshness warning.
  expect(screen.queryByRole('button', { name: 'Dismiss freshness warning for this session' })).not.toBeInTheDocument();
});

it.each([['stale', 'Unmeasured'], ['critical', 'Unavailable']] as const)(
  'shows %s on a date-less event report as %s, never as measured sync health',
  (overall, label) => {
    setBuckets([{
      label: 'Corporate actions', status: 'unknown', event_timing: 'unknown',
      last_data_date: null, scope: 'scheduled_events',
    }], overall);

    render(<DashboardHealth backendSync={LOCAL_SYNC} />);

    expect(screen.getByRole('button', { name: `Workspace health: ${label}` })).toBeInTheDocument();
    const message = label === 'Unmeasured' ? /only scheduled-event records were reported/i : /freshness status unavailable/i;
    expect(screen.getByRole('status')).toHaveTextContent(message);
    openDetails();
    expect(screen.queryByRole('button', { name: 'Dismiss freshness warning for this session' })).not.toBeInTheDocument();
  },
);

it('does not let an event-influenced aggregate override fresh measured evidence', () => {
  setBuckets([
    { label: 'Daily prices', status: 'fresh', age_days: 0, last_data_date: '2026-11-25' },
    {
      label: 'Corporate actions', status: 'unknown', age_days: null,
      last_data_date: '2027-02-23', reason: 'future_event_date',
      event_timing: 'upcoming', scope: 'scheduled_events',
    },
  ], 'stale');

  render(<DashboardHealth backendSync={LOCAL_SYNC} />);

  expect(screen.getByRole('button', { name: 'Workspace health: Fresh' })).toBeInTheDocument();
  expect(screen.getByRole('status')).toHaveTextContent(/all tracked data sources with sync measurements report fresh data/i);
});

it('keeps a contradictory aggregate on a measured-only wire', () => {
  setBuckets(
    [{ label: 'Daily prices', status: 'fresh', age_days: 0, last_data_date: '2026-11-25' }],
    'stale',
  );

  render(<DashboardHealth backendSync={LOCAL_SYNC} />);

  // No event-only bucket exists, so the aggregate keeps its existing weight.
  expect(screen.getByRole('button', { name: 'Workspace health: Unavailable' })).toBeInTheDocument();
  expect(screen.getByRole('status')).toHaveTextContent(/freshness status unavailable/i);
});

it('does not let a down-ranked aggregate hide critical measured evidence', () => {
  setBuckets([
    { label: 'Daily prices', status: 'critical', age_days: 12, last_data_date: '2026-11-09' },
    { label: 'Corporate actions', status: 'unknown', scope: 'scheduled_events' },
  ], 'stale');

  render(<DashboardHealth backendSync={LOCAL_SYNC} />);

  expect(screen.getByRole('button', { name: 'Workspace health: Unavailable' })).toBeInTheDocument();
  const prices = within(openDetails()).getByText('Daily prices:').closest('li')!;
  expect(prices).toHaveTextContent('Degraded');
  expect(screen.queryByRole('button', { name: 'Dismiss freshness warning for this session' })).not.toBeInTheDocument();
});

it.each([['critical', 'unknown'], ['stale', 'fresh']] as const)(
  'keeps unexplained %s health visible beside fresh measurements and a %s event',
  (overall, eventStatus) => {
    setBuckets([
      { label: 'Daily prices', status: 'fresh', age_days: 0, last_data_date: '2026-11-25' },
      {
        label: 'Corporate actions', status: eventStatus, age_days: null,
        last_data_date: '2027-02-23', scope: 'scheduled_events',
        timestamp_basis: 'event_date',
      },
    ], overall);

    render(<DashboardHealth backendSync={LOCAL_SYNC} />);

    // Unknown explains stale, not critical; fresh does not explain either.
    expect(screen.getByRole('button', { name: 'Workspace health: Unavailable' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Workspace health: Fresh' })).not.toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent(/freshness status unavailable/i);
    expect(screen.getByRole('status')).not.toHaveTextContent(/report fresh data/i);
    openDetails();
    expect(screen.queryByRole('button', { name: 'Dismiss freshness warning for this session' })).not.toBeInTheDocument();
  },
);

it('keeps an unexplained escalation visible after a measured warning dismissal', () => {
  sessionStorage.setItem(
    'vnibb-freshness-banner-dismissed-hash',
    'stale|Daily prices:stale:none',
  );
  setBuckets([
    { label: 'Daily prices', status: 'stale', age_days: 2, last_data_date: '2026-11-23' },
    {
      label: 'Corporate actions', status: 'unknown', age_days: null,
      last_data_date: '2027-02-23', reason: 'future_event_date',
      event_timing: 'upcoming', scope: 'scheduled_events',
    },
  ], 'critical');

  render(<DashboardHealth backendSync={LOCAL_SYNC} />);

  // The recorded dismissal described the measured warning alone; it must never
  // hide the aggregate escalation the measured buckets do not explain.
  expect(screen.queryByRole('button', { name: 'Workspace health: Dismissed' })).not.toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Workspace health: Unavailable' })).toBeInTheDocument();
  expect(screen.getByRole('status')).toHaveTextContent(/freshness status unavailable/i);
});

it('keeps an unexplained escalation after dismissing only the measured warning', () => {
  setBuckets([{ label: 'Daily prices', status: 'stale', age_days: 2, last_data_date: '2026-11-23' }]);
  const { unmount } = render(<DashboardHealth backendSync={LOCAL_SYNC} />);
  fireEvent.click(within(openDetails()).getByRole('button', { name: 'Dismiss freshness warning for this session' }));
  expect(screen.getByRole('button', { name: 'Workspace health: Dismissed' })).toBeInTheDocument();
  unmount();

  // The same measured stale bucket, now contradicted by a wire critical: the
  // stored dismissal identity cannot cover the escalation.
  setBuckets(
    [{ label: 'Daily prices', status: 'stale', age_days: 2, last_data_date: '2026-11-23' }],
    'critical',
  );
  render(<DashboardHealth backendSync={LOCAL_SYNC} />);
  expect(screen.getByRole('button', { name: 'Workspace health: Unavailable' })).toBeInTheDocument();
  expect(screen.getByRole('status')).toHaveTextContent(/freshness status unavailable/i);
});

it('keeps an unexplained aggregate between dismissal identities while event influence stays out', () => {
  setBuckets(
    [{ label: 'Daily prices', status: 'stale', age_days: 2, last_data_date: '2026-11-23' }],
    'stale',
  );
  const { unmount } = render(<DashboardHealth backendSync={LOCAL_SYNC} />);
  fireEvent.click(within(openDetails()).getByRole('button', { name: 'Dismiss freshness warning for this session' }));
  unmount();

  // An explained event uplift keeps the identity the dismissal recorded.
  setBuckets([
    { label: 'Daily prices', status: 'stale', age_days: 2, last_data_date: '2026-11-23' },
    {
      label: 'Corporate actions', status: 'unknown', age_days: null,
      last_data_date: '2027-02-23', event_timing: 'unknown', scope: 'scheduled_events',
    },
  ], 'stale');
  const { unmount: unmountExplained } = render(<DashboardHealth backendSync={LOCAL_SYNC} />);
  expect(screen.getByRole('button', { name: 'Workspace health: Dismissed' })).toBeInTheDocument();
  unmountExplained();

  // The same buckets with a wire critical are a different identity.
  setBuckets([
    { label: 'Daily prices', status: 'stale', age_days: 2, last_data_date: '2026-11-23' },
    {
      label: 'Corporate actions', status: 'unknown', age_days: null,
      last_data_date: '2027-02-23', event_timing: 'unknown', scope: 'scheduled_events',
    },
  ], 'critical');
  render(<DashboardHealth backendSync={LOCAL_SYNC} />);
  expect(screen.queryByRole('button', { name: 'Workspace health: Dismissed' })).not.toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Workspace health: Unavailable' })).toBeInTheDocument();
});

it('discounts an event-caused stale aggregate only down to fresh measurements', () => {
  setBuckets([
    { label: 'Daily prices', status: 'fresh', age_days: 0, last_data_date: '2026-11-25' },
    {
      label: 'Corporate actions', status: 'stale', age_days: null,
      last_data_date: '2026-11-20', scope: 'scheduled_events',
      timestamp_basis: 'event_date',
    },
  ], 'stale');

  render(<DashboardHealth backendSync={LOCAL_SYNC} />);

  // An event bucket can only lift fresh measurements to stale, so exactly that
  // uplift is discounted and no warning or age is invented for the event.
  expect(screen.getByRole('button', { name: 'Workspace health: Fresh' })).toBeInTheDocument();
  expect(screen.getByRole('status')).toHaveTextContent(/all tracked data sources with sync measurements report fresh data/i);
});

it('never counts an event-only bucket toward the dismissal identity', () => {
  setBuckets([{ label: 'Daily prices', status: 'stale', age_days: 2, last_data_date: '2026-11-23' }]);
  const { unmount } = render(<DashboardHealth backendSync={LOCAL_SYNC} />);
  const details = openDetails();
  fireEvent.click(within(details).getByRole('button', { name: 'Dismiss freshness warning for this session' }));
  expect(screen.getByRole('button', { name: 'Workspace health: Dismissed' })).toBeInTheDocument();
  unmount();

  // Re-mount with the same measured warning plus an unrelated event bucket: the
  // event adds neither a warning nor a change in dismissal identity.
  setBuckets([
    { label: 'Daily prices', status: 'stale', age_days: 2, last_data_date: '2026-11-23' },
    {
      label: 'Corporate actions', status: 'unknown', age_days: null,
      last_data_date: '2027-02-23', reason: 'future_event_date',
      event_timing: 'upcoming', scope: 'scheduled_events',
    },
  ]);
  render(<DashboardHealth backendSync={LOCAL_SYNC} />);
  expect(screen.getByRole('button', { name: 'Workspace health: Dismissed' })).toBeInTheDocument();
  expect(screen.getByRole('status')).toHaveTextContent(/warning dismissed for this session/i);
});

it('labels independent crawl time as a dataset maximum and names usable foreign dates', () => {
  setBuckets([
    {
      label: 'Market news', status: 'critical', age_days: 17,
      last_data_date: '2026-09-21', fetched_at: '2026-10-08T03:00:00Z',
      timestamp_basis: 'published_date', scope: 'published_articles',
    },
    {
      label: 'Foreign trading', status: 'stale', age_days: 3, age_basis: 'market_sessions',
      last_data_date: '2026-09-20',
      // Current wire: `raw_last_data_date` is the usable alias every older
      // bundle reads; the unrestricted maximum is additive.
      raw_last_data_date: '2026-11-20', latest_raw_data_date: '2026-11-24',
      usable_last_data_date: '2026-11-20', settled_last_data_date: '2026-09-20',
      reason: 'latest_sync_unsettled', scope: 'validated_trade_dates',
    },
  ]);

  render(<DashboardHealth backendSync={LOCAL_SYNC} />);
  const details = openDetails();

  expect(within(details).getByText(/Dataset crawl maximum \(UTC\)/)).toBeInTheDocument();
  expect(within(details).getByText(
    'latest raw 2026-11-24 · latest validated 2026-09-20 · latest usable 2026-11-20',
  )).toBeInTheDocument();
  // The settlement line names what the evidence did not validate rather than
  // repeating an older claim about a settlement receipt.
  expect(within(details).getByText(
    'Newer raw rows were not validated by the evidence examined; no continuity is implied.',
  )).toBeInTheDocument();
  // The maximum is the crawl instant itself, normalized to UTC — never
  // browser-local. Scope to the news row: the foreign row carries its own
  // measured-age date as a separate time element.
  const news = within(details).getByText('Market news (published articles):').closest('li')!;
  const maxima = Array.from(news.querySelectorAll('time'));
  expect(maxima).toHaveLength(1);
  expect(maxima[0]).toHaveAttribute('dateTime', '2026-10-08T03:00:00Z');
  expect(maxima[0]).toHaveTextContent('2026-10-08 03:00');
  // The validated foreign receipt's own age is shown separately from maxima.
  const foreign = within(within(details).getByText('Foreign trading (validated trade dates):').closest('li')!);
  expect(foreign.getByText((_, node) => node?.tagName === 'P'
    && (node.textContent ?? '').trim().startsWith('Measured age 2026-09-20: 3 sessions old'))).toBeInTheDocument();
  // Independent maxima are never described as continuous coverage.
  expect(within(details).queryByText(/current through|validated through/)).not.toBeInTheDocument();
});

it('shows an unvalidated raw date even when no usable date or age is known', () => {
  setBuckets([{
    label: 'Foreign trading', status: 'unknown', scope: 'validated_trade_dates',
    raw_ahead_of_validation: true, latest_raw_data_date: '2026-11-24',
    raw_last_data_date: null, usable_last_data_date: null, settled_last_data_date: null,
  }]);

  render(<DashboardHealth backendSync={LOCAL_SYNC} />);
  const details = within(openDetails());
  expect(details.getByText('latest raw 2026-11-24 · latest validated unknown · latest usable unknown')).toBeInTheDocument();
  expect(details.getByText('No validated observation date was found in the evidence examined; no continuity is implied.')).toBeInTheDocument();
  expect(details.queryByText(/Measured age|current through|validated through/)).not.toBeInTheDocument();
});

// Jest runs under TZ=America/New_York. 02:30 on 2027-03-14 falls inside that zone's
// spring-forward gap, so a local-wall-time parse resolves it to 03:30 EDT — 07:30Z —
// and would render "2027-03-14 07:30". The API means UTC: 02:30Z.
it('reads a zone-less crawl maximum as UTC across a DST boundary', () => {
  setBuckets([
    { label: 'Prices', status: 'fresh', age_days: 0, last_data_date: '2027-03-13', fetched_at: '2027-03-14T02:30:00' },
  ]);

  render(<DashboardHealth backendSync={LOCAL_SYNC} />);
  const details = openDetails();

  const maxima = Array.from(details.querySelectorAll('time'));
  expect(maxima).toHaveLength(1);
  expect(maxima[0]).toHaveAttribute('dateTime', '2027-03-14T02:30:00Z');
  expect(maxima[0]).toHaveTextContent('2027-03-14 02:30');
});

it('omits the crawl maximum rather than inventing a time for unparseable input', () => {
  setBuckets([
    { label: 'Prices', status: 'fresh', age_days: 0, last_data_date: '2027-03-13', fetched_at: 'not-a-timestamp' },
  ]);

  render(<DashboardHealth backendSync={LOCAL_SYNC} />);
  const details = openDetails();

  expect(within(details).queryByText(/Dataset crawl maximum/)).not.toBeInTheDocument();
  expect(details.querySelectorAll('time')).toHaveLength(0);
});

it('renders a legacy payload without the additive fields', () => {
  mockFreshness.mockReturnValue({
    data: {
      timestamp: '2026-11-25T03:00:00Z',
      overall: 'stale',
      // No scope, no `age_basis`: nothing identifies this as session-capable,
      // so the plain calendar-day label of the older wire is still exact.
      buckets: [{ label: 'Prices', status: 'stale', age_days: 2, last_data_date: '2026-11-23', detail: null }],
    },
    isLoading: false,
    isError: false,
  } as UseQueryResult<FreshnessResponse, Error>);

  render(<DashboardHealth backendSync={LOCAL_SYNC} />);
  const details = openDetails();

  expect(within(details).getByText('as of 2026-11-23 · 2 days old')).toBeInTheDocument();
  expect(within(details).getByText((_, node) => node?.tagName === 'P' && (node.textContent ?? '').startsWith('Delayed · '))).toBeInTheDocument();
});

it('uses the published age unit and never guesses one on a session-capable scope', () => {
  setBuckets([
    {
      label: 'Prices', status: 'stale', age_days: 2, age_basis: 'market_sessions',
      last_data_date: '2026-11-23', scope: 'daily_observations',
    },
    {
      label: 'RS rating', status: 'stale', age_days: 2, age_basis: 'calendar_days',
      last_data_date: '2026-11-23', scope: 'stored_snapshots',
    },
    {
      // Session-capable scope with no published basis: ambiguous by definition.
      label: 'Foreign trading', status: 'stale', age_days: 2,
      last_data_date: '2026-11-23', scope: 'raw_stored_rows',
    },
  ]);

  render(<DashboardHealth backendSync={LOCAL_SYNC} />);
  const details = openDetails();

  expect(within(details).getByText('as of 2026-11-23 · 2 sessions old')).toBeInTheDocument();
  expect(within(details).getByText('as of 2026-11-23 · 2 days old')).toBeInTheDocument();
  expect(within(details).getByText(
    'as of 2026-11-23 · 2 old (unit unknown: market sessions or calendar days)',
  )).toBeInTheDocument();
});

it('maps the legacy validated-trade-date raw maximum to usable', () => {
  mockFreshness.mockReturnValue({
    data: {
      timestamp: '2026-11-25T03:00:00Z',
      overall: 'stale',
      buckets: [{
        label: 'Foreign trading', status: 'stale', age_days: 3, scope: 'validated_trade_dates',
        reason: 'latest_sync_unsettled',
        // Older wire: no `usable_last_data_date` key; `raw_last_data_date` was
        // filtered to non-null volume/value, so it was the usable maximum.
        raw_last_data_date: '2026-11-24', settled_last_data_date: '2026-11-20',
        last_data_date: '2026-11-20', detail: null,
      }],
    },
    isLoading: false,
    isError: false,
  } as UseQueryResult<FreshnessResponse, Error>);

  render(<DashboardHealth backendSync={LOCAL_SYNC} />);
  const details = openDetails();

  expect(within(details).getByText(
    'latest usable 2026-11-24 · latest raw unknown · latest validated 2026-11-20',
  )).toBeInTheDocument();
});

it('keeps an explicit null usable maximum unknown on the current wire', () => {
  mockFreshness.mockReturnValue({
    data: {
      timestamp: '2026-11-25T03:00:00Z',
      overall: 'stale',
      buckets: [{
        label: 'Foreign trading', status: 'stale', age_days: 3, scope: 'validated_trade_dates',
        reason: 'awaiting_settlement_validation',
        raw_last_data_date: '2026-11-24', usable_last_data_date: null,
        settled_last_data_date: null, last_data_date: null, detail: null,
      }],
    },
    isLoading: false,
    isError: false,
  } as UseQueryResult<FreshnessResponse, Error>);

  render(<DashboardHealth backendSync={LOCAL_SYNC} />);
  const details = openDetails();

  expect(within(details).getByText(
    'latest raw 2026-11-24 · latest validated unknown · latest usable unknown',
  )).toBeInTheDocument();
  expect(within(details).getByText(
    'No validated observation date was found in the evidence examined; no continuity is implied.',
  )).toBeInTheDocument();
});

it('names the additive raw maximum and keeps the usable alias out of it', () => {
  setBuckets([{
    label: 'Foreign trading', status: 'stale', age_days: 3, age_basis: 'market_sessions',
    last_data_date: '2026-11-20', scope: 'validated_trade_dates',
    reason: 'latest_sync_unsettled',
    // Current wire: the legacy field is the usable alias, and a raw-only newer
    // row rides only in the additive maximum.
    raw_last_data_date: '2026-11-20', usable_last_data_date: '2026-11-20',
    latest_raw_data_date: '2026-11-24', settled_last_data_date: '2026-11-20',
    detail: null,
  }]);

  render(<DashboardHealth backendSync={LOCAL_SYNC} />);
  const details = openDetails();

  expect(within(details).getByText(
    'latest raw 2026-11-24 · latest validated 2026-11-20 · latest usable 2026-11-20',
  )).toBeInTheDocument();
  // The newer raw row is never restated as usable coverage.
  expect(within(details).queryByText(/latest usable 2026-11-24/)).not.toBeInTheDocument();
  expect(within(details).queryByText(/current through|validated through/)).not.toBeInTheDocument();
});

it('reads a transitional wire raw maximum beside the usable field', () => {
  setBuckets([{
    label: 'Foreign trading', status: 'stale', age_days: 3, age_basis: 'market_sessions',
    last_data_date: '2026-11-20', scope: 'validated_trade_dates',
    reason: 'latest_sync_unsettled',
    // Transitional wire: `usable` exists and `raw_last_data_date` still holds
    // the unrestricted maximum; the additive field has not shipped yet.
    raw_last_data_date: '2026-11-24', usable_last_data_date: '2026-11-20',
    settled_last_data_date: '2026-11-20', detail: null,
  }]);

  render(<DashboardHealth backendSync={LOCAL_SYNC} />);
  const details = openDetails();

  expect(within(details).getByText(
    'latest raw 2026-11-24 · latest validated 2026-11-20 · latest usable 2026-11-20',
  )).toBeInTheDocument();
});

it('keeps an explicit additive raw maximum unknown instead of falling back to the alias', () => {
  setBuckets([{
    label: 'Foreign trading', status: 'stale', age_days: 3, age_basis: 'market_sessions',
    last_data_date: '2026-11-20', scope: 'validated_trade_dates',
    reason: 'latest_sync_unsettled',
    // Current wire with no unrestricted raw evidence: the additive field is an
    // explicit null, and the usable alias beside it is not a raw maximum.
    raw_last_data_date: '2026-11-20', usable_last_data_date: '2026-11-20',
    latest_raw_data_date: null, settled_last_data_date: '2026-11-20', detail: null,
  }]);

  render(<DashboardHealth backendSync={LOCAL_SYNC} />);
  const details = openDetails();

  expect(within(details).getByText(
    'latest raw unknown · latest validated 2026-11-20 · latest usable 2026-11-20',
  )).toBeInTheDocument();
});
