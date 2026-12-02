import { useState } from 'react';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import MatrixWidget from './MatrixWidget';
import { MaximizedWidgetPortal } from './MaximizedWidgetPortal';
import { MatrixInspector } from './matrix/MatrixInspector';
import { matrixApi } from '@/lib/matrix';
import { APIError, fetchAPI } from '@/lib/api';
import { supabase } from '@/lib/supabase';
import type { MatrixEvidence, MatrixPreparation, MatrixSnapshot } from '@/types/matrix';

let mockUser: { id: string; provider: string } | null = null;
const mockUpdateWidget = jest.fn();
const mockState: { dashboards: { id: string; tabs: { id: string; widgets: { id: string; config: Record<string, unknown> }[] }[] }[] } = { dashboards: [{ id: 'dashboard', tabs: [{ id: 'tab', widgets: [{ id: 'matrix', config: {} }] }] }] };
jest.mock('@/contexts/AuthContext', () => ({ useAuth: () => ({ user: mockUser }) }));
jest.mock('@/contexts/DashboardContext', () => ({ useDashboard: () => ({ state: mockState, updateWidget: mockUpdateWidget }) }));
jest.mock('@/lib/env', () => ({ env: { apiUrl: 'https://api.example.test' } }));
jest.mock('@/lib/supabase', () => ({ isSupabaseConfigured: true, supabase: { auth: { getSession: jest.fn() } } }));
jest.mock('@/lib/api', () => ({ ...jest.requireActual('@/lib/api'), fetchAPI: jest.fn() }));

const snapshot: MatrixSnapshot = {
  schema_version: 'matrix-v1', matrix_id: 'matrix-1', snapshot_id: 'snapshot-1', revision: 'revision-1', created_at: '2025-12-31T00:00:00Z', synthetic: true,
  anchor_symbol: 'FPT', playbook_id: 'nonfinancial', definition_revision: 'definition-1', period: '2025', period_type: 'year',
  entities: [{ entity_id: 'FPT', symbol: 'FPT', name: 'FPT Company', sector: 'Technology' }, { entity_id: 'CMG', symbol: 'CMG', name: 'CMC Company', sector: 'Technology' }],
  dimensions: [{ dimension_id: 'profit', label: 'Profit quality', question: 'Is profit supported?', output_type: 'table', source_scope: 'Stored statements', definition_revision: 'definition-1' }],
  cells: ['FPT', 'CMG'].map((entity_id) => ({ result_id: `result-${entity_id}`, entity_id, dimension_id: 'profit', result_revision: 'revision-1', state: 'supported', payload: { kind: 'table', metrics: [{ key: 'profit', label: 'Profit', value: '9007199254740993.125', display: '9,007,199,254,740,993.125 VND', unit: 'VND', period: '2025', as_of: null, basis: 'Consolidated', evidence_ids: ['observation-1'] }] }, evidence_ids: ['observation-1'], basis: 'Consolidated', limitations: [], review_state: 'unreviewed' })),
  limitations: ['Stored observations, not original filings.'],
};

const originalFetch = globalThis.fetch;
afterEach(() => { globalThis.fetch = originalFetch; });

beforeEach(() => {
  mockUser = null;
  jest.restoreAllMocks();
  mockUpdateWidget.mockClear();
  jest.mocked(fetchAPI).mockReset();
  jest.spyOn(matrixApi, 'playbooks').mockResolvedValue([{ playbook_id: 'nonfinancial', label: 'Nonfinancial', description: 'Stored classification required.', definition_revision: 'definition-1', dimensions: snapshot.dimensions }]);
  jest.spyOn(matrixApi, 'fixture').mockResolvedValue(snapshot);
  jest.spyOn(matrixApi, 'prepare').mockResolvedValue({ anchor_symbol: 'FPT', playbook_id: 'nonfinancial', symbols: ['FPT', 'CMG'], peer_basis: 'Same stored industry', periods: ['2025'], periods_by_symbol: { FPT: { year: ['2025'], quarter: ['2025-Q2'] }, CMG: { year: ['2025'], quarter: ['2025-Q2'] } }, period_type: 'year', limitations: [] });
  jest.spyOn(matrixApi, 'periods').mockImplementation(async (anchor, symbols) => {
    if (symbols.includes('XYZ')) throw new Error('Every selected company must have an active stored company record');
    return { anchor_symbol: anchor, playbook_id: 'nonfinancial', periods_by_symbol: Object.fromEntries(symbols.map((item) => [item, { year: ['2025'], quarter: ['2025-Q2'] }])) };
  });
  jest.spyOn(matrixApi, 'create').mockResolvedValue({ ...snapshot, synthetic: false });
  jest.spyOn(matrixApi, 'evidence').mockResolvedValue([]);
  jest.spyOn(matrixApi, 'selection');
});

