// TypeScript types for equity/stock data from backend API
import type { MarketCapProvenance } from '@/lib/marketCap';
import type { IntradayEnvelope } from '@/types/intraday';

export interface EquityHistoricalData {
  symbol: string;
  time: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number | null;
  value?: number | null;
  raw_close?: number | null;
  adjusted_close?: number | null;
  adjustment_factor?: number | null;
  adjustment_mode?: 'raw' | 'adjusted';
  adjustment_applied?: boolean;
  price_unit?: 'VND' | 'index_points' | 'unknown';
  price_source?: string | null;
  volume_source?: string | null;
  volume_resolution_source?: string | null;
}

export interface EquityHistoricalResponse {
  data: EquityHistoricalData[];
  meta?: {
    count: number;
    last_data_date?: string | null;
    freshness_as_of?: string | null;
    requested_start_date?: string | null;
    requested_end_date?: string | null;
    returned_start_date?: string | null;
    returned_end_date?: string | null;
    logical_day_count?: number | null;
    completeness_status?: 'complete' | 'partial' | 'unknown' | null;
    unit_status?: 'confirmed_vnd' | 'mixed' | 'unconfirmed' | 'not_applicable' | null;
    session_basis?: 'adjusted' | 'mixed' | 'unverified' | 'not_applicable' | null;
    excluded_row_count?: number;
    excluded_dates?: string[];
    replaced_excluded_dates?: string[];
    unresolved_excluded_dates?: string[] | null;
    unresolved_session_count?: number | null;
    calendar_verified?: boolean | null;
    expected_session_dates?: string[] | null;
    missing_session_count?: number | null;
    missing_leading_sessions?: number | null;
    missing_interior_sessions?: number | null;
    missing_trailing_sessions?: number | null;
    source_mode?: string | null;
    source_counts?: Record<string, number> | null;
    fallback_used?: boolean | null;
    warnings?: string[] | null;
    adjustment_mode?: 'raw' | 'adjusted';
    adjustment_requested_count?: number;
    adjustment_applied_count?: number;
    adjustment_coverage_pct?: number | null;
    adjustment_warning?: string | null;
  };
  error?: string | null;
}

export interface EquityProfileData {
  symbol: string;
  company_name?: string;
  short_name?: string;
  industry?: string;
  exchange?: string;
  website?: string;
  company_type?: string;
  sector?: string;
  established_date?: string;
  established_year?: number;
  listing_date?: string;
  no_employees?: number;
  employees?: number;
  employee_count?: number;
  number_of_employees?: number;
  outstanding_shares?: number;
  shares_unit?: string | null;
  shares_as_of?: string | null;
  shares_source?: string | null;
  share_basis?: string | null;
  market_cap?: number | null;
  market_cap_provenance?: MarketCapProvenance | null;
  listed_date?: string;
  description?: string | null;
}

export interface EquityProfileResponse {
  symbol: string;
  data: EquityProfileData | null;
}

export interface CompanyNewsData {
  symbol: string;
  title: string;
  source?: string;
  published_at?: string | null;
  published_date?: string | null;
  url?: string;
  summary?: string;
  category?: string;
  sentiment?: 'positive' | 'negative' | 'neutral' | 'bullish' | 'bearish' | null;
  sentiment_score?: number | null;
  /** #250: who produced the label. Absent means the origin is unknown. */
  sentiment_source?: 'provider' | 'heuristic' | 'unavailable' | null;
  ai_summary?: string | null;
  relevance_score?: number | null;
  matched_symbols?: string[];
  match_reason?: string | null;
  is_market_wide_fallback?: boolean;
  association_class?: string | null;
  match_evidence?: Record<string, unknown>;
}

export interface CompanyNewsResponse {
  symbol: string;
  count: number;
  data: CompanyNewsData[];
  error?: string | null;
}

