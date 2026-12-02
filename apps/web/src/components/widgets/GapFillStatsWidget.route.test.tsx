import { readFileSync } from 'node:fs';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor } from '@testing-library/react';
import { provenanceLines } from '@/lib/widgetProvenance';
import { getWidgetExportData, type WidgetDataPayload } from '@/lib/widgetRuntime';
import type { EquityHistoricalResponse } from '@/types/equity';
import { GapFillStatsWidget } from './GapFillStatsWidget';

jest.mock('@/lib/env', () => ({ env: { apiUrl: 'https://api.example.test' } }));
jest.mock('@/lib/supabase', () => ({ isSupabaseConfigured: false, supabase: null }));

const fixturePath = process.env.VNIBB_HISTORY_CONTRACT_REPLAY;
const itWithRouteOutput = fixturePath ? it : it.skip;

const MIXED_BASIS_REASON = 'Historical session price basis is unverified or mixed.';

/** The latest payload the widget published to the dashboard wrapper. */
function lastPublish(publish: jest.Mock<void, [WidgetDataPayload]>): WidgetDataPayload {
  const call = publish.mock.lastCall;
  if (!call) throw new Error('widget never published data');
  return call[0];
}

// The same serialized ASGI responses also exercise ATR. Both equity fixtures carry
// `session_basis: "mixed"`, so the trusted admission gate withholds every statistic:
// there is no eligible comparison, gap, fill rate or fill duration to export.
itWithRouteOutput.each(['unresolved', 'replaced'] as const)('withholds exact mixed-basis historical route output: %s', async (kind) => {
  const payloads: Record<'unresolved' | 'replaced' | 'benchmark', EquityHistoricalResponse> = JSON.parse(readFileSync(fixturePath!, 'utf8'));
  const originalFetch = globalThis.fetch;
  const fetchReplay = jest.fn(async () => ({ ok: true, json: async () => payloads[kind] }) as Response);
  globalThis.fetch = fetchReplay;
  const publish = jest.fn<void, [WidgetDataPayload]>();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  try {
    render(<QueryClientProvider client={client}><GapFillStatsWidget symbol="XYZ" onDataChange={publish} /></QueryClientProvider>);

    expect(await screen.findByText('Gap statistics withheld')).toBeInTheDocument();
    expect(screen.queryByText('No qualifying gaps among eligible comparisons')).not.toBeInTheDocument();
    expect(screen.queryByText('Fill rate (resolved)')).not.toBeInTheDocument();
    expect(screen.queryByText('Eligible gaps')).not.toBeInTheDocument();
    // The visible unit-admission summary still discloses the retained exclusion evidence.
    const unitAdmission = kind === 'unresolved'
      ? /Unit admission — excluded rows: 2; replaced dates: 0; unresolved dates: 1/
      : /Unit admission — excluded rows: 2; replaced dates: 1; unresolved dates: 0/;
    expect(screen.getByText(unitAdmission)).toBeInTheDocument();
    // The mixed-basis provenance warning is surfaced visibly, not only in the export.
    expect(screen.getByText(/session price basis mixed: adjusted and unverified prices cannot form one series/)).toBeInTheDocument();

    expect(fetchReplay).toHaveBeenCalledWith(expect.stringContaining('/api/v1/equity/historical?'), expect.anything());
    // The first publish is the loading state; wait for the withheld observation.
    await waitFor(() => expect(provenanceLines(lastPublish(publish).__widgetRuntime?.provenance)).toEqual(
      expect.arrayContaining([['observation_status', 'unavailable']]),
    ));
    expect(getWidgetExportData(lastPublish(publish))).toBeNull();
    const runtime = lastPublish(publish).__widgetRuntime;
    expect(provenanceLines(runtime?.provenance)).toEqual(expect.arrayContaining([
      ['observation_status', 'unavailable'],
      ['admission_reason', MIXED_BASIS_REASON],
      ['source_as_of', '2026-07-31'],
      ['coverage', 'unknown'],
      ['requested_start', '2026-06-08'],
      ['requested_end', '2026-07-31'],
    ]));
    // No statistics exist, so the provenance must not claim zero gap sessions.
    expect(provenanceLines(runtime?.provenance).map(([key]) => key)).not.toContain('gap_sessions');
  } finally {
    globalThis.fetch = originalFetch;
    client.clear();
  }
});