it.each(['evidence', 'review', 'selection'] as const)('removes a displayed packet on a quarantine 409 from %s and permits explicit recreation', async (operation) => {
  mockUser = { id: 'owner-a', provider: 'supabase' };
  const realApi: { fetchAPI: typeof fetchAPI } = jest.requireActual('@/lib/api');
  jest.mocked(fetchAPI).mockImplementation(realApi.fetchAPI);
  jest.mocked(supabase!.auth.getSession).mockResolvedValue({ data: { session: { access_token: 'session-token' } }, error: null } as never);
  const message = 'This saved Matrix snapshot contains sector values without verified original evidence. Recreate a new revision or revoke the affected snapshot before continuing.';
  const network = jest.fn().mockResolvedValue({
    ok: false, status: 409, statusText: 'Conflict',
    json: async () => ({ code: 'matrix_snapshot_evidence_unverified', message, snapshot_ids: ['snapshot-1'], matrix_id: 'matrix-1' }),
  });
  globalThis.fetch = network;
  if (operation === 'evidence') jest.mocked(matrixApi.evidence).mockRestore();
  if (operation === 'selection') jest.mocked(matrixApi.selection).mockRestore();
  render(<MatrixWidget id="matrix" symbol="FPT" />);
  fireEvent.click(screen.getByRole('button', { name: 'Prepare peer scope' }));
  await waitFor(() => expect(screen.getByRole('button', { name: 'Create snapshot' })).toBeEnabled());
  fireEvent.click(screen.getByRole('button', { name: 'Create snapshot' }));
  expect(await screen.findAllByText('9,007,199,254,740,993.125 VND')).toHaveLength(2);
  if (operation === 'selection') {
    fireEvent.click(screen.getByRole('checkbox', { name: 'Select FPT Profit quality' }));
    fireEvent.click(screen.getByRole('button', { name: 'Follow up in VniAgent' }));
  } else {
    fireEvent.click(screen.getByRole('button', { name: 'Inspect FPT Profit quality' }));
    fireEvent.click(screen.getByRole('tab', { name: operation === 'evidence' ? 'Evidence' : 'Review' }));
    if (operation === 'review') fireEvent.click(screen.getByRole('button', { name: 'Mark reviewed' }));
  }
  expect(await screen.findByRole('alert')).toHaveTextContent('without verified original evidence');
  expect(screen.getByRole('alert')).toHaveFocus();
  expect(screen.queryByRole('table', { name: 'Company research Matrix' })).not.toBeInTheDocument();
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  expect(screen.queryByText('9,007,199,254,740,993.125 VND')).not.toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Revoke snapshot…' })).toBeEnabled();
  expect(screen.getByRole('button', { name: 'Create new revision' })).toBeEnabled();
  expect(matrixApi.create).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole('button', { name: 'Create new revision' }));
  await waitFor(() => expect(matrixApi.create).toHaveBeenCalledWith(expect.objectContaining({ matrix_id: 'matrix-1' })));
  expect(network).toHaveBeenCalledTimes(1);
});

it.each(['close inspector', 'switch tabs'])('clears the current snapshot when evidence reports quarantine after %s', async (action) => {
  mockUser = { id: 'owner-a', provider: 'supabase' };
  const pending = Promise.withResolvers<MatrixEvidence[]>();
  jest.mocked(matrixApi.evidence).mockReturnValue(pending.promise);
  render(<MatrixWidget id="matrix" symbol="FPT" />);
  fireEvent.click(screen.getByRole('button', { name: 'Prepare peer scope' }));
  await waitFor(() => expect(screen.getByRole('button', { name: 'Create snapshot' })).toBeEnabled());
  fireEvent.click(screen.getByRole('button', { name: 'Create snapshot' }));
  fireEvent.click(await screen.findByRole('button', { name: 'Inspect FPT Profit quality' }));
  fireEvent.click(screen.getByRole('tab', { name: 'Evidence' }));
  if (action === 'close inspector') fireEvent.click(screen.getByRole('button', { name: 'Close inspector' }));
  else fireEvent.click(screen.getByRole('tab', { name: 'Result' }));
  await act(async () => {
    pending.reject(new APIError('Sector values lack verified original evidence.', 409, 'Conflict', { code: 'matrix_snapshot_evidence_unverified', snapshot_ids: ['snapshot-1'], matrix_id: 'matrix-1' }));
    await pending.promise.catch(() => undefined);
  });
  expect(screen.getByRole('alert')).toHaveTextContent('verified original evidence');
  expect(screen.queryByRole('table', { name: 'Company research Matrix' })).not.toBeInTheDocument();
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  expect(screen.queryByText('9,007,199,254,740,993.125 VND')).not.toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Create new revision' })).toBeEnabled();
  expect(matrixApi.create).toHaveBeenCalledTimes(1);
});