export interface CompanyEventData {
  symbol: string;
  event_type?: string;
  event_name?: string;
  event_date?: string;
  ex_date?: string;
  record_date?: string;
  payment_date?: string;
  description?: string;
  value?: string;
  action_category?: string;
  action_subtype?: string | null;
  effective_date?: string | null;
  cash_amount_per_share?: number | null;
  share_ratio?: string | null;
}

export interface CompanyEventsResponse {
  data: CompanyEventData[];
  meta?: {
    count: number;
    dividend_scope?: 'unreconciled_observations';
    dividend_history_endpoint?: string;
  };
  error?: string | null;
}

export interface AnalystEstimateDataRow {
  period: string;
  eps_estimate: number | null;
  revenue_estimate: number | null;
}

export interface AnalystEstimatesPayload {
  symbol: string;
  source: string;
  message: string;
  data: AnalystEstimateDataRow[];
}

export interface AnalystEstimatesResponse {
  data: AnalystEstimatesPayload;
  meta?: {
    count: number;
  };
  error?: string | null;
}

export interface FundamentalAnalysisItem {
  label?: string | null;
  title?: string | null;
  name?: string | null;
  metric?: string | null;
  value?: string | number | null;
  score?: number | null;
  verdict?: string | null;
  status?: string | null;
  summary?: string | null;
  description?: string | null;
}

export interface FundamentalValuation {
  intrinsic_value?: number | null;
  margin_of_safety?: number | null;
  valuation_method?: string | null;
  valuation_verdict?: string | null;
  price?: number | null;
  market_cap?: number | null;
  pe?: number | null;
  pb?: number | null;
  ps?: number | null;
  ev_ebitda?: number | null;
  as_of?: string | null;
  inputs?: (Record<string, unknown> & { modelConfidence?: 'unassessed' | null }) | null;
  source?: string | null;
  note?: string | null;
}

export interface RetainedFcf {
  status: 'positive' | 'zero' | 'negative' | 'not_positive' | 'unavailable';
  reason: string;
  unavailable_reason: string | null;
  evidence: 'signed_amount' | 'positivity_only' | null;
  amount: number | null;
  unit: 'VND' | null;
  positive: boolean | null;
  fiscal_year: number | null;
  source: string | null;
  source_financial_date: string | null;
  basis: string | null;
  input_coverage: 'complete' | 'incomplete' | null;
  dcf_base_admitted_years: number[] | null;
  dcf_base_required_rows: number | null;
}

export interface RetainedQualityLineage {
  snapshot_date: string | null;
  snapshot_computed_at?: string | null;
  snapshot_source: string | null;
  schema_version: number | null;
  moat_factor_years: number[] | null;
  revenue_cagr_window: number[] | null;
  profit_cagr_window: number[] | null;
}

export interface CompetitiveAdvantage {
  moat?: string | null;
  moat_score?: number | null;
  moat_factors?: Record<string, number | string | number[] | null | undefined> | null;
  quality_metrics?: Record<string, number | boolean | null | undefined> | null;
  reasons?: string[];
  fcf?: RetainedFcf;
  lineage?: RetainedQualityLineage | null;
  as_of?: string | null;
  note?: string | null;
}

export interface FundamentalAnalysisData {
  symbol?: string;
  source?: string | null;
  generated_at?: string | null;
  updated_at?: string | null;
  summary?: string | null;
  thesis?: string | null;
  profile?: Record<string, any> | null;
  valuation?: FundamentalValuation | null;
  competitive_advantage?: CompetitiveAdvantage | null;
  section_errors?: Record<string, string> | null;
  strengths?: Array<string | FundamentalAnalysisItem>;
  risks?: Array<string | FundamentalAnalysisItem>;
  metrics?: FundamentalAnalysisItem[];
  sections?: FundamentalAnalysisItem[];
}

export interface FundamentalAnalysisResponse {
  symbol?: string;
  data?: FundamentalAnalysisData | FundamentalAnalysisItem[] | null;
  meta?: {
    count?: number;
    last_data_date?: string | null;
    events?: NonNullable<CompanyEventsResponse['meta']>;
  };
  error?: string | null;
}

