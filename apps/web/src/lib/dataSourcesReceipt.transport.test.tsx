import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, render, screen } from '@testing-library/react';

import { DataSourcesHealthPanel } from '@/components/settings/DataSourcesHealthPanel';

// Exercise the real transport (`getDataSourcesFreshness`) so the receipt is
// stamped at request start, not at cache insertion.
jest.mock('@/lib/env', () => ({ env: { apiUrl: 'https://api.example.test' } }));
jest.mock('@/lib/supabase', () => ({ isSupabaseConfigured: false, supabase: null }));

const responseBody = {
  timestamp: '2026-11-25T02:58:05Z',
  overall: 'stale',
  sources: [{
    key: 'daily_prices', label: 'Daily prices', description: 'Stored observations',
    timestamp_basis: 'time', scope: 'daily_observations',
    last_updated: null, fetched_at: null, age_days: null, status: 'unknown', next_sync: null,
    schedule_status: 'running', source_eligibility: 'active',
    worker_heartbeat_at: '2026-11-25T02:58:05Z',
    scheduled_next_run_at: '2026-11-25T02:58:07Z',
    schedule_expires_at: '2026-11-25T02:59:35Z',
  }],
};

const body = () => ({ ...responseBody, sources: responseBody.sources.map((source) => ({ ...source })) });

/** Test seam: one Response stub shape for every canned fetch. */
const okResponse = (payload: unknown) => ({
  ok: true, status: 200, statusText: 'OK',
  headers: new Headers(),
  json: async () => payload,
} as Response);

describe('data source freshness receipt', () => {
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    jest.useFakeTimers({ now: new Date('2026-11-25T02:58:00Z') });
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    jest.useRealTimers();
  });

  it('charges the wait before the first response so an already-due trigger never appears', async () => {
    const pending = Promise.withResolvers<Response>();
    globalThis.fetch = jest.fn(() => pending.promise);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
    const view = render(
      <QueryClientProvider client={client}><DataSourcesHealthPanel /></QueryClientProvider>,
    );

    try {
      await act(async () => {});
      // The response arrives eight seconds after the request started; its own
      // evidence instant is three seconds old by then, past the 02:58:07 trigger.
      await act(async () => { await jest.advanceTimersByTimeAsync(8_000); });
      await act(async () => {
        pending.resolve(okResponse(body()));
        await jest.advanceTimersByTimeAsync(1);
      });

      // The conservative server-clock estimate adds the full eight-second wait.
      expect(screen.queryByText(/Next job-group trigger/)).not.toBeInTheDocument();
      expect(screen.getByText('Scheduler running; next job-group trigger unknown')).toBeInTheDocument();
      expect(screen.getByText(/Worker heartbeat 2026-11-25 02:58 UTC/)).toBeInTheDocument();
      expect(screen.queryByText(/Scheduler evidence (expired|absent)/)).not.toBeInTheDocument();
    } finally {
      view.unmount();
      client.clear();
    }
  });

  it('keeps a trigger and lease valid on arrival without counting server reads twice', async () => {
    const pending = Promise.withResolvers<Response>();
    globalThis.fetch = jest.fn(() => pending.promise);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
    const view = render(
      <QueryClientProvider client={client}><DataSourcesHealthPanel /></QueryClientProvider>,
    );

    try {
      await act(async () => { await jest.advanceTimersByTimeAsync(8_000); });
      await act(async () => {
        pending.resolve(okResponse({
          ...body(), timestamp: '2026-11-25T03:00:08Z', evidence_read_ms: 8_000,
          sources: [{
            ...responseBody.sources[0], worker_heartbeat_at: '2026-11-25T02:58:45Z',
            scheduled_next_run_at: '2026-11-25T03:00:13Z',
            schedule_expires_at: '2026-11-25T03:00:15Z',
          }],
        }));
        await jest.advanceTimersByTimeAsync(1);
      });

      const expired = 'Scheduler evidence expired; current scheduler state unknown';
      expect(screen.getByText(/Next job-group trigger/)).toBeInTheDocument();
      expect(screen.queryByText(expired)).not.toBeInTheDocument();

      await act(async () => { await jest.advanceTimersByTimeAsync(5_000); });
      expect(screen.queryByText(/Next job-group trigger/)).not.toBeInTheDocument();
      expect(screen.getByText('Scheduler running; next job-group trigger unknown')).toBeInTheDocument();

      await act(async () => { await jest.advanceTimersByTimeAsync(2_000); });
      expect(screen.getByText(expired)).toBeInTheDocument();
    } finally {
      view.unmount();
      client.clear();
    }
  });

  it('does not extend the lease when an identical response is refetched', async () => {
    const transport = jest.fn(async () => okResponse(body()));
    globalThis.fetch = transport;
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
    const panel = () => (
      <QueryClientProvider client={client}><DataSourcesHealthPanel /></QueryClientProvider>
    );
    const view = render(panel());

    try {
      await act(async () => { await jest.advanceTimersByTimeAsync(1); });
      expect(screen.getByText(/Next job-group trigger/)).toBeInTheDocument();

      // Past the trigger but inside the worker lease.
      await act(async () => { await jest.advanceTimersByTimeAsync(30_000); });
      expect(screen.queryByText(/Next job-group trigger/)).not.toBeInTheDocument();
      expect(screen.getByText('Scheduler running; next job-group trigger unknown')).toBeInTheDocument();

      // The same payload delivered again must not restart the clock it carries.
      await act(async () => { await client.refetchQueries({ type: 'active' }, { throwOnError: true }); });
      expect(transport).toHaveBeenCalledTimes(2);
      expect(screen.queryByText(/Next job-group trigger/)).not.toBeInTheDocument();

      // Lease expiry still lands on the original schedule, not a new one.
      await act(async () => { await jest.advanceTimersByTimeAsync(66_000); });
      expect(screen.getByText('Scheduler evidence expired; current scheduler state unknown')).toBeInTheDocument();
      expect(screen.queryByText(/Scheduler running/)).not.toBeInTheDocument();
    } finally {
      view.unmount();
      client.clear();
    }
  });
});