it.each([
  ['opening a different snapshot', 'safe-snapshot'],
  ['reopening the same snapshot', snapshot.snapshot_id],
])('ignores quarantine from an earlier evidence request after %s', async (_action, openedId) => {
  mockUser = { id: 'owner-a', provider: 'supabase' };
  mockState.dashboards[0].tabs[0].widgets[0].config = { matrixView: { snapshotRefs: [openedId] } };
  const pending = Promise.withResolvers<MatrixEvidence[]>();
  jest.mocked(matrixApi.evidence).mockReturnValue(pending.promise);
  const owned = { ...snapshot, synthetic: false };
  jest.mocked(matrixApi.create).mockResolvedValue(owned);
  jest.spyOn(matrixApi, 'snapshot').mockResolvedValue(openedId === owned.snapshot_id ? owned : { ...owned, snapshot_id: openedId });
  try {
    render(<MatrixWidget id="matrix" symbol="FPT" />);
    fireEvent.click(screen.getByRole('button', { name: 'Prepare peer scope' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Create snapshot' })).toBeEnabled());
    fireEvent.click(screen.getByRole('button', { name: 'Create snapshot' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Inspect FPT Profit quality' }));
    fireEvent.click(screen.getByRole('tab', { name: 'Evidence' }));
    fireEvent.click(screen.getByRole('button', { name: 'Close inspector' }));
    fireEvent.change(screen.getByLabelText('Saved snapshot reference'), { target: { value: openedId } });
    fireEvent.click(screen.getByRole('button', { name: 'Open saved' }));
    const snapshotLabel = `Snapshot ${openedId} · revision ${owned.revision}`;
    expect(await screen.findByText(snapshotLabel)).toBeInTheDocument();
    expect(matrixApi.snapshot).toHaveBeenCalledWith(openedId);
    await act(async () => {
      pending.reject(new APIError('Sector values lack verified original evidence.', 409, 'Conflict', { code: 'matrix_snapshot_evidence_unverified', snapshot_ids: ['snapshot-1'], matrix_id: 'matrix-1' }));
      await pending.promise.catch(() => undefined);
    });
    expect(screen.getByRole('table', { name: 'Company research Matrix' })).toBeInTheDocument();
    expect(screen.getByText(snapshotLabel)).toBeInTheDocument();
    expect(screen.getAllByText('9,007,199,254,740,993.125 VND')).toHaveLength(2);
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  } finally {
    mockState.dashboards[0].tabs[0].widgets[0].config = {};
  }
});

it('opens a saved reference, explains a 409, and permits an explicit revoke without losing safe references', async () => {
  mockUser = { id: 'owner-a', provider: 'supabase' };
  mockState.dashboards[0].tabs[0].widgets[0].config = { matrixView: { snapshotRefs: ['snapshot-1', 'safe-snapshot'] } };
  const realApi: { fetchAPI: typeof fetchAPI } = jest.requireActual('@/lib/api');
  jest.mocked(fetchAPI).mockImplementation(realApi.fetchAPI);
  jest.mocked(supabase!.auth.getSession).mockResolvedValue({ data: { session: { access_token: 'session-token' } }, error: null } as never);
  const network = jest.fn().mockResolvedValue({ ok: false, status: 409, statusText: 'Conflict', json: async () => ({ code: 'matrix_snapshot_evidence_unverified', message: 'Sector values lack verified original evidence. Recreate a new revision or revoke the affected snapshot.', snapshot_ids: ['snapshot-1'], matrix_id: 'matrix-1' }) });
  globalThis.fetch = network;
  jest.spyOn(matrixApi, 'revoke').mockResolvedValue({ revoked: true });
  try {
    render(<MatrixWidget id="matrix" symbol="FPT" />);
    fireEvent.click(screen.getByRole('button', { name: 'Open saved' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('verified original evidence');
    expect(screen.getByRole('option', { name: 'safe-snapshot' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Create new revision' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Prepare peer scope' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Create new revision' })).toBeEnabled());
    expect(matrixApi.create).not.toHaveBeenCalled();
    expect(matrixApi.revoke).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Revoke snapshot…' }));
    fireEvent.click(screen.getByRole('button', { name: 'Confirm revoke' }));
    await waitFor(() => expect(matrixApi.revoke).toHaveBeenCalledWith('snapshot-1'));
    expect(mockUpdateWidget.mock.calls.at(-1)?.[3].config.matrixView.snapshotRefs).toEqual(['safe-snapshot']);
    expect(network).toHaveBeenCalledTimes(1);
  } finally {
    mockState.dashboards[0].tabs[0].widgets[0].config = {};
  }
});

it('keeps result selection stable when filtering and never creates research through view controls', async () => {
  render(<MatrixWidget id="matrix" symbol="FPT" />);
  expect(matrixApi.fixture).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: 'Explore synthetic fixture' }));
  await screen.findByRole('table', { name: 'Company research Matrix' });
  fireEvent.click(screen.getByRole('checkbox', { name: 'Select FPT Profit quality' }));
  fireEvent.change(screen.getByLabelText('Filter companies'), { target: { value: 'CMG' } });
  expect(screen.getByText('1 hidden by view')).toBeInTheDocument();
  fireEvent.change(screen.getByLabelText('Company order'), { target: { value: 'reverse' } });
  fireEvent.change(screen.getByLabelText('Density'), { target: { value: 'compact' } });
  fireEvent.change(screen.getByLabelText('Filter companies'), { target: { value: '' } });
  expect(screen.getByRole('checkbox', { name: 'Select FPT Profit quality' })).toBeChecked();
  expect(screen.getAllByText('9,007,199,254,740,993.125 VND')).toHaveLength(2);
  expect(matrixApi.create).not.toHaveBeenCalled();
  expect(matrixApi.selection).not.toHaveBeenCalled();
  expect(screen.getByRole('button', { name: 'Copy request' })).toBeDisabled();
  const persisted = mockUpdateWidget.mock.calls.at(-1)?.[3].config.matrixView;
  expect(persisted).not.toHaveProperty('cells');
  expect(JSON.stringify(persisted)).not.toContain('9,007,199');
});

it('offers latest common year on shortlist edits and independent common quarters', async () => {
  mockUser = { id: 'owner-a', provider: 'supabase' };
  jest.spyOn(matrixApi, 'prepare').mockResolvedValue({
    anchor_symbol: 'FPT', playbook_id: 'nonfinancial', symbols: ['FPT', 'CMG', 'ABC'], peer_basis: 'Same stored industry',
    periods: ['2024'], period_type: 'year', limitations: [], periods_by_symbol: {
      FPT: { year: ['2025', '2024'], quarter: ['2025-Q2', '2025-Q1'] },
      CMG: { year: ['2025', '2024'], quarter: ['2025-Q2', '2025-Q1'] },
      ABC: { year: ['2024'], quarter: ['2025-Q1'] },
    },
  });
  jest.spyOn(matrixApi, 'periods').mockResolvedValue({ anchor_symbol: 'FPT', playbook_id: 'nonfinancial', periods_by_symbol: {
    FPT: { year: ['2025', '2024'], quarter: ['2025-Q2', '2025-Q1'] },
    CMG: { year: ['2025', '2024'], quarter: ['2025-Q2', '2025-Q1'] },
  } });
  render(<MatrixWidget id="matrix" symbol="FPT" />);
  fireEvent.click(screen.getByRole('button', { name: 'Prepare peer scope' }));
  await waitFor(() => expect(screen.getByLabelText('Year')).toHaveValue('2024'));
  fireEvent.change(screen.getByLabelText('Companies · maximum 10'), { target: { value: 'FPT, CMG' } });
  await waitFor(() => expect(screen.getByLabelText('Year')).toHaveValue('2025'));
  expect(screen.getByRole('button', { name: 'Create snapshot' })).toBeEnabled();
  fireEvent.click(screen.getByRole('button', { name: 'Create snapshot' }));
  await waitFor(() => expect(matrixApi.create).toHaveBeenCalledWith(expect.objectContaining({ symbols: ['FPT', 'CMG'], period: '2025', period_type: 'year' })));
  fireEvent.change(screen.getByLabelText('Companies · maximum 10'), { target: { value: 'FPT, CMG, ABC' } });
  fireEvent.change(screen.getByLabelText('Period basis'), { target: { value: 'quarter' } });
  expect(screen.getByLabelText('Year')).toHaveValue('2025');
  expect(screen.getByLabelText('Quarter')).toHaveValue('2025-Q1');
  expect(screen.getByRole('button', { name: 'Create snapshot' })).toBeEnabled();
  fireEvent.click(screen.getByRole('button', { name: 'Create snapshot' }));
  await waitFor(() => expect(matrixApi.create).toHaveBeenLastCalledWith(expect.objectContaining({ symbols: ['FPT', 'CMG', 'ABC'], period: '2025-Q1', period_type: 'quarter' })));
  expect(matrixApi.prepare).toHaveBeenCalledTimes(1);
});

it('retains a selected common period on shortlist edits and never offers absent periods', async () => {
  mockUser = { id: 'owner-a', provider: 'supabase' };
  jest.spyOn(matrixApi, 'prepare').mockResolvedValue({
    anchor_symbol: 'FPT', playbook_id: 'nonfinancial', symbols: ['FPT', 'CMG', 'ABC'], peer_basis: 'Same stored industry',
    periods: ['2024', '2023'], period_type: 'year', limitations: [], periods_by_symbol: {
      FPT: { year: ['2025', '2024', '2023'], quarter: ['2025-Q2', '2025-Q1'] },
      CMG: { year: ['2025', '2024', '2023'], quarter: ['2025-Q2', '2025-Q1'] },
      ABC: { year: ['2024', '2023'], quarter: ['2025-Q1'] },
    },
  });
  jest.spyOn(matrixApi, 'periods').mockImplementation(async (anchor, symbols) => {
    if (symbols.includes('XYZ')) throw new Error('Unknown company');
    return { anchor_symbol: anchor, playbook_id: 'nonfinancial', periods_by_symbol: Object.fromEntries(symbols.map((item) => [item, { year: ['2025', '2024', '2023'], quarter: ['2025-Q2', '2025-Q1'] }])) };
  });
  render(<MatrixWidget id="matrix" symbol="FPT" />);
  fireEvent.click(screen.getByRole('button', { name: 'Prepare peer scope' }));
  await waitFor(() => expect(screen.getByLabelText('Year')).toHaveValue('2024'));
  fireEvent.change(screen.getByLabelText('Year'), { target: { value: '2023' } });
  fireEvent.change(screen.getByLabelText('Companies · maximum 10'), { target: { value: 'FPT, CMG' } });
  await waitFor(() => expect(screen.getByLabelText('Year')).toHaveValue('2023'));
  fireEvent.change(screen.getByLabelText('Companies · maximum 10'), { target: { value: 'FPT, XYZ' } });
  // Settle the rejected availability request inside act: its catch calls
  // setAvailability/setPeriodError, which would otherwise flush as a warning.
  await waitFor(() => expect(matrixApi.periods).toHaveBeenLastCalledWith('FPT', ['FPT', 'XYZ']));
  expect(screen.getByLabelText('Year')).toHaveValue('');
  expect(screen.getByRole('button', { name: 'Create snapshot' })).toBeDisabled();
  expect(matrixApi.prepare).toHaveBeenCalledTimes(1);
});

it('enables a stored common quarter when no annual year is shared', async () => {
  mockUser = { id: 'owner-a', provider: 'supabase' };
  jest.spyOn(matrixApi, 'prepare').mockResolvedValue({
    anchor_symbol: 'FPT', playbook_id: 'nonfinancial', symbols: ['FPT', 'CMG'], peer_basis: 'Same stored industry',
    periods: [], period_type: 'year', limitations: [], periods_by_symbol: {
      FPT: { year: ['2025'], quarter: ['2025-Q2', '2025-Q1'] },
      CMG: { year: ['2024'], quarter: ['2025-Q1'] },
    },
  });
  render(<MatrixWidget id="matrix" symbol="FPT" />);
  fireEvent.click(screen.getByRole('button', { name: 'Prepare peer scope' }));
  await waitFor(() => expect(screen.getByLabelText('Year')).toHaveValue(''));
  expect(screen.getByRole('button', { name: 'Create snapshot' })).toBeDisabled();
  fireEvent.change(screen.getByLabelText('Period basis'), { target: { value: 'quarter' } });
  expect(screen.getByLabelText('Year')).toHaveValue('2025');
  expect(screen.getByLabelText('Quarter')).toHaveValue('2025-Q1');
  expect(screen.queryByRole('option', { name: 'Q2' })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Create snapshot' }));
  await waitFor(() => expect(matrixApi.create).toHaveBeenCalledWith(expect.objectContaining({ period: '2025-Q1', period_type: 'quarter' })));
});

it('authorizes a manually added eleventh eligible peer for annual and quarter creation', async () => {
  mockUser = { id: 'owner-a', provider: 'supabase' };
  const proposed = ['FPT', ...Array.from({ length: 9 }, (_, index) => `P${index}`)];
  jest.spyOn(matrixApi, 'prepare').mockResolvedValue({ anchor_symbol: 'FPT', playbook_id: 'nonfinancial', symbols: proposed, peer_basis: 'Stored peers', periods: [], period_type: 'year', limitations: [], periods_by_symbol: Object.fromEntries(proposed.map((item) => [item, { year: ['2024'], quarter: ['2024-Q1'] }])) });
  jest.spyOn(matrixApi, 'periods').mockImplementation(async (anchor, selected) => ({ anchor_symbol: anchor, playbook_id: 'nonfinancial', periods_by_symbol: Object.fromEntries(selected.map((item) => [item, { year: ['2025'], quarter: ['2025-Q2'] }])) }));
  render(<MatrixWidget id="matrix" symbol="FPT" />);
  fireEvent.click(screen.getByRole('button', { name: 'Prepare peer scope' }));
  await screen.findByText('Stored peers');
  fireEvent.change(screen.getByLabelText('Companies · maximum 10'), { target: { value: 'FPT, P9' } });
  expect(screen.getByRole('button', { name: 'Create snapshot' })).toBeDisabled();
  await waitFor(() => expect(screen.getByLabelText('Year')).toHaveValue('2025'));
  fireEvent.click(screen.getByRole('button', { name: 'Create snapshot' }));
  await waitFor(() => expect(matrixApi.create).toHaveBeenCalledWith(expect.objectContaining({ symbols: ['FPT', 'P9'], period: '2025' })));
  fireEvent.change(screen.getByLabelText('Period basis'), { target: { value: 'quarter' } });
  expect(screen.getByLabelText('Quarter')).toHaveValue('2025-Q2');
  fireEvent.click(screen.getByRole('button', { name: 'Create snapshot' }));
  await waitFor(() => expect(matrixApi.create).toHaveBeenLastCalledWith(expect.objectContaining({ symbols: ['FPT', 'P9'], period: '2025-Q2' })));
  expect(matrixApi.periods).toHaveBeenCalledWith('FPT', ['FPT', 'P9']);
});

it('ignores an obsolete edited shortlist response and keeps ineligible peers blocked', async () => {
  mockUser = { id: 'owner-a', provider: 'supabase' };
  const pending = Promise.withResolvers<{ anchor_symbol: string; playbook_id: string; periods_by_symbol: Record<string, { year: string[]; quarter: string[] }> }>();
  jest.spyOn(matrixApi, 'periods').mockImplementation((_anchor, selected) => selected.includes('BANK') ? pending.promise : Promise.reject(new Error('Unknown company')));
  render(<MatrixWidget id="matrix" symbol="FPT" />);
  fireEvent.click(screen.getByRole('button', { name: 'Prepare peer scope' }));
  await screen.findByText('Same stored industry');
  fireEvent.change(screen.getByLabelText('Companies · maximum 10'), { target: { value: 'FPT, BANK' } });
  await waitFor(() => expect(matrixApi.periods).toHaveBeenCalledWith('FPT', ['FPT', 'BANK']));
  fireEvent.change(screen.getByLabelText('Companies · maximum 10'), { target: { value: 'FPT, UNKNOWN' } });
  await act(async () => pending.resolve({ anchor_symbol: 'FPT', playbook_id: 'nonfinancial', periods_by_symbol: { FPT: { year: ['2025'], quarter: ['2025-Q2'] }, BANK: { year: ['2025'], quarter: ['2025-Q2'] } } }));
  await screen.findByText('Unknown company');
  expect(screen.getByLabelText('Year')).toHaveValue('');
  expect(screen.getByRole('button', { name: 'Create snapshot' })).toBeDisabled();
});


it.each([
  ['companies', 'Companies · maximum 10', 'FPT, NEW'],
  ['playbook', 'Sector playbook', 'banking'],
])('keeps a manual %s edit when the first peer preparation finishes', async (_field, label, value) => {
  const pending = Promise.withResolvers<MatrixPreparation>();
  jest.spyOn(matrixApi, 'prepare').mockReturnValue(pending.promise);
  jest.spyOn(matrixApi, 'playbooks').mockResolvedValue([
    { playbook_id: 'nonfinancial', label: 'Nonfinancial', description: 'Stored classification required.', definition_revision: 'definition-1', dimensions: snapshot.dimensions },
    { playbook_id: 'banking', label: 'Banking', description: 'Bank-specific research questions.', definition_revision: 'definition-2', dimensions: snapshot.dimensions },
  ]);
  render(<MatrixWidget id="matrix" symbol="FPT" />);
  await screen.findByRole('option', { name: 'Banking' });
  fireEvent.click(screen.getByRole('button', { name: 'Prepare peer scope' }));
  expect(matrixApi.prepare).toHaveBeenCalledWith('FPT');
  expect(screen.getByRole('button', { name: 'Prepare peer scope' })).toBeDisabled();
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
  expect(screen.getByLabelText(label)).toHaveValue(value);
  await act(async () => {
    pending.resolve({
      anchor_symbol: 'FPT', playbook_id: 'nonfinancial', symbols: ['FPT', 'CMG'], peer_basis: 'Old stored peers',
      periods: ['2025'], period_type: 'year', limitations: [], periods_by_symbol: {
        FPT: { year: ['2025'], quarter: [] }, CMG: { year: ['2025'], quarter: [] },
      },
    });
    await pending.promise;
  });
  expect(screen.getByRole('button', { name: 'Prepare peer scope' })).toBeEnabled();
  expect(screen.getByLabelText(label)).toHaveValue(value);
  expect(matrixApi.prepare).toHaveBeenCalledTimes(1);
});

it.each([
  ['anchor', 'Anchor company', 'CMG'],
  ['companies', 'Companies · maximum 10', 'FPT, NEW'],
  ['playbook', 'Sector playbook', 'banking'],
])('ignores an obsolete preparation error after a %s edit but shows a current failure', async (_field, label, value) => {
  const pending = Promise.withResolvers<MatrixPreparation>();
  jest.spyOn(matrixApi, 'prepare')
    .mockReturnValueOnce(pending.promise)
    .mockRejectedValueOnce(new Error('Current peer preparation failed'));
  jest.spyOn(matrixApi, 'playbooks').mockResolvedValue([
    { playbook_id: 'nonfinancial', label: 'Nonfinancial', description: 'Stored classification required.', definition_revision: 'definition-1', dimensions: snapshot.dimensions },
    { playbook_id: 'banking', label: 'Banking', description: 'Bank-specific research questions.', definition_revision: 'definition-2', dimensions: snapshot.dimensions },
  ]);
  render(<MatrixWidget id="matrix" symbol="FPT" />);
  await screen.findByRole('option', { name: 'Banking' });
  fireEvent.click(screen.getByRole('button', { name: 'Prepare peer scope' }));
  expect(screen.getByRole('button', { name: 'Prepare peer scope' })).toBeDisabled();
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
  await act(async () => {
    pending.reject(new Error('Obsolete peer preparation failed'));
    await pending.promise.catch(() => undefined);
  });
  expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  expect(screen.queryByText('Working on your explicit request…')).not.toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Prepare peer scope' })).toBeEnabled();
  expect(screen.getByLabelText(label)).toHaveValue(value);
  fireEvent.click(screen.getByRole('button', { name: 'Prepare peer scope' }));
  expect(await screen.findByRole('alert')).toHaveTextContent('Current peer preparation failed');
  expect(screen.queryByText('Working on your explicit request…')).not.toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Prepare peer scope' })).toBeEnabled();
});

it('keeps edited shortlist and selected year when preparing the same anchor again', async () => {
  mockUser = { id: 'owner-a', provider: 'supabase' };
  jest.spyOn(matrixApi, 'prepare').mockResolvedValue({ anchor_symbol: 'FPT', playbook_id: 'nonfinancial', symbols: ['FPT', 'CMG'], peer_basis: 'Stored peers', periods: ['2025', '2024'], period_type: 'year', limitations: [], periods_by_symbol: {
    FPT: { year: ['2025', '2024'], quarter: [] }, CMG: { year: ['2025', '2024'], quarter: [] },
  } });
  jest.spyOn(matrixApi, 'periods').mockResolvedValue({ anchor_symbol: 'FPT', playbook_id: 'nonfinancial', periods_by_symbol: { FPT: { year: ['2025', '2024'], quarter: [] }, NEW: { year: ['2025', '2024'], quarter: [] } } });
  render(<MatrixWidget id="matrix" symbol="FPT" />);
  fireEvent.click(screen.getByRole('button', { name: 'Prepare peer scope' }));
  await waitFor(() => expect(screen.getByLabelText('Year')).toHaveValue('2025'));
  fireEvent.change(screen.getByLabelText('Companies · maximum 10'), { target: { value: 'FPT, NEW' } });
  await waitFor(() => expect(screen.getByRole('button', { name: 'Create snapshot' })).toBeEnabled());
  fireEvent.change(screen.getByLabelText('Year'), { target: { value: '2024' } });
  fireEvent.click(screen.getByRole('button', { name: 'Prepare peer scope' }));
  await waitFor(() => expect(matrixApi.prepare).toHaveBeenCalledTimes(2));
  expect(screen.getByLabelText('Companies · maximum 10')).toHaveValue('FPT, NEW');
  expect(screen.getByLabelText('Year')).toHaveValue('2024');
});


it('drops a pending owned snapshot when the authenticated account changes', async () => {
  mockUser = { id: 'owner-a', provider: 'supabase' };
  const { promise, resolve: resolveCreate } = Promise.withResolvers<MatrixSnapshot>();
  jest.spyOn(matrixApi, 'create').mockReturnValue(promise);
  const { rerender } = render(<MatrixWidget id="matrix" symbol="FPT" />);
  fireEvent.click(screen.getByRole('button', { name: 'Prepare peer scope' }));
  await waitFor(() => expect(screen.getByRole('button', { name: 'Create snapshot' })).toBeEnabled());
  fireEvent.click(screen.getByRole('button', { name: 'Create snapshot' }));
  mockUser = { id: 'owner-b', provider: 'supabase' };
  rerender(<MatrixWidget id="matrix" symbol="FPT" />);
  await act(async () => { resolveCreate({ ...snapshot, synthetic: false }); });
  expect(screen.queryByRole('table', { name: 'Company research Matrix' })).not.toBeInTheDocument();
  expect(mockUpdateWidget).not.toHaveBeenCalled();
});

it('requires verified auth for creation and restores focus after evidence inspection', async () => {
  mockUser = { id: 'dev-admin', provider: 'dev' };
  render(<MatrixWidget id="matrix" symbol="FPT" />);
  fireEvent.click(screen.getByRole('button', { name: 'Prepare peer scope' }));
  await screen.findByText('Same stored industry');
  expect(screen.getByRole('button', { name: 'Create snapshot' })).toBeDisabled();
  fireEvent.click(screen.getByRole('button', { name: 'Explore synthetic fixture' }));
  const result = await screen.findByRole('button', { name: 'Inspect FPT Profit quality' });
  result.focus(); fireEvent.click(result);
  fireEvent.click(screen.getByRole('tab', { name: 'Evidence' }));
  await screen.findByText('No evidence retained. See basis and limitations.');
  fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' });
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  expect(result).toHaveFocus();
});

it('removes owned content and ignores in-flight evidence after revocation', async () => {
  mockUser = { id: 'owner-a', provider: 'supabase' };
  const { promise, resolve } = Promise.withResolvers<[]>();
  jest.spyOn(matrixApi, 'evidence').mockReturnValue(promise);
  render(<MatrixWidget id="matrix" symbol="FPT" />);
  fireEvent.click(screen.getByRole('button', { name: 'Prepare peer scope' }));
  await waitFor(() => expect(screen.getByRole('button', { name: 'Create snapshot' })).toBeEnabled());
  fireEvent.click(screen.getByRole('button', { name: 'Create snapshot' }));
  fireEvent.click(await screen.findByRole('button', { name: 'Inspect FPT Profit quality' }));
  fireEvent.click(screen.getByRole('tab', { name: 'Evidence' }));
  act(() => window.dispatchEvent(new CustomEvent('vnibb:matrix-revoked', { detail: { snapshot_id: snapshot.snapshot_id } })));
  await act(async () => resolve([]));
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  expect(screen.queryByText('9,007,199,254,740,993.125 VND')).not.toBeInTheDocument();
  expect(mockUpdateWidget.mock.calls.at(-1)?.[3].config.matrixView.snapshotRefs).toEqual([]);
});

it('traps narrow inspector keyboard focus and restores the initiating result', async () => {
  jest.spyOn(window, 'matchMedia').mockReturnValue({ matches: true, addEventListener: jest.fn(), removeEventListener: jest.fn() } as unknown as MediaQueryList);
  jest.spyOn(HTMLElement.prototype, 'getClientRects').mockReturnValue({ length: 1 } as DOMRectList);
  render(<MatrixWidget id="matrix" symbol="FPT" />);
  fireEvent.click(screen.getByRole('button', { name: 'Explore synthetic fixture' }));
  const result = await screen.findByRole('button', { name: 'Inspect FPT Profit quality' });
  result.focus(); fireEvent.click(result);
  const dialog = screen.getByRole('dialog');
  expect(dialog).toHaveAttribute('aria-modal', 'true');
  await waitFor(() => expect(screen.getByRole('button', { name: 'Close inspector' })).toHaveFocus());
  fireEvent.keyDown(document.activeElement!, { key: 'Tab', shiftKey: true });
  expect(screen.getByRole('tab', { name: 'Review' })).toHaveFocus();
  fireEvent.keyDown(dialog, { key: 'Escape' });
  expect(result).toHaveFocus();
});

function NarrowInspectorHarness() {
  const [outer, setOuter] = useState(false);
  const [inspector, setInspector] = useState(false);
  return <>
    <button onClick={() => setOuter(true)}>Open matrix</button>
    <MaximizedWidgetPortal isOpen={outer} title="Matrix workspace" onClose={() => setOuter(false)}>
      <button onClick={() => setInspector(true)}>Inspect FPT Profit quality</button>
      {inspector && <MatrixInspector snapshot={snapshot} cell={null} dimension={snapshot.dimensions[0]} canReview={false} busy={false} onClose={() => setInspector(false)} onReview={() => {}} onQuarantine={() => false} />}
    </MaximizedWidgetPortal>
  </>;
}

it('owns focus in the narrow inspector portal and closes it before the maximized widget', async () => {
  jest.spyOn(window, 'matchMedia').mockReturnValue({ matches: true, addEventListener: jest.fn(), removeEventListener: jest.fn() } as unknown as MediaQueryList);
  jest.spyOn(HTMLElement.prototype, 'getClientRects').mockReturnValue({ length: 1 } as DOMRectList);
  const user = userEvent.setup();
  render(<NarrowInspectorHarness />);
  const outerOpener = screen.getByRole('button', { name: 'Open matrix' });
  await user.click(outerOpener);
  await waitFor(() => expect(screen.getByRole('button', { name: 'Minimize widget' })).toHaveFocus());
  const inspect = screen.getByRole('button', { name: 'Inspect FPT Profit quality' });
  await user.click(inspect);
  const inspector = screen.getByRole('dialog', { name: 'Profit quality inspector' });
  expect(inspector).toHaveAttribute('aria-modal', 'true');
  const closeInspector = screen.getByRole('button', { name: 'Close inspector' });
  await waitFor(() => expect(closeInspector).toHaveFocus());
  await user.tab({ shift: true });
  expect(closeInspector).toHaveFocus();
  await user.tab();
  expect(closeInspector).toHaveFocus();
  await user.keyboard('{Escape}');
  expect(screen.queryByRole('dialog', { name: 'Profit quality inspector' })).not.toBeInTheDocument();
  expect(screen.getByRole('dialog', { name: 'Matrix workspace' })).toBeInTheDocument();
  await waitFor(() => expect(inspect).toHaveFocus());
  await user.keyboard('{Escape}');
  expect(screen.queryByRole('dialog', { name: 'Matrix workspace' })).not.toBeInTheDocument();
  await waitFor(() => expect(outerOpener).toHaveFocus());
});

it('shows every frozen observation reference field without numeric conversion', async () => {
  jest.spyOn(matrixApi, 'evidence').mockResolvedValue([{
    evidence_id: 'observation-1', entity_id: 'FPT', source: 'stored.mongo.market_prices_eod:vietcap', locator: 'vietcap:FPT:eod:2025-12-30',
    field: 'close', value: '9007199254740993.125', unit: 'VND', period: '2025', as_of: '2025-12-30', captured_at: '2026-01-01T00:00:00Z',
    provenance: 'stored_observation', formula: null, input_evidence_ids: [], limitations: ['Source rights are unverified.'], observation_state: 'rights_unverified',
    observation_reference: {
      symbol: 'FPT', trade_date: '2025-12-30', value: '9007199254740993.125', currency: 'VND', price_unit: 'VND', source: 'vietcap',
      source_key: 'vietcap:FPT:eod:2025-12-30', collection: 'market_prices_eod', observation_revision: 'frozen-observation-revision', retrieved_at: '2026-01-01T00:00:00Z',
    },
  }]);
  render(<MatrixWidget id="matrix" symbol="FPT" />);
  fireEvent.click(screen.getByRole('button', { name: 'Explore synthetic fixture' }));
  fireEvent.click(await screen.findByRole('button', { name: 'Inspect FPT Profit quality' }));
  fireEvent.click(screen.getByRole('tab', { name: 'Evidence' }));
  const reference = await screen.findByLabelText('Frozen stored observation reference');
  for (const text of ['FPT / 2025-12-30', '9007199254740993.125 / VND / VND', 'vietcap / vietcap:FPT:eod:2025-12-30', 'market_prices_eod', 'frozen-observation-revision', '2026-01-01T00:00:00Z']) {
    expect(reference).toHaveTextContent(text);
  }
  expect(screen.getByText('Observation state: rights_unverified')).toBeInTheDocument();
  expect(screen.getByText('Source rights are unverified.')).toBeInTheDocument();
});

it('keeps regulatory source links out of result buttons and available in the inspector', async () => {
  jest.spyOn(matrixApi, 'fixture').mockResolvedValue({ ...snapshot, cells: snapshot.cells.map((cell): MatrixSnapshot['cells'][number] => ({
    ...cell, state: 'unavailable', payload: { kind: 'table', metrics: [{
      key: 'car', label: 'Regulatory CAR', value: null, display: 'Unavailable', unit: 'unknown unit', period: '2025', as_of: null,
      basis: 'No reported regulatory observation; accounting equity/assets is not CAR', evidence_ids: [],
      regulatory_basis: { circular_versions: ['14/2025/TT-NHNN; bank applicability unverified'], method: null, perimeter: null, observation_date: null, reported_or_derived: null, source_urls: ['https://baochinhphu.vn/'] },
    }] }, evidence_ids: [], limitations: ['No regulatory evidence retained'],
  })) });
  render(<MatrixWidget id="matrix" symbol="FPT" />);
  fireEvent.click(screen.getByRole('button', { name: 'Explore synthetic fixture' }));
  const result = await screen.findByRole('button', { name: 'Inspect FPT Profit quality' });
  fireEvent.change(screen.getByLabelText('Density'), { target: { value: 'expanded' } });
  expect(result.querySelector('a, button')).toBeNull();
  expect(screen.queryByRole('link', { name: 'Regulatory framework source (not issuer evidence)' })).not.toBeInTheDocument();
  fireEvent.click(result);
  const inspector = within(screen.getByRole('dialog'));
  const basis = inspector.getByRole('region', { name: 'Regulatory CAR regulatory basis' });
  expect(basis).toHaveTextContent('14/2025/TT-NHNN; bank applicability unverified');
  expect(basis).toHaveTextContent('MethodUnavailable: not retained');
  expect(basis).toHaveTextContent('Regulatory perimeterUnavailable: not retained');
  expect(basis).toHaveTextContent('Observation dateUnavailable: not retained');
  expect(basis).toHaveTextContent('no reported observation or regulatory derivation admitted');
  expect(basis).toHaveTextContent('accounting equity/assets is not CAR');
  expect(inspector.getByRole('link', { name: 'Regulatory framework source (not issuer evidence)' })).toHaveAttribute('href', 'https://baochinhphu.vn/');
});