export interface ShareholderData {
  symbol: string;
  shareholder_name?: string;
  shares_owned?: number;
  ownership_pct?: number | null;
  ownership_unit?: 'percent' | null;
  ownership_unit_status?: 'explicit' | 'unverified';
  ownership_source_field?: string | null;
  ownership_source?: string | null;
  raw_data?: Record<string, unknown> | null;
  shareholder_type?: string;
}

export interface ShareholdersResponse {
  symbol: string;
  count: number;
  data: ShareholderData[];
  error?: string | null;
}

export interface OfficerData {
  symbol: string;
  name?: string;
  position?: string;
  shares_owned?: number;
  ownership_pct?: number;
}

export interface CompanyReferenceResponse<Row> {
  data: Row[];
  meta?: { count: number; symbol?: string | null; last_data_date?: string | null } | null;
  error?: string | null;
}

export type OfficersResponse = CompanyReferenceResponse<OfficerData>;

export interface IntradayTradeData {
  symbol: string;
  time?: string;
  price?: number;
  volume?: number;
  change?: number;
  change_pct?: number;
  match_type?: string;
}

export interface IntradayResponse extends IntradayEnvelope {
  symbol?: string;
  count?: number;
  data: IntradayTradeData[];
}

export interface FinancialRatioData {
  symbol: string;
  period?: string;
  pe?: number;
  pb?: number;
  ps?: number;
  ev_ebitda?: number;
  ev_sales?: number;
  roe?: number;
  roa?: number;
  roic?: number;
  eps?: number;
  bvps?: number;
  debt_equity?: number;
  debt_assets?: number;
  equity_multiplier?: number;
  current_ratio?: number;
  quick_ratio?: number;
  cash_ratio?: number;
  asset_turnover?: number;
  inventory_turnover?: number;
  receivables_turnover?: number;
  loan_to_deposit?: number;
  casa_ratio?: number;
  deposit_growth?: number;
  nim?: number;
  equity_to_assets?: number;
  asset_yield?: number;
  credit_cost?: number;
  provision_coverage?: number;
  gross_margin?: number;
  operating_margin?: number;
  net_margin?: number;
  interest_coverage?: number;
  debt_service_coverage?: number;
  ocf_debt?: number;
  fcf_yield?: number;
  ocf_sales?: number;
  revenue_growth?: number;
  earnings_growth?: number;
  dps?: number;
  dividend_yield?: number;
  ratio_units?: Record<string, string | undefined> | null;
  payout_ratio?: number;
  peg_ratio?: number;
}

export interface FinancialRatiosResponse {
  symbol: string;
  count: number;
  data: FinancialRatioData[];
  error?: string | null;
  meta?: {
    count?: number;
    data_points?: number;
    last_data_date?: string | null;
    full_ratio_coverage_starts?: string | null;
    [key: string]: unknown;
  };
}

export interface RatioHistoryPoint {
  period: string;
  pe?: number;
  pb?: number;
  ps?: number;
  ev_ebitda?: number;
  ev_sales?: number;
}

export interface RatioHistoryResponse {
  data: RatioHistoryPoint[];
  meta?: {
    count: number;
    warnings?: string[];
  };
  error?: string | null;
}

export interface ForeignTradingData {
  symbol: string;
  date?: string | null;
  buy_volume?: number | null;
  sell_volume?: number | null;
  buy_value?: number | null;
  sell_value?: number | null;
  net_volume?: number | null;
  net_value?: number | null;
}

export type ForeignFlowCoverageStatus = 'complete' | 'partial' | 'unavailable';

