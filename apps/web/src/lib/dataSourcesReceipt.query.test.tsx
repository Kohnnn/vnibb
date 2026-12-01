import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen } from '@testing-library/react';

import { DataSourcesHealthPanel } from '@/components/settings/DataSourcesHealthPanel';
import { getDataSourcesFreshness, type DataSourcesFreshnessResponse } from '@/lib/api';

jest.mock('@/lib/api', () => ({ getDataSourcesFreshness: jest.fn() }));

it('does not revive expired scheduler evidence received while Settings was closed', async () => {
  jest.useFakeTimers({ now: new Date('2026-11-25T02:58:00Z') });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  const transport = jest.mocked(getDataSourcesFreshness);
  const response: DataSourcesFreshnessResponse = {
    timestamp: '2026-11-25T03:00:00Z', overall: 'stale',
    sources: [{
      key: 'daily_prices', label: 'Daily prices', description: 'Stored observations',
      timestamp_basis: 'trade_date', scope: 'daily_observations',
      last_updated: null, fetched_at: null, age_days: null, status: 'unknown', next_sync: null,
      schedule_status: 'running', source_eligibility: 'active',
      worker_heartbeat_at: '2026-11-25T03:00:00Z',
      // The trigger and the worker lease are independent instants; the lease
      // alone decides when this evidence stops attesting the worker.
      scheduled_next_run_at: '2026-11-25T03:00:15Z',
      schedule_expires_at: '2026-11-25T03:00:30Z',
    }],
  };
  let deliver!: (value: DataSourcesFreshnessResponse) => void;
  transport.mockReturnValueOnce(new Promise((resolve) => { deliver = resolve; }));
  transport.mockImplementation(async () => ({ ...response, sources: response.sources.map((source) => ({ ...source })) }));
  const panel = () => render(
    <QueryClientProvider client={client}><DataSourcesHealthPanel /></QueryClientProvider>,
  );

  try {
    const initial = panel();
    expect(transport).toHaveBeenCalledTimes(1);
    initial.unmount();
    await act(async () => { deliver(response); });

    await act(async () => { await jest.advanceTimersByTimeAsync(31_000); });
    jest.setSystemTime(new Date('2026-11-25T02:58:05Z'));
    await act(async () => {
      await client.refetchQueries({ type: 'inactive' }, { throwOnError: true });
    });
    expect(transport).toHaveBeenCalledTimes(2);
    const reopened = panel();
    const expired = 'Scheduler evidence expired; current scheduler state unknown';
    expect(screen.getByText(expired)).toBeInTheDocument();
    expect(screen.queryByText(/Next job-group trigger/)).not.toBeInTheDocument();

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
      await jest.advanceTimersByTimeAsync(1);
    });
    expect(transport).toHaveBeenCalledTimes(3);
    expect(screen.getByText(expired)).toBeInTheDocument();
    expect(screen.queryByText(/Next job-group trigger/)).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Refresh' })).toBeEnabled();
    reopened.unmount();
  } finally {
    client.clear();
    transport.mockReset();
    jest.useRealTimers();
  }
});