itWithRouteOutput('renders the index-point benchmark as eligible comparisons without a gap rate', async () => {
  const payloads: Record<'unresolved' | 'replaced' | 'benchmark', EquityHistoricalResponse> = JSON.parse(readFileSync(fixturePath!, 'utf8'));
  const originalFetch = globalThis.fetch;
  const fetchReplay = jest.fn(async () => ({ ok: true, json: async () => payloads.benchmark }) as Response);
  globalThis.fetch = fetchReplay;
  const publish = jest.fn<void, [WidgetDataPayload]>();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  try {
    // The fixture rows are VNINDEX bars; the widget renders the requested symbol.
    render(<QueryClientProvider client={client}><GapFillStatsWidget symbol="VNINDEX" onDataChange={publish} /></QueryClientProvider>);

    expect(await screen.findByText('No qualifying gaps among eligible comparisons')).toBeInTheDocument();
    expect(screen.getByText('1Y • 0.5%+ gaps')).toBeInTheDocument();
    expect(screen.getByText(/39 eligible comparisons · 0 excluded · First\/last eligible openings: 2026-06-09 to 2026-07-31/)).toBeInTheDocument();
    expect(screen.getByText(/40\/40 expected trading sessions usable/)).toBeInTheDocument();
    // Zero observed gaps is a real count; the rate, average duration and direction rates stay absent.
    expect(screen.getByText('Eligible gaps')).toBeInTheDocument();
    expect(screen.getByText('Fill rate (resolved)')).toBeInTheDocument();
    expect(screen.getByText('0 filled · 0 unfilled · 0 censored')).toBeInTheDocument();
    expect(screen.getAllByText('n/a')).toHaveLength(4);
    expect(screen.queryByText(/Filled:/)).not.toBeInTheDocument();

    expect(fetchReplay).toHaveBeenCalledWith(expect.stringContaining('/api/v1/equity/historical?'), expect.anything());
    await waitFor(() => expect(getWidgetExportData(lastPublish(publish))).toMatchObject({
      eligibleComparisons: 39, excludedComparisons: 0, comparisonStart: '2026-06-09', comparisonEnd: '2026-07-31',
      gaps: 0, filledGaps: 0, unfilledGaps: 0, censoredGaps: 0, resolvedGaps: 0,
      fillRatePct: null, avgFillTradingSessions: null, followUpTradingSessions: 20,
    }));
    const runtime = lastPublish(publish).__widgetRuntime;
    expect(runtime?.provenance).toMatchObject({
      observationStatus: 'available', coverage: 'complete', updatedAt: '2026-07-31',
      coverageDetail: {
        requestedStart: '2026-06-08', requestedEnd: '2026-07-31',
        observedStart: '2026-06-08', observedEnd: '2026-07-31',
        requestedSessions: 40, observedSessions: 40, gapSessions: 0, calendarVerified: true,
      },
      units: 'index_points prices; percentages and trading sessions',
    });
    expect(runtime?.provenance?.basis).toMatch(/^Index points \(adjustment not applicable\)/);
    const benchmarkLines = provenanceLines(runtime?.provenance).map(([key]) => key);
    // Index points carry no adjustment, so no adjustment mode is claimed.
    expect(benchmarkLines).not.toContain('adjustment_mode');
    expect(runtime?.requestScope).toEqual({ symbol: 'VNINDEX' });
    expect(provenanceLines(runtime?.provenance)).toEqual(expect.arrayContaining([
      ['observation_status', 'available'], ['source_as_of', '2026-07-31'],
      ['coverage', 'complete'], ['gap_sessions', '0'], ['requested_sessions', '40'], ['observed_sessions', '40'],
    ]));
    expect(provenanceLines(runtime?.provenance)).toEqual(expect.arrayContaining([['calendar_verified', 'true']]));
  } finally {
    globalThis.fetch = originalFetch;
    client.clear();
  }
});