export interface ForeignTradingMeta {
  count: number;
  symbol?: string;
  last_data_date?: string | null;
  /** Session window requested by the consumer, if any. */
  requested_start_date?: string | null;
  requested_end_date?: string | null;
  requested_session_count?: number | null;
  /** Sessions actually matched by an admitted row. */
  observed_session_count?: number | null;
  observed_start_date?: string | null;
  observed_end_date?: string | null;
  returned_start_date?: string | null;
  returned_end_date?: string | null;
  null_session_count?: number | null;
  last_validated_session?: string | null;
  gap_session_count?: number | null;
  gap_session_dates?: string[];
  non_session_dates?: string[];
  duplicate_session_dates?: string[];
  undated_row_count?: number | null;
  out_of_window_row_count?: number | null;
  window_net_volume?: number | null;
  coverage_status?: ForeignFlowCoverageStatus;
  window_contract?: 'sessions-v2' | 'sessions' | 'latest_retained_rows';
  calendar_verified?: boolean | null;
  /** API calendar proof, separate from window coverage; valid until the next open (exclusive). */
  latest_closed_session?: { readonly date: string; readonly checked_at: string; readonly valid_until: string } | null;
  provider_row_cap?: number | null;
  provider_row_cap_applied?: boolean;
  warnings?: string[];
}

export interface ForeignTradingResponse {
  symbol: string;
  count: number;
  data: ForeignTradingData[];
  meta?: ForeignTradingMeta;
  error?: string | null;
}

export interface TransactionFlowPersistenceCoverage {
  status?: 'persisted' | 'failed' | 'disabled' | 'empty' | 'not_attempted';
  rows?: number | null;
  error?: string | null;
}

export interface TransactionFlowCoverage {
  scope?: 'full_session' | 'sampled' | 'unknown';
  status?: string | null;
  completed_session?: boolean;
  observed_trade_count?: number | null;
  observed_window_start?: string | null;
  observed_window_end?: string | null;
  session_date?: string | null;
  requested_session_date?: string | null;
  denominator_trade_count?: number | null;
  session_fraction?: number | null;
  provider?: string | null;
  price_unit?: string | null;
  volume_unit?: string | null;
  sql_flows?: TransactionFlowPersistenceCoverage | null;
  sql_ticks?: TransactionFlowPersistenceCoverage | null;
  mongo_ticks?: TransactionFlowPersistenceCoverage | null;
  current_depth?: string | null;
}

export interface TransactionFlowPoint {
  date: string;
  price?: number | null;
  flow_scope?: 'full_session' | 'sampled' | 'unknown';
  coverage?: TransactionFlowCoverage | null;
  observed_buy_value?: number | null;
  observed_sell_value?: number | null;
  observed_gross_value?: number | null;
  observed_net_value?: number | null;
  observed_buy_volume?: number | null;
  observed_sell_volume?: number | null;
  observed_volume?: number | null;
  observed_net_volume?: number | null;
  total_buy_value?: number | null;
  total_sell_value?: number | null;
  total_gross_value?: number | null;
  total_net_value?: number | null;
  total_buy_volume?: number | null;
  total_sell_volume?: number | null;
  total_volume?: number | null;
  total_net_volume?: number | null;
  foreign_net_value?: number | null;
  foreign_net_volume?: number | null;
  proprietary_net_value?: number | null;
  proprietary_net_volume?: number | null;
  domestic_net_value?: number | null;
  domestic_net_volume?: number | null;
  big_order_count?: number | null;
  block_trade_count?: number | null;
}

export interface TransactionFlowPayload {
  symbol: string;
  days: number;
  scopes: string[];
  modes: string[];
  note?: string | null;
  data: TransactionFlowPoint[];
}

export interface TransactionFlowResponse {
  data: TransactionFlowPayload;
  meta?: {
    count: number;
    symbol?: string;
    last_data_date?: string | null;
  };
  error?: string | null;
}

export interface CorrelationMatrixCell {
  x: string;
  y: string;
  value?: number | null;
}

export interface CorrelationMatrixPayload {
  symbol: string;
  sector?: string | null;
  days: number;
  symbols: string[];
  matrix: CorrelationMatrixCell[];
  returns_count: number;
  as_of_date?: string | null;
  symbol_last_data_dates?: Record<string, string>;
  overlap_counts?: Record<string, number>;
}

