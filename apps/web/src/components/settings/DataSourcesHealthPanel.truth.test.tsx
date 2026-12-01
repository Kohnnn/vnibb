import { act, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

import { DataSourcesHealthPanel } from './DataSourcesHealthPanel';
import { shareDataSourcesFreshness } from '@/lib/dataSourcesReceipt';
import { useDataSourcesFreshness } from '@/lib/queries';
import type { UseQueryResult } from '@tanstack/react-query';
import type { DataSourcesFreshnessResponse, DataSourceEntry } from '@/lib/api';

jest.mock('@/lib/queries', () => ({ useDataSourcesFreshness: jest.fn() }));
const query = jest.mocked(useDataSourcesFreshness);
const refetch = jest.fn();

const NOW = new Date('2026-11-25T03:00:00Z');

function entry(overrides: Partial<DataSourceEntry> & { key: string; label: string }): DataSourceEntry {
  return {
    description: 'Stored rows',
    last_updated: null,
    timestamp_basis: 'time',
    scope: 'daily_observations',
    fetched_at: null,
    age_days: null,
    status: 'unknown',
    next_sync: null,
    ...overrides,
  };
}

function respond(
  sources: DataSourceEntry[],
  overall: 'fresh' | 'stale' | 'critical' = 'stale',
  timestamp = NOW.toISOString(),
) {
  const data: DataSourcesFreshnessResponse = { timestamp, overall, sources };
  shareDataSourcesFreshness(undefined, data);
  const result = {
    data,
    dataUpdatedAt: Date.now(),
    isLoading: false,
    error: null,
    refetch,
    isFetching: false,
  } as unknown as UseQueryResult<DataSourcesFreshnessResponse, Error>;
  query.mockReturnValue(result);
  return result;
}

beforeEach(() => {
  jest.useFakeTimers();
  jest.setSystemTime(NOW);
  query.mockReset();
  refetch.mockReset();
});

afterEach(() => {
  jest.useRealTimers();
});

it('labels a legacy cadence string as configuration and never as a next run', () => {
  respond([
    entry({
      key: 'daily_prices',
      label: 'Daily prices',
      last_updated: '2026-11-24T00:00:00',
      status: 'fresh',
      age_days: 1,
      // Legacy payload: additive evidence absent.
      next_sync: 'Daily 09:00 UTC (16:00 VNT)',
    }),
  ]);

  render(<DataSourcesHealthPanel />);

  const row = screen.getByText('Daily prices').closest('tr')!;
  expect(within(row).getByText('Configured cadence: Daily 09:00 UTC (16:00 VNT)')).toBeInTheDocument();
  expect(within(row).queryByText(/Next scheduled run|job-group trigger/)).not.toBeInTheDocument();
  // A payload with no scheduler evidence says so instead of borrowing cadence.
  expect(within(row).getByText('Scheduler state unknown; next run unknown')).toBeInTheDocument();
  expect(screen.getByRole('columnheader', { name: 'Schedule evidence' })).toBeInTheDocument();
  // A legacy date-only response is still read as an ICT session day.
  expect(within(row).getByText('2026-11-24 ICT date')).toBeInTheDocument();
});

it('renders a verified stop from unexpired evidence and never predicts a run', () => {
  respond([
    entry({
      key: 'daily_prices', label: 'Daily prices', status: 'fresh', age_days: 1,
      next_sync: 'Daily 09:00 UTC', next_sync_label: 'Configured cadence',
      schedule_status: 'stopped', source_eligibility: 'active',
      worker_heartbeat_at: '2026-11-25T02:59:00Z',
      // A current stop always carries the instant it was recorded at.
      stopped_at: '2026-11-25T02:59:00Z',
    }),
    entry({
      key: 'market_news', label: 'Market news', status: 'stale', age_days: 2,
      schedule_status: 'stale', source_eligibility: 'active',
      worker_heartbeat_at: '2026-11-25T01:00:00Z',
    }),
    entry({
      key: 'shareholders', label: 'Shareholders', status: 'unknown',
      schedule_status: 'unknown', source_eligibility: 'pending',
      next_sync: 'Daily 10:30 UTC supplemental sync',
    }),
  ]);

  render(<DataSourcesHealthPanel />);

  const prices = screen.getByText('Daily prices').closest('tr')!;
  expect(within(prices).getByText('Scheduler stopped; no next run')).toBeInTheDocument();
  expect(within(prices).getByText(/Worker heartbeat 2026-11-25 02:59 UTC/)).toBeInTheDocument();

  const news = screen.getByText('Market news').closest('tr')!;
  expect(within(news).getByText('Worker heartbeat stale; next run unknown')).toBeInTheDocument();

  const holders = screen.getByText('Shareholders').closest('tr')!;
  // Cadence stays visible, but the retired producer never promises a refresh.
  expect(within(holders).getByText('Configured cadence: Daily 10:30 UTC supplemental sync')).toBeInTheDocument();
  expect(within(holders).getByText('Refresh by the scheduled job is not verified for this source')).toBeInTheDocument();
  expect(within(holders).queryByText(/Next job-group trigger/)).not.toBeInTheDocument();
});

it('never presents a running status or trigger with no live heartbeat bound', () => {
  respond([
    entry({
      key: 'daily_prices', label: 'Daily prices', status: 'fresh', age_days: 0,
      // Legacy payload: a status and a recorded trigger, but no heartbeat and
      // no server expiry, so nothing bounds the present.
      schedule_status: 'running', source_eligibility: 'active',
      scheduled_next_run_at: '2026-11-25T09:00:00Z',
      next_sync: 'Daily 09:00 UTC',
    }),
    entry({
      key: 'market_news', label: 'Market news', status: 'stale', age_days: 2,
      // A trigger alone does not attest the worker either.
      schedule_status: 'group_unobserved', source_eligibility: 'active',
      scheduled_next_run_at: '2026-11-25T09:00:00Z',
    }),
  ]);

  render(<DataSourcesHealthPanel />);

  for (const label of ['Daily prices', 'Market news']) {
    const row = within(screen.getByText(label).closest('tr')!);
    expect(row.queryByText(/Next job-group trigger/)).not.toBeInTheDocument();
    expect(row.queryByText(/Scheduler running/)).not.toBeInTheDocument();
    expect(row.getByText('Scheduler evidence absent; current scheduler state unknown')).toBeInTheDocument();
  }
  // Cadence is configuration and still survives on its own line.
  expect(within(screen.getByText('Daily prices').closest('tr')!).getByText('Configured cadence: Daily 09:00 UTC')).toBeInTheDocument();
});

it('treats an unexpired last_observed_stopped as the current state and ages it out later', () => {
  respond([
    entry({
      key: 'daily_prices', label: 'Daily prices', status: 'stale', age_days: 3,
      schedule_status: 'last_observed_stopped', source_eligibility: 'active',
      // The stop and the heartbeat were recorded together, as they are in
      // production; the stop instant is never older than the worker.
      stopped_at: '2026-11-25T02:59:30Z',
      worker_heartbeat_at: '2026-11-25T02:59:30Z',
      next_sync: 'Daily 09:00 UTC (16:00 VNT)',
    }),
  ]);

  render(<DataSourcesHealthPanel />);

  const row = screen.getByText('Daily prices').closest('tr')!;
  // Active and pending rows share one status vocabulary: unexpired evidence
  // of a real past instant is the present state.
  expect(within(row).getByText('Scheduler stopped; no next run')).toBeInTheDocument();
  expect(within(row).getByText('Configured cadence: Daily 09:00 UTC (16:00 VNT)')).toBeInTheDocument();

  // At the +90s boundaries only dated history remains.
  act(() => { jest.advanceTimersByTime(90_000); });
  expect(within(row).queryByText('Scheduler stopped; no next run')).not.toBeInTheDocument();
  expect(within(row).getByText('Last observed scheduler state: stopped (recorded 2026-11-25 02:59 UTC); current state unknown, next run unknown')).toBeInTheDocument();
  expect(within(row).getByText(/Last observed worker heartbeat 2026-11-25 02:59 UTC/)).toBeInTheDocument();
  expect(refetch).not.toHaveBeenCalled();
});

it('expires a current stop at stopped_at+90s ahead of a fresher heartbeat bound', () => {
  respond([
    entry({
      key: 'daily_prices', label: 'Daily prices', status: 'stale', age_days: 3,
      schedule_status: 'stopped', source_eligibility: 'active',
      // The worker reported again after it stopped: the stop instant is a
      // minute older than the heartbeat. Its own cap (03:00:30) therefore fires
      // before the heartbeat bound (03:01:30), so both deadlines must stand.
      stopped_at: '2026-11-25T02:59:00Z',
      worker_heartbeat_at: '2026-11-25T03:00:00Z',
    }),
  ]);

  render(<DataSourcesHealthPanel />);

  const row = screen.getByText('Daily prices').closest('tr')!;
  expect(within(row).getByText('Scheduler stopped; no next run')).toBeInTheDocument();

  // 03:00:30: the stop's own expiring instant. The heartbeat still attests the
  // worker for another minute, but a later beat never keeps an older stop
  // current, so only dated history remains.
  act(() => { jest.advanceTimersByTime(30_000); });
  expect(within(row).queryByText('Scheduler stopped; no next run')).not.toBeInTheDocument();
  expect(within(row).getByText(/Last observed scheduler state: stopped \(recorded 2026-11-25 02:59 UTC\)/)).toBeInTheDocument();
  expect(within(row).getByText(/^Worker heartbeat 2026-11-25 03:00 UTC/)).toBeInTheDocument();

  // 03:01:30: the heartbeat bound; only its own expiry changes.
  act(() => { jest.advanceTimersByTime(60_000); });
  expect(within(row).getByText(/Last observed worker heartbeat 2026-11-25 03:00 UTC/)).toBeInTheDocument();
  expect(within(row).getByText(/Last observed scheduler state: stopped/)).toBeInTheDocument();
  expect(refetch).not.toHaveBeenCalled();
});

it('never claims a current stop from a bare stop status with no dated evidence', () => {
  respond([
    entry({
      key: 'daily_prices', label: 'Daily prices', status: 'stale', age_days: 3,
      schedule_status: 'stopped', source_eligibility: 'active',
      next_sync: 'Daily 09:00 UTC',
    }),
    entry({
      key: 'market_news', label: 'Market news', status: 'stale', age_days: 3,
      schedule_status: 'stopped', source_eligibility: 'active',
      worker_heartbeat_at: '2026-11-25T01:00:00Z',
      next_sync: 'Every 10 min',
    }),
  ]);

  render(<DataSourcesHealthPanel />);

  // No stop instant at all: nothing dates or attests the present.
  const prices = screen.getByText('Daily prices').closest('tr')!;
  expect(within(prices).getByText('Scheduler state not verified; current state and next run unknown')).toBeInTheDocument();
  expect(within(prices).queryByText(/Scheduler stopped/)).not.toBeInTheDocument();
  expect(within(prices).queryByText(/Last observed scheduler state/)).not.toBeInTheDocument();

  // Expired heartbeat alone never promotes an undated stop to the present.
  const news = screen.getByText('Market news').closest('tr')!;
  expect(within(news).getByText('Scheduler state not verified; current state and next run unknown')).toBeInTheDocument();
  expect(within(news).getByText(/Last observed worker heartbeat 2026-11-25 01:00 UTC/)).toBeInTheDocument();
  expect(within(news).queryByText(/Scheduler stopped/)).not.toBeInTheDocument();
});

it('never reads a future-dated stop as history or as the current state', () => {
  respond([
    entry({
      key: 'daily_prices', label: 'Daily prices', status: 'stale', age_days: 3,
      schedule_status: 'stopped', source_eligibility: 'active',
      // Dated after the response timestamp: invalid evidence, not a stop.
      stopped_at: '2026-11-25T03:30:00Z',
      worker_heartbeat_at: '2026-11-25T03:00:00Z',
    }),
  ]);

  render(<DataSourcesHealthPanel />);

  const row = screen.getByText('Daily prices').closest('tr')!;
  expect(within(row).queryByText(/Scheduler stopped; no next run/)).not.toBeInTheDocument();
  expect(within(row).queryByText(/Last observed scheduler state/)).not.toBeInTheDocument();
  expect(within(row).getByText('Scheduler state not verified; current state and next run unknown')).toBeInTheDocument();
  // Letting the tab's own clock pass the bad instant must not validate it.
  act(() => { jest.advanceTimersByTime(2_000_000); });
  expect(within(row).queryByText(/Scheduler stopped; no next run/)).not.toBeInTheDocument();
  expect(within(row).getByText('Scheduler state not verified; current state and next run unknown')).toBeInTheDocument();
});

it('shows dated stop history when an unknown status still carries a valid past instant', () => {
  respond([
    entry({
      key: 'daily_prices', label: 'Daily prices', status: 'stale', age_days: 3,
      // The backend ages an expired stop out to `unknown` while keeping it.
      schedule_status: 'unknown', source_eligibility: 'active',
      stopped_at: '2026-11-25T02:00:00Z',
    }),
  ]);

  render(<DataSourcesHealthPanel />);

  const row = screen.getByText('Daily prices').closest('tr')!;
  expect(within(row).getByText('Last observed scheduler state: stopped (recorded 2026-11-25 02:00 UTC); current state unknown, next run unknown')).toBeInTheDocument();
  expect(within(row).queryByText(/Scheduler stopped; no next run/)).not.toBeInTheDocument();
});

it('keeps a lapsed stop as dated history once its evidence expires', () => {
  respond([
    entry({
      key: 'daily_prices', label: 'Daily prices', status: 'stale', age_days: 3,
      schedule_status: 'stopped', source_eligibility: 'active',
      stopped_at: '2026-11-25T02:59:00Z',
      worker_heartbeat_at: '2026-11-25T02:59:30Z',
    }),
  ]);

  render(<DataSourcesHealthPanel />);

  const row = screen.getByText('Daily prices').closest('tr')!;
  expect(within(row).getByText('Scheduler stopped; no next run')).toBeInTheDocument();

  // The heartbeat +90s cap expires the evidence in the open tab. The recorded
  // instant survives as dated history; only the present tense is dropped.
  act(() => { jest.advanceTimersByTime(90_000); });
  expect(within(row).queryByText('Scheduler stopped; no next run')).not.toBeInTheDocument();
  expect(within(row).getByText('Last observed scheduler state: stopped (recorded 2026-11-25 02:59 UTC); current state unknown, next run unknown')).toBeInTheDocument();
  expect(refetch).not.toHaveBeenCalled();
});

it('shows a live job-group trigger and its outcome for an eligible source only', () => {
  respond([
    entry({
      key: 'daily_prices', label: 'Daily prices', status: 'fresh', age_days: 0,
      schedule_status: 'running', job_group: 'daily_sync', source_eligibility: 'active',
      worker_heartbeat_at: '2026-11-25T03:00:00Z',
      schedule_expires_at: '2026-11-25T09:00:00Z',
      scheduled_next_run_at: '2026-11-25T09:00:00Z',
      scheduled_last_run_at: '2026-11-24T09:00:00Z',
      last_job_outcome_at: '2026-11-24T09:00:00Z', last_job_outcome: 'ok',
      next_sync: 'Daily 09:00 UTC (16:00 VNT)',
    }),
    entry({
      key: 'company_news', label: 'Company news', status: 'stale', age_days: 4,
      schedule_status: 'running', job_group: 'supplemental_company_sync',
      source_eligibility: 'pending',
      worker_heartbeat_at: '2026-11-25T03:00:00Z',
      // A trigger is present in the payload but must not be shown for a retired producer.
      scheduled_next_run_at: '2026-11-25T10:30:00Z',
      schedule_expires_at: '2026-11-25T10:30:00Z',
    }),
  ]);

  render(<DataSourcesHealthPanel />);

  const prices = screen.getByText('Daily prices').closest('tr')!;
  expect(within(prices).getByText(/Next job-group trigger 2026-11-25 09:00 UTC \(not a source guarantee\)/)).toBeInTheDocument();
  expect(within(prices).getByText(/Last job outcome \(ok\) 2026-11-24 09:00 UTC/)).toBeInTheDocument();
  expect(within(prices).queryByText(/error|traceback|secret/i)).not.toBeInTheDocument();

  const retired = screen.getByText('Company news').closest('tr')!;
  expect(within(retired).queryByText(/Next job-group trigger|Last job outcome/)).not.toBeInTheDocument();
});

it('keeps an unobserved group and an unknown eligibility separate from a confirmed trigger', () => {
  respond([
    entry({
      key: 'daily_prices', label: 'Daily prices', status: 'fresh', age_days: 0,
      // The worker reports a heartbeat but does not observe its job group, so
      // the trigger in the payload cannot be presented as a next run.
      schedule_status: 'group_unobserved', source_eligibility: 'active',
      worker_heartbeat_at: '2026-11-25T03:00:00Z',
      scheduled_next_run_at: '2026-11-25T09:00:00Z',
      schedule_expires_at: '2026-11-25T09:00:00Z',
    }),
    entry({
      key: 'market_news', label: 'Market news', status: 'stale', age_days: 2,
      // The wire did not classify eligibility at all: no trigger is promised.
      schedule_status: 'running', source_eligibility: undefined,
      worker_heartbeat_at: '2026-11-25T03:00:00Z',
      scheduled_next_run_at: '2026-11-25T09:00:00Z',
      schedule_expires_at: '2026-11-25T09:00:00Z',
    }),
  ]);

  render(<DataSourcesHealthPanel />);

  const unobserved = screen.getByText('Daily prices').closest('tr')!;
  expect(within(unobserved).getByText(/Worker heartbeat 2026-11-25 03:00 UTC/)).toBeInTheDocument();
  expect(within(unobserved).getByText('Worker heartbeat observed; job group not observed; no trigger is promised')).toBeInTheDocument();
  expect(within(unobserved).queryByText(/Next job-group trigger/)).not.toBeInTheDocument();

  const unknownEligibility = screen.getByText('Market news').closest('tr')!;
  expect(within(unknownEligibility).getByText('Worker heartbeat observed; source eligibility unknown; no trigger is promised')).toBeInTheDocument();
  expect(within(unknownEligibility).queryByText(/Next job-group trigger/)).not.toBeInTheDocument();
});

it('ignores a future-dated heartbeat for current labeling and schedules nothing from it', () => {
  respond([
    entry({
      key: 'daily_prices', label: 'Daily prices', status: 'fresh', age_days: 0,
      schedule_status: 'running', source_eligibility: 'active',
      // Ten minutes ahead of the response instant: not a measurement of now.
      worker_heartbeat_at: '2026-11-25T03:10:00Z',
      scheduled_next_run_at: '2026-11-25T09:00:00Z',
    }),
    entry({
      key: 'market_news', label: 'Market news', status: 'stale', age_days: 2,
      schedule_status: 'stopped', source_eligibility: 'active',
      stopped_at: '2026-11-25T02:58:00Z',
      worker_heartbeat_at: '2026-11-25T03:10:00Z',
    }),
  ]);

  render(<DataSourcesHealthPanel />);

  const prices = screen.getByText('Daily prices').closest('tr')!;
  // No usable bound at all, and the future instant is never called current.
  expect(within(prices).getByText('Scheduler evidence absent; current scheduler state unknown')).toBeInTheDocument();
  expect(within(prices).getByText(/Last observed worker heartbeat 2026-11-25 03:10 UTC/)).toBeInTheDocument();
  expect(within(prices).queryByText(/Scheduler running;|Next job-group trigger/)).not.toBeInTheDocument();

  const news = screen.getByText('Market news').closest('tr')!;
  // A future heartbeat cannot attest a stop either; the dated instant survives.
  expect(within(news).queryByText('Scheduler stopped; no next run')).not.toBeInTheDocument();
  expect(within(news).getByText(/Last observed scheduler state: stopped \(recorded 2026-11-25 02:58 UTC\)/)).toBeInTheDocument();
  // Nothing here can change as this tab's clock advances.
  expect(jest.getTimerCount()).toBe(0);
});

it('does not treat a slightly future heartbeat as a current stop', () => {
  respond([
    entry({
      key: 'daily_prices', label: 'Daily prices', status: 'stale', age_days: 3,
      schedule_status: 'stopped', source_eligibility: 'active',
      stopped_at: '2026-11-25T02:59:00Z',
      // 30s ahead of the response instant: inside the running-skew tolerance,
      // which is not evidence for a stop claim.
      worker_heartbeat_at: '2026-11-25T03:00:30Z',
    }),
  ]);

  render(<DataSourcesHealthPanel />);

  const row = screen.getByText('Daily prices').closest('tr')!;
  expect(within(row).queryByText('Scheduler stopped; no next run')).not.toBeInTheDocument();
  expect(within(row).getByText(/Last observed scheduler state: stopped \(recorded 2026-11-25 02:59 UTC\)/)).toBeInTheDocument();
  expect(within(row).getByText(/Last observed worker heartbeat 2026-11-25 03:00 UTC/)).toBeInTheDocument();
});

it('expires worker evidence in an already-open tab without refetching', () => {
  respond([
    entry({
      key: 'daily_prices', label: 'Daily prices', status: 'fresh', age_days: 0,
      schedule_status: 'running', job_group: 'daily_sync', source_eligibility: 'active',
      worker_heartbeat_at: '2026-11-25T03:00:00Z',
      scheduled_next_run_at: '2026-11-25T09:00:00Z',
      last_job_outcome_at: '2026-11-24T09:00:00Z', last_job_outcome: 'ok',
      next_sync: 'Daily 09:00 UTC (16:00 VNT)',
    }),
  ]);

  render(<DataSourcesHealthPanel />);
  expect(screen.getByText(/Next job-group trigger/)).toBeInTheDocument();
  expect(screen.getByText(/Worker heartbeat 2026-11-25 03:00 UTC/)).toBeInTheDocument();

  // The panel wakes itself at the heartbeat +90s bound, not at the next
  // ten-minute query poll and not because of a rerender. Equality is history.
  act(() => { jest.advanceTimersByTime(89_999); });
  expect(screen.getByText(/Next job-group trigger/)).toBeInTheDocument();
  act(() => { jest.advanceTimersByTime(1); });

  expect(screen.queryByText(/Next job-group trigger/)).not.toBeInTheDocument();
  expect(screen.queryByText(/Last job outcome/)).not.toBeInTheDocument();
  expect(screen.queryByText(/Scheduler running;/)).not.toBeInTheDocument();
  expect(screen.getByText('Scheduler evidence expired; current scheduler state unknown')).toBeInTheDocument();
  expect(screen.getByText(/Last observed worker heartbeat 2026-11-25 03:00 UTC/)).toBeInTheDocument();
  // Configuration is not evidence and survives; the view never refetches.
  expect(screen.getByText('Configured cadence: Daily 09:00 UTC (16:00 VNT)')).toBeInTheDocument();
  expect(refetch).not.toHaveBeenCalled();
});

it('reschedules to the next source deadline and applies the heartbeat +90s cap at equality', () => {
  respond([
    entry({
      key: 'daily_prices', label: 'Daily prices', status: 'fresh', age_days: 0,
      schedule_status: 'running', source_eligibility: 'active',
      worker_heartbeat_at: '2026-11-25T03:00:00Z',
      next_sync: 'Daily 09:00 UTC',
    }),
    entry({
      key: 'market_news', label: 'Market news', status: 'stale', age_days: 2,
      schedule_status: 'running', source_eligibility: 'active',
      worker_heartbeat_at: '2026-11-25T03:00:35Z',
      schedule_expires_at: '2026-11-25T03:02:00Z',
      scheduled_next_run_at: '2026-11-25T03:01:45Z',
    }),
  ]);

  render(<DataSourcesHealthPanel />);
  expect(within(screen.getByText('Daily prices').closest('tr')!).getByText('Scheduler running; next job-group trigger unknown')).toBeInTheDocument();
  expect(within(screen.getByText('Market news').closest('tr')!).getByText(/Next job-group trigger/)).toBeInTheDocument();

  // The first wakeup is the heartbeat +90s boundary; equality is historical.
  act(() => { jest.advanceTimersByTime(90_000); });
  expect(within(screen.getByText('Daily prices').closest('tr')!).queryByText('Scheduler running; next job-group trigger unknown')).not.toBeInTheDocument();
  expect(within(screen.getByText('Daily prices').closest('tr')!).getByText('Scheduler evidence expired; current scheduler state unknown')).toBeInTheDocument();
  expect(within(screen.getByText('Daily prices').closest('tr')!).getByText(/Last observed worker heartbeat/)).toBeInTheDocument();
  expect(within(screen.getByText('Market news').closest('tr')!).getByText(/Next job-group trigger/)).toBeInTheDocument();
  expect(refetch).not.toHaveBeenCalled();

  // The trigger at 03:01:45 lapses while that row's worker evidence is still
  // open, so the trigger line becomes an explicit next-trigger-unknown state
  // rather than a stale instant or an empty cell.
  act(() => { jest.advanceTimersByTime(14_999); });
  expect(within(screen.getByText('Market news').closest('tr')!).getByText(/Next job-group trigger/)).toBeInTheDocument();
  act(() => { jest.advanceTimersByTime(1); });
  expect(within(screen.getByText('Market news').closest('tr')!).queryByText(/Next job-group trigger/)).not.toBeInTheDocument();
  expect(within(screen.getByText('Market news').closest('tr')!).getByText('Scheduler running; next job-group trigger unknown')).toBeInTheDocument();
  expect(within(screen.getByText('Market news').closest('tr')!).queryByText(/Scheduler evidence (expired|absent)/)).not.toBeInTheDocument();

  // The later bound is schedule_expires_at (03:02): only then does the running
  // state give way to expiry. Scheduling one minimum per row would have skipped
  // this transition entirely.
  act(() => { jest.advanceTimersByTime(15_000); });
  expect(within(screen.getByText('Market news').closest('tr')!).queryByText('Scheduler running; next job-group trigger unknown')).not.toBeInTheDocument();
  expect(within(screen.getByText('Market news').closest('tr')!).getByText('Scheduler evidence expired; current scheduler state unknown')).toBeInTheDocument();
  expect(refetch).not.toHaveBeenCalled();
});

it('does not revive already-expired scheduler evidence when mounting from the query cache', () => {
  // Mount with no sources: no timer exists when the clock is at 03:00.
  respond([]);
  const view = render(<DataSourcesHealthPanel />);

  // Deliver at 03:02 evidence that expired at 03:01. The trigger and outcome
  // are historical on first render, with no timer flush in between.
  respond([entry({
    key: 'daily_prices', label: 'Daily prices', status: 'fresh', age_days: 0,
    schedule_status: 'running', job_group: 'daily_sync', source_eligibility: 'active',
    worker_heartbeat_at: '2026-11-25T03:00:00Z',
    schedule_expires_at: '2026-11-25T03:01:00Z',
    scheduled_next_run_at: '2026-11-25T03:20:00Z',
    last_job_outcome_at: '2026-11-25T03:00:00Z', last_job_outcome: 'ok',
    next_sync: 'Daily 09:00 UTC (16:00 VNT)',
  })]);
  jest.setSystemTime(new Date('2026-11-25T03:02:00Z'));
  act(() => { view.rerender(<DataSourcesHealthPanel />); });

  const row = screen.getByText('Daily prices').closest('tr')!;
  expect(within(row).queryByText(/Next job-group trigger/)).not.toBeInTheDocument();
  expect(within(row).queryByText(/Last job outcome/)).not.toBeInTheDocument();
  expect(within(row).getByText('Scheduler evidence expired; current scheduler state unknown')).toBeInTheDocument();
  expect(within(row).getByText(/Last observed worker heartbeat 2026-11-25 03:00 UTC/)).toBeInTheDocument();
  expect(within(row).getByText('Configured cadence: Daily 09:00 UTC (16:00 VNT)')).toBeInTheDocument();
  // This row has already crossed its effective deadline; no timer is needed.
  expect(jest.getTimerCount()).toBe(0);
  expect(refetch).not.toHaveBeenCalled();
});

it('does not revive a claim after a clock rollback, remount or identical query result', () => {
  const browserReceipt = new Date('2026-11-25T02:58:00Z');
  jest.setSystemTime(browserReceipt);
  const cached = respond([entry({
    key: 'daily_prices', label: 'Daily prices',
    schedule_status: 'running', source_eligibility: 'active',
    worker_heartbeat_at: NOW.toISOString(),
    scheduled_next_run_at: '2026-11-25T03:00:30Z',
    schedule_expires_at: '2026-11-25T03:00:30Z',
  })]);
  const view = render(<DataSourcesHealthPanel />);
  expect(screen.getByText(/Next job-group trigger/)).toBeInTheDocument();

  act(() => { jest.advanceTimersByTime(10_000); });
  jest.setSystemTime(new Date('2026-11-25T02:58:05Z'));
  act(() => { jest.advanceTimersByTime(20_000); });
  expect(screen.queryByText(/Next job-group trigger/)).not.toBeInTheDocument();
  expect(screen.getByText('Scheduler evidence expired; current scheduler state unknown')).toBeInTheDocument();

  view.unmount();
  render(<DataSourcesHealthPanel />);
  expect(screen.queryByText(/Next job-group trigger/)).not.toBeInTheDocument();

  // A structurally shared response can be received again with a new local
  // query timestamp. Neither that nor remounting gives it a fresh lease.
  query.mockReturnValue({ ...cached, dataUpdatedAt: Date.now() });
  const reread = render(<DataSourcesHealthPanel />);
  expect(within(reread.container).queryByText(/Next job-group trigger/)).not.toBeInTheDocument();
  expect(within(reread.container).getByText('Scheduler evidence expired; current scheduler state unknown')).toBeInTheDocument();
  expect(refetch).not.toHaveBeenCalled();
});

it('cleans up the evidence wakeup when data changes or the panel unmounts', () => {
  respond([entry({
    key: 'daily_prices', label: 'Daily prices', status: 'fresh', age_days: 0,
    worker_heartbeat_at: '2026-11-25T03:00:00Z',
  })]);
  const view = render(<DataSourcesHealthPanel />);
  // The first source schedules exactly one wakeup at 03:01:30.
  expect(jest.getTimerCount()).toBe(1);

  act(() => { jest.advanceTimersByTime(60_000); });
  respond([entry({
    key: 'market_news', label: 'Market news', status: 'stale', age_days: 2,
    worker_heartbeat_at: '2026-11-25T03:01:00Z',
  })], 'stale', '2026-11-25T03:01:00Z');
  act(() => { view.rerender(<DataSourcesHealthPanel />); });
  // The replacement must replace that timer, never leave the old one pending.
  expect(jest.getTimerCount()).toBe(1);
  act(() => { jest.advanceTimersByTime(30_000); });
  // The old source's timer must not flip the new payload's evidence.
  expect(screen.getByText(/Worker heartbeat 2026-11-25 03:01 UTC/)).toBeInTheDocument();

  view.unmount();
  // Unmount cancels the remaining timer; no callback can outlive the panel.
  expect(jest.getTimerCount()).toBe(0);
  act(() => { jest.advanceTimersByTime(90_000); });
  expect(refetch).not.toHaveBeenCalled();
});

it('keeps raw, usable and validated foreign dates distinct with the applied threshold', () => {
  respond([
    entry({
      key: 'foreign_trading', label: 'Foreign trading', status: 'stale', age_days: 5,
      age_basis: 'market_sessions',
      timestamp_basis: 'trade_date', scope: 'raw_stored_rows',
      last_updated: '2026-11-24T00:00:00', value_basis: 'ict_date',
      raw_last_updated: '2026-11-24', usable_last_updated: '2026-11-20',
      validated_last_updated: '2026-11-20', stale_after_days: 2, critical_after_days: 7,
      reason: 'latest_sync_unsettled',
    }),
  ]);

  render(<DataSourcesHealthPanel />);

  const row = screen.getByText('Foreign trading').closest('tr')!;
  expect(within(row).getByText('Latest usable (non-null net volume or value) 2026-11-20 ICT date')).toBeInTheDocument();
  expect(within(row).getByText('Latest raw 2026-11-24 ICT date')).toBeInTheDocument();
  expect(within(row).getByText('Latest validated (completed settlement date) 2026-11-20 ICT date')).toBeInTheDocument();
  // Names what was not validated; a settlement receipt is not implied either way.
  expect(within(row).getByText(
    'Newer raw rows were not validated by the evidence examined; no continuity is implied.',
  )).toBeInTheDocument();
  // Thresholds use the same published unit as the age of a session-dated source.
  expect(within(row).getByText('Stale ≥2 sessions · critical ≥7 sessions')).toBeInTheDocument();
  // As-of names the date the age and status actually measure: the validated
  // settlement date, not the newer raw maximum printed below it.
  expect(within(row).getByText('Measured: validated settlement date (status and age use this, not the raw maximum)')).toBeInTheDocument();
  expect(within(row).getByText('5 sessions ago')).toBeInTheDocument();
  expect(within(row).getByText('Scope: raw stored rows')).toBeInTheDocument();
});

it('marks future observations invalid and reports event timing without a new status', () => {
  respond([
    entry({
      key: 'daily_prices', label: 'Daily prices', status: 'unknown',
      reason: 'future_observation', last_updated: '2026-11-26T00:00:00', age_days: null,
    }),
    entry({
      key: 'company_events', label: 'Corporate actions', status: 'unknown',
      scope: 'scheduled_events', timestamp_basis: 'event_date',
      last_updated: '2027-02-23T00:00:00', reason: 'future_event_date',
      event_timing: 'upcoming',
      source_eligibility: 'active', schedule_status: 'running', job_group: 'daily_sync',
      worker_heartbeat_at: '2026-11-25T02:59:30Z',
      scheduled_next_run_at: '2026-11-25T09:00:00Z',
      schedule_expires_at: '2026-11-25T03:01:00Z',
    }),
  ]);

  render(<DataSourcesHealthPanel />);

  const prices = screen.getByText('Daily prices').closest('tr')!;
  expect(within(prices).getByText('Future-dated observation; sync health unknown')).toBeInTheDocument();
  // The date is still shown, but an invalid observation has no age and is
  // never labelled fresh.
  expect(within(prices).getByText('2026-11-26 ICT date')).toBeInTheDocument();
  expect(within(prices).getAllByText('n/a').length).toBeGreaterThan(0);
  // Both the as-of value and the legacy status pill read Unknown.
  expect(within(prices).getAllByText('Unknown')).toHaveLength(2);
  expect(within(prices).queryByText('Fresh')).not.toBeInTheDocument();

  const events = screen.getByText('Corporate actions').closest('tr')!;
  // A scheduled event date keeps its date and timing but never carries an age,
  // threshold, or health pill — it is not a sync measurement at all.
  expect(within(events).getByText('Upcoming scheduled event')).toBeInTheDocument();
  expect(within(events).getByText('2027-02-23 ICT date')).toBeInTheDocument();
  expect(within(events).getByText('Not a sync measurement')).toBeInTheDocument();
  expect(within(events).getByText(/Next job-group trigger .*not a source guarantee/)).toBeInTheDocument();
  expect(within(events).queryByText('Refresh by the scheduled job is not verified for this source')).not.toBeInTheDocument();
  expect(within(events).queryByText(/Event date (fresh|stale|critical|unknown)/i)).not.toBeInTheDocument();
  expect(within(events).queryByText(/Stale ≥/)).not.toBeInTheDocument();
  expect(
    within(events).getByText('Scheduled future event; this date does not measure sync health'),
  ).toBeInTheDocument();
});

it('reports unclassified event timing as unknown instead of past', () => {
  respond([
    entry({
      key: 'company_events', label: 'Corporate actions', status: 'unknown',
      scope: 'scheduled_events', timestamp_basis: 'event_date',
      last_updated: '2026-11-24T00:00:00',
      event_timing: 'unknown', reason: 'event_date_only',
    }),
    entry({
      key: 'daily_prices', label: 'Daily prices', status: 'fresh', age_days: 1,
      // Scope-free legacy row: no metadata identifies a session-capable source.
      scope: undefined,
      last_updated: '2026-11-24T00:00:00',
    }),
    entry({
      key: 'market_news', label: 'Market news', status: 'fresh', age_days: 0,
      scope: 'published_articles', timestamp_basis: 'published_date',
      last_updated: '2026-11-25T02:00:00',
    }),
  ]);

  render(<DataSourcesHealthPanel />);

  const events = screen.getByText('Corporate actions').closest('tr')!;
  expect(within(events).getByText('Event timing unknown')).toBeInTheDocument();
  expect(within(events).queryByText('Past scheduled event')).not.toBeInTheDocument();

  // Non-event sources never carry a timing line at all.
  const prices = within(screen.getByText('Daily prices').closest('tr')!);
  expect(prices.queryByText(/Event timing|scheduled event/i)).not.toBeInTheDocument();
  // A legacy row with no scope keeps the plain day unit of the older wire.
  expect(prices.getByText('1 day ago')).toBeInTheDocument();
  expect(within(screen.getByText('Market news').closest('tr')!).queryByText(/Event timing|scheduled event/i)).not.toBeInTheDocument();
});

it('reads a legacy event row with no scope or timing as unknown, not past', () => {
  respond([
    entry({
      key: 'company_events', label: 'Actions without basis', status: 'unknown',
      // Older wire: the timing field, the event scope and the recorded basis
      // are all absent, so the row is event-dated only by its key.
      scope: undefined,
      last_updated: '2026-11-24T00:00:00',
    }),
  ]);

  render(<DataSourcesHealthPanel />);

  const legacy = screen.getByText('Actions without basis').closest('tr')!;
  expect(within(legacy).getByText('Event timing unknown')).toBeInTheDocument();
  expect(within(legacy).queryByText('Past scheduled event')).not.toBeInTheDocument();
  // The date survives; the age and pill do not become a health signal.
  expect(within(legacy).getByText('2026-11-24 ICT date')).toBeInTheDocument();
  expect(within(legacy).getByText('Not a sync measurement')).toBeInTheDocument();
});

it('describes a current event date as today, never as today or tomorrow', () => {
  respond([
    entry({
      key: 'company_events', label: 'Corporate actions', status: 'unknown',
      scope: 'scheduled_events', timestamp_basis: 'event_date',
      last_updated: '2026-11-25T00:00:00', reason: 'current_event_date',
      event_timing: 'current',
    }),
  ]);

  render(<DataSourcesHealthPanel />);

  const row = screen.getByText('Corporate actions').closest('tr')!;
  expect(within(row).getByText('Event scheduled today; this date does not measure sync health')).toBeInTheDocument();
  expect(within(row).queryByText(/tomorrow/i)).not.toBeInTheDocument();
  expect(within(row).getByText('Scheduled today')).toBeInTheDocument();
});

it('reports settlement validation as an unvalidated observation date, not a missing receipt', () => {
  respond([
    entry({
      key: 'foreign_trading', label: 'Foreign trading', status: 'unknown',
      // Raw rows exist but no settlement date was validated, so the backend
      // publishes no age at all; the additive fields say that explicitly.
      age_days: null, age_basis: null,
      timestamp_basis: 'trade_date', scope: 'raw_stored_rows',
      last_updated: '2026-11-24T00:00:00', value_basis: 'ict_date',
      // Current wire: raw rows exist but no settlement date was validated, and
      // the additive fields say so explicitly rather than by omission.
      raw_last_updated: '2026-11-24', usable_last_updated: null,
      validated_last_updated: null,
      reason: 'awaiting_settlement_validation',
      stale_after_days: 1, critical_after_days: 3,
    }),
  ]);

  render(<DataSourcesHealthPanel />);

  const row = screen.getByText('Foreign trading').closest('tr')!;
  expect(within(row).getByText(
    'No validated observation date was found in the evidence examined; no continuity is implied.',
  )).toBeInTheDocument();
  expect(within(row).queryByText(/settlement receipt/i)).not.toBeInTheDocument();
  expect(within(row).getByText('Stale ≥1 (unit unknown) · critical ≥3 (unit unknown)')).toBeInTheDocument();
  // The published age accompanies the validated date, which is null here, so no
  // age is claimed at all; the raw maximum is never substituted for it.
  expect(within(row).queryByText(/sessions ago/)).not.toBeInTheDocument();
  expect(within(row).getByText('Latest raw 2026-11-24 ICT date')).toBeInTheDocument();
  expect(within(row).getByText('Latest validated unknown')).toBeInTheDocument();
  // The As-of cell names the observation the row is measured on.
  expect(within(row).getByText('Measured: validated settlement date (status and age use this, not the raw maximum)')).toBeInTheDocument();
});

it('measures a legacy foreign row on its raw maximum and says so', () => {
  respond([
    entry({
      key: 'foreign_trading', label: 'Foreign trading', status: 'stale', age_days: 3,
      timestamp_basis: 'trade_date', scope: 'raw_stored_rows',
      value_basis: 'ict_date',
      // Older wire: no additive maxima fields, and `last_updated` is what the
      // legacy age and status were computed from.
      last_updated: '2026-11-24T00:00:00',
      stale_after_days: 2, critical_after_days: 7,
    }),
  ]);

  render(<DataSourcesHealthPanel />);

  const row = screen.getByText('Foreign trading').closest('tr')!;
  expect(within(row).getByText('Measured: raw maximum (older wire; no validated date was reported)')).toBeInTheDocument();
  expect(within(row).getByText('2026-11-24 ICT date')).toBeInTheDocument();
  // The scope is session-capable and this legacy wire published no age basis,
  // so the unit stays explicitly unknown rather than guessed.
  expect(within(row).getByText('3 old (unit unknown: market sessions or calendar days)')).toBeInTheDocument();
});

it('keeps day units for thresholds on a non-session source', () => {
  respond([
    entry({
      key: 'market_news', label: 'Market news', status: 'stale', age_days: 2,
      age_basis: 'calendar_days',
      scope: 'published_articles', timestamp_basis: 'published_date',
      last_updated: '2026-11-23T10:00:00', value_basis: 'ict_wall_clock',
      stale_after_days: 1, critical_after_days: 3,
    }),
  ]);

  render(<DataSourcesHealthPanel />);

  const row = screen.getByText('Market news').closest('tr')!;
  expect(within(row).getByText('Stale ≥1d · critical ≥3d')).toBeInTheDocument();
  expect(within(row).getByText('2 days ago')).toBeInTheDocument();
});

it('names an unpublished age unit as unknown on a session-capable source', () => {
  respond([
    entry({
      // Legacy session-aged source: the older wire measured plain calendar
      // days here, so neither "sessions" nor "days" can be claimed.
      key: 'daily_prices', label: 'Daily prices', status: 'stale', age_days: 2,
      scope: 'daily_observations', timestamp_basis: 'time',
      last_updated: '2026-11-23T00:00:00',
      stale_after_days: 2, critical_after_days: 7,
    }),
  ]);

  render(<DataSourcesHealthPanel />);

  const row = screen.getByText('Daily prices').closest('tr')!;
  expect(within(row).getByText('2 old (unit unknown: market sessions or calendar days)')).toBeInTheDocument();
  expect(within(row).getByText('Stale ≥2 (unit unknown) · critical ≥7 (unit unknown)')).toBeInTheDocument();
  expect(within(row).queryByText(/sessions ago|days ago/)).not.toBeInTheDocument();
});

it('labels both news maxima as dataset-wide and keeps crawl in UTC', () => {
  respond([
    entry({
      key: 'market_news', label: 'Market news', status: 'stale', age_days: 2,
      timestamp_basis: 'published_date', scope: 'published_articles',
      value_basis: 'ict_wall_clock',
      last_updated: '2026-11-23T10:00:00', crawler_last_seen: '2026-11-25T03:00:00Z',
      publication_scope: 'dataset_maxima',
    }),
  ]);

  render(<DataSourcesHealthPanel />);

  const row = screen.getByText('Market news').closest('tr')!;
  expect(within(row).getByText('Publication and crawl times are dataset-wide maxima')).toBeInTheDocument();
  // Publication wall clock stays ICT; the crawl instant stays UTC.
  expect(within(row).getByText('2026-11-23 10:00 ICT')).toBeInTheDocument();
  expect(within(row).getByText('2026-11-25 03:00 UTC')).toBeInTheDocument();
});

it('labels the older news maxima without the additive publication scope', () => {
  respond([
    entry({
      key: 'market_news', label: 'Market news', status: 'stale', age_days: 2,
      timestamp_basis: 'published_date', scope: 'published_articles',
      value_basis: 'ict_wall_clock',
      last_updated: '2026-11-23T10:00:00', fetched_at: '2026-11-25T03:00:00Z',
      // Older wire: same two independent maxima, no `publication_scope`.
    }),
  ]);

  render(<DataSourcesHealthPanel />);

  const row = screen.getByText('Market news').closest('tr')!;
  // The crawl time is still a dataset maximum, not the latest article's own time.
  expect(within(row).getByText('Publication and crawl times are dataset-wide maxima')).toBeInTheDocument();
  expect(within(row).getByText('2026-11-25 03:00 UTC')).toBeInTheDocument();
});

it('reads the older foreign wire last_updated as the raw maximum it was', () => {
  respond([
    entry({
      key: 'foreign_trading', label: 'Foreign trading', status: 'stale', age_days: 3,
      timestamp_basis: 'trade_date', scope: 'raw_stored_rows',
      value_basis: 'ict_date',
      // Older wire: no additive maxima fields at all; `last_updated` is the
      // unrestricted raw maximum and nothing else is known.
      last_updated: '2026-11-24T00:00:00',
      stale_after_days: 2, critical_after_days: 7,
    }),
  ]);

  render(<DataSourcesHealthPanel />);

  const row = screen.getByText('Foreign trading').closest('tr')!;
  expect(within(row).getByText('Latest raw 2026-11-24 ICT date')).toBeInTheDocument();
  expect(within(row).getByText('Latest usable unknown')).toBeInTheDocument();
  expect(within(row).getByText('Latest validated unknown')).toBeInTheDocument();
});

it('refreshes the same query by keyboard without invoking any ingestion surface', async () => {
  respond([entry({ key: 'daily_prices', label: 'Daily prices', status: 'fresh', age_days: 0 })]);
  const user = userEvent.setup({ advanceTimers: (ms) => jest.advanceTimersByTime(ms) });

  render(<DataSourcesHealthPanel />);
  const button = screen.getByRole('button', { name: /Refresh/ });
  button.focus();
  await user.keyboard('{Enter}');
  await user.keyboard(' ');

  // Native button activation only ever re-runs the diagnostic GET.
  expect(refetch).toHaveBeenCalledTimes(2);
  expect(query).toHaveBeenCalled();
});

it('renders the corporate-action storage write independently of the event date', () => {
  respond([
    entry({
      key: 'company_events', label: 'Corporate actions', status: 'unknown',
      scope: 'scheduled_events', timestamp_basis: 'event_date',
      last_updated: '2026-11-24T00:00:00', event_timing: 'past',
      reason: 'event_date_only',
      // Storage activity is its own clock; it never becomes a health status.
      event_storage_last_written_at: '2026-11-25T02:45:00Z',
    }),
    entry({
      key: 'daily_prices', label: 'Daily prices', status: 'fresh', age_days: 0,
      last_updated: '2026-11-25T00:00:00',
      // Only a corporate-action row carries storage evidence.
      event_storage_last_written_at: '2026-11-25T02:45:00Z',
    }),
  ]);

  render(<DataSourcesHealthPanel />);

  const events = screen.getByText('Corporate actions').closest('tr')!;
  // The scheduled date is still calendar information, the write is storage.
  expect(within(events).getByText('2026-11-24 ICT date')).toBeInTheDocument();
  expect(within(events).getByText('Past scheduled event')).toBeInTheDocument();
  expect(within(events).queryByText(/ingestion write time is unknown/)).not.toBeInTheDocument();
  expect(within(events).getByText('Latest storage write 2026-11-25 02:45 UTC')).toBeInTheDocument();
  // A storage write proves activity, never a sync measurement or a pill.
  expect(within(events).getByText('Not a sync measurement')).toBeInTheDocument();
  expect(within(events).queryByText(/Storage fresh|Storage stale|Storage unknown/)).not.toBeInTheDocument();

  // No other source row borrows the event clock.
  const prices = screen.getByText('Daily prices').closest('tr')!;
  expect(within(prices).queryByText(/Latest storage write/)).not.toBeInTheDocument();
});

it('names an absent storage write unknown rather than inferring one from the event date', () => {
  respond([
    entry({
      key: 'company_events', label: 'Corporate actions', status: 'unknown',
      scope: 'scheduled_events', timestamp_basis: 'event_date',
      last_updated: '2027-02-23T00:00:00', event_timing: 'upcoming',
      reason: 'future_event_date', event_storage_last_written_at: null,
    }),
  ]);

  render(<DataSourcesHealthPanel />);

  const row = screen.getByText('Corporate actions').closest('tr')!;
  // The calendar date survives independently; the storage clock stays unknown.
  expect(within(row).getByText('2027-02-23 ICT date')).toBeInTheDocument();
  expect(within(row).getByText('Latest storage write unknown')).toBeInTheDocument();
  // Absent storage evidence never becomes coverage or success language.
  expect(within(row).queryByText(/coverage|success/i)).not.toBeInTheDocument();
});

it('expires the trigger on its own clock while the worker lease stays open', () => {
  respond([
    entry({
      key: 'daily_prices', label: 'Daily prices', status: 'fresh', age_days: 0,
      schedule_status: 'running', job_group: 'daily_sync', source_eligibility: 'active',
      worker_heartbeat_at: '2026-11-25T03:00:00Z',
      // The worker lease runs to 03:01:30; the trigger comes due at 03:00:30.
      // `schedule_expires_at` bounds the heartbeat alone, never the trigger.
      schedule_expires_at: '2026-11-25T03:01:30Z',
      scheduled_next_run_at: '2026-11-25T03:00:30Z',
    }),
  ]);

  render(<DataSourcesHealthPanel />);
  const row = screen.getByText('Daily prices').closest('tr')!;
  const trigger = 'Next job-group trigger 2026-11-25 03:00 UTC (not a source guarantee)';
  expect(within(row).getByText(trigger)).toBeInTheDocument();

  // The trigger lapses at 03:00:30; the worker is still attested until 03:01:30.
  act(() => { jest.advanceTimersByTime(30_000); });
  expect(within(row).queryByText(/Next job-group trigger/)).not.toBeInTheDocument();
  expect(within(row).getByText('Scheduler running; next job-group trigger unknown')).toBeInTheDocument();
  expect(within(row).getByText(/^Worker heartbeat 2026-11-25 03:00 UTC/)).toBeInTheDocument();
  expect(within(row).queryByText(/Scheduler evidence expired|Scheduler evidence absent/)).not.toBeInTheDocument();

  // Only the heartbeat lease expiring at 03:01:30 drops the present tense.
  act(() => { jest.advanceTimersByTime(60_000); });
  expect(within(row).getByText('Scheduler evidence expired; current scheduler state unknown')).toBeInTheDocument();
  expect(within(row).getByText(/^Last observed worker heartbeat 2026-11-25 03:00 UTC/)).toBeInTheDocument();
  expect(refetch).not.toHaveBeenCalled();
});