export interface CorrelationMatrixResponse {
  data: CorrelationMatrixPayload;
  meta?: {
    count: number;
    symbol?: string;
    last_data_date?: string | null;
  };
  error?: string | null;
}

export interface SubsidiaryData {
  symbol: string;
  company_name?: string;
  ownership_pct?: number;
  charter_capital?: number;
}

export type SubsidiariesResponse = CompanyReferenceResponse<SubsidiaryData>;

interface StatementProvenance {
  source?: string | null;
  unit_metadata?: Record<string, { unavailable_reason?: string | null } & Record<string, unknown>>;
  currency?: string | null;
  value_unit?: string | null;
  consolidation_basis?: string | null;
  flow_basis?: string | null;
  aggregation_basis?: string | null;
  source_periods?: string[];
}

export interface BalanceSheetData extends StatementProvenance {
  symbol: string;
  period?: string;
  updated_at?: string;
  raw_data?: Record<string, unknown>;
  // Set by the API when the provider lineage refused to certify the row; every
  // numeric field is null in that case, which is not the same as a reported zero
  // (issue #103).
  unavailable_reason?: string | null;
  total_assets?: number;
  current_assets?: number;
  fixed_assets?: number;
  total_liabilities?: number;
  current_liabilities?: number;
  long_term_liabilities?: number;
  short_term_debt?: number;
  long_term_debt?: number;
  equity?: number;
  total_equity?: number;
  retained_earnings?: number;
  cash?: number;
  inventory?: number;
  receivables?: number;
  accounts_receivable?: number;
  accounts_payable?: number;
  customer_deposits?: number;
  goodwill?: number;
  intangible_assets?: number;
}

export interface BalanceSheetResponse {
  symbol: string;
  count: number;
  data: BalanceSheetData[];
}

export interface IncomeStatementData extends StatementProvenance {
  symbol: string;
  period?: string;
  updated_at?: string;
  raw_data?: Record<string, unknown>;
  unavailable_reason?: string | null;
  revenue?: number;
  cost_of_revenue?: number;
  gross_profit?: number;
  selling_general_admin?: number;
  research_development?: number;
  depreciation?: number;
  operating_expense?: number;
  operating_income?: number;
  interest_expense?: number;
  other_income?: number;
  pre_tax_profit?: number;
  profit_before_tax?: number;
  tax_expense?: number;
  net_income?: number;
  eps?: number;
  eps_diluted?: number;
}

export interface IncomeStatementResponse {
  symbol: string;
  count: number;
  data: IncomeStatementData[];
}

export interface CashFlowData extends StatementProvenance {
  symbol: string;
  period?: string;
  updated_at?: string;
  raw_data?: Record<string, unknown>;
  operating_cash_flow?: number;
  investing_cash_flow?: number;
  financing_cash_flow?: number;
  net_cash_flow?: number;
  net_change_in_cash?: number;
  free_cash_flow?: number;
  capex?: number;
  capital_expenditure?: number;
  dividends_paid?: number;
  debt_repayment?: number;
  stock_repurchased?: number;
  unavailable_reason?: string | null;
}

export interface CashFlowResponse {
  symbol: string;
  count: number;
  data: CashFlowData[];
  error?: string | null;
}

export interface MarketIndexData {
  index_name: string;
  current_value?: number;
  change?: number;
  change_pct?: number;
  volume?: number;
  high?: number;
  low?: number;
  time?: string | null;
  source?: string | null;
  // Published only when the retained base reconciles with the retained change;
  // otherwise it is absent and `previous_close_status` says why (#205).
  previous_close?: number | null;
  previous_close_status?: string | null;
  change_pct_status?: string | null;
}

export interface MarketOverviewResponse {
  count: number;
  data: MarketIndexData[];
  updated_at?: string | null;
  source?: string | null;
}
