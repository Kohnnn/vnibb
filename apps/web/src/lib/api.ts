// API client for VniBB backend

import { env } from './env';
import { isSupabaseConfigured, supabase } from './supabase';
import { attachDataSourcesFreshnessRequest, beginDataSourcesFreshnessRequest } from './dataSourcesReceipt';
import type { AISettings } from './aiSettings';
import type { MatrixHandoff, MatrixSelection } from '@/types/matrix';
import type { IntradayEnvelope, IntradayMeta } from '@/types/intraday';
import type { MarketCapProvenance } from '@/lib/marketCap';

const LOCALHOST_OR_LOOPBACK_RE = /^https?:\/\/(localhost|127\.0\.0\.1)(:\d+)?$/i
const SSLIP_HOST_RE = /^[0-9]+(?:[.-][0-9]+){3}\.sslip\.io$/i

function getRuntimeApiBaseUrl(rawValue: string): string {
    const trimmed = rawValue.replace(/\/$/, '')
    if (!trimmed) return trimmed

    if (typeof window === 'undefined') {
        return trimmed
    }

    const pageIsHttps = window.location.protocol === 'https:'
    const targetIsHttp = trimmed.startsWith('http://')
    const targetIsLocal = LOCALHOST_OR_LOOPBACK_RE.test(trimmed)
    const targetUrl = (() => {
        try {
            return new URL(trimmed)
        } catch {
            return null
        }
    })()
    const targetIsSslipIp = targetUrl ? SSLIP_HOST_RE.test(targetUrl.hostname) : false

    if (!pageIsHttps || !targetIsHttp) {
        return trimmed
    }

    return targetIsLocal || targetIsSslipIp ? trimmed : trimmed.replace(/^http:/, 'https:')
}

export const API_BASE_URL = `${getRuntimeApiBaseUrl(env.apiUrl)}/api/v1`;
const DASHBOARD_CLIENT_ID_STORAGE_KEY = 'vnibb_dashboard_client_id'


function createDashboardClientId(): string {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
        return crypto.randomUUID().replace(/-/g, '')
    }

    return `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 18)}`
}


export function getDashboardClientId(): string | null {
    if (typeof window === 'undefined' || typeof window.localStorage === 'undefined') {
        return null
    }

    const existing = window.localStorage.getItem(DASHBOARD_CLIENT_ID_STORAGE_KEY)
    if (existing) {
        return existing
    }

    const next = createDashboardClientId()
    window.localStorage.setItem(DASHBOARD_CLIENT_ID_STORAGE_KEY, next)
    return next
}


function withDashboardClientHeader(headers?: HeadersInit): HeadersInit {
    const resolved = new Headers(headers || {})
    const clientId = getDashboardClientId()
    if (clientId && !resolved.has('X-VNIBB-Client-ID')) {
        resolved.set('X-VNIBB-Client-ID', clientId)
    }
    return resolved
}


interface FetchOptions extends RequestInit {
    params?: Record<string, string | number | boolean | undefined>;
    timeout?: number; // Custom timeout in milliseconds
    timeoutIncludesBody?: boolean;
    auth?: 'required' | 'optional' | 'none';
}

/**
 * Custom API Error class with additional details
 */
export class APIError extends Error {
    status?: number;
    statusText?: string;
    responseBody?: unknown;

    constructor(message: string, status?: number, statusText?: string, responseBody?: unknown) {
        super(message);
        this.name = 'APIError';
        this.status = status;
        this.statusText = statusText;
        this.responseBody = responseBody;
    }
}

export class APIResponseDecodeError extends APIError {
    constructor(status: number) {
        super('Could not read the response as JSON', status);
        this.name = 'APIResponseDecodeError';
    }
}

/**
 * Specialized error for 429 Rate Limit responses
 */
export class RateLimitError extends APIError {
    retryAfter: number; // in seconds

    constructor(message: string, retryAfter: number = 60) {
        super(message, 429, 'Too Many Requests');
        this.name = 'RateLimitError';
        this.retryAfter = retryAfter;
    }
}


/**
 * Wrapper for fetch with error handling and query params
 * - Adds configurable timeout (default 30s, can be overridden)
 * - Detects network errors
 * - Provides structured error responses
 * - Supports abort signals from calling code
 */
export async function fetchAPI<T>(endpoint: string, options: FetchOptions = {}): Promise<T> {
    const { params, timeout = 30000, timeoutIncludesBody = false, signal, auth = 'none', ...fetchOptions } = options;

    let url = `${API_BASE_URL}${endpoint}`;

    if (params) {
        const searchParams = new URLSearchParams();
        Object.entries(params).forEach(([key, value]) => {
            if (value !== undefined) {
                searchParams.append(key, String(value));
            }
        });
        const queryString = searchParams.toString();
        if (queryString) {
            url += `?${queryString}`;
        }
    }

    const isBrowser = typeof window !== 'undefined';

    if (isBrowser && window.location.protocol === 'https:' && API_BASE_URL.startsWith('http://')) {
        throw new APIError(
            'Mixed content blocked. API URL must use HTTPS for secure pages.',
            0,
            'MixedContent'
        );
    }

    // Network connectivity check
    if (isBrowser && !navigator.onLine) {
        throw new APIError('You are offline. Please check your internet connection.', 0, 'Offline');
    }

    // Set timeout for requests (configurable, default 30s)
    // Always use an internal controller so timeout and external abort can coexist.
    const controller = new AbortController();
    let timedOut = false;
    const abortFromCaller = () => controller.abort();
    if (signal) {
        if (signal.aborted) {
            controller.abort();
        } else {
            signal.addEventListener('abort', abortFromCaller, { once: true });
        }
    }
    const timeoutId = setTimeout(() => {
        timedOut = true;
        controller.abort();
    }, timeout);
    const requestSignal = controller.signal;
    const method = String(fetchOptions.method || 'GET').toUpperCase();
    const headers = new Headers(fetchOptions.headers || {});
    const rawBody = fetchOptions.body;
    const shouldJsonEncodeBody =
        rawBody !== undefined &&
        rawBody !== null &&
        typeof rawBody === 'object' &&
        !(rawBody instanceof FormData) &&
        !(rawBody instanceof URLSearchParams) &&
        !(rawBody instanceof Blob) &&
        !(rawBody instanceof ArrayBuffer);
    const requestBody = shouldJsonEncodeBody ? JSON.stringify(rawBody) : rawBody;
    const hasBody = requestBody !== undefined && requestBody !== null;

    if (auth !== 'none' && !headers.has('Authorization')) {
        try {
            const token = await getAuthorizationToken();
            if (!token && auth === 'required') {
                throw new APIError('Authentication required. Please log in.', 401, 'Unauthorized');
            }
            if (token) {
                headers.set('Authorization', `Bearer ${token}`);
            }
        } catch (error) {
            if (auth === 'required') {
                throw error;
            }
        }
    }

    if (hasBody && !headers.has('Content-Type')) {
        headers.set('Content-Type', 'application/json');
    }

    if (!hasBody && (method === 'GET' || method === 'HEAD') && headers.get('Content-Type') === 'application/json') {
        headers.delete('Content-Type');
    }

    try {
        const response = await fetch(url, {
            ...fetchOptions,
            headers,
            signal: requestSignal,
            body: requestBody,
        });

        if (!timeoutIncludesBody) {
            clearTimeout(timeoutId);
            if (signal) signal.removeEventListener('abort', abortFromCaller);
        }

        if (!response.ok) {
            if (endpoint.startsWith('/admin/') && (response.status === 401 || response.status === 403) && isBrowser) {
                window.dispatchEvent(new CustomEvent('vnibb:admin-access-denied', { detail: headers.get('Authorization') }));
            }
            const errorData = await response.json().catch((error: unknown) => {
                if (timeoutIncludesBody && requestSignal.aborted) throw error;
                return { detail: response.statusText || 'Unknown error' };
            });

            const detailSource = errorData.detail ?? errorData.message ?? errorData.details ?? null;
            const normalizedDetail = Array.isArray(detailSource)
                ? detailSource
                    .map((item: any) => {
                        const location = Array.isArray(item?.loc) ? item.loc.join('.') : null
                        return location ? `${location}: ${item?.msg || 'invalid'}` : item?.msg || 'invalid'
                    })
                    .join('; ')
                : typeof detailSource === 'string'
                    ? detailSource
                    : detailSource
                        ? JSON.stringify(detailSource)
                        : null;

            // Generate user-friendly error message based on status
            let errorMessage = normalizedDetail || `API Error: ${response.status}`;

            // Add specific messages for common status codes
            if (response.status === 429) {
                const retryAfterHeader = response.headers.get('Retry-After');
                const retryAfter = retryAfterHeader ? parseInt(retryAfterHeader, 10) : 60;
                errorMessage = `Too many requests. Please try again in ${retryAfter} seconds.`;
                throw new RateLimitError(errorMessage, retryAfter);
            } else if (response.status >= 500) {

                errorMessage = `Server error (${response.status}). ${errorData.detail || 'Please try again later.'}`;
            } else if (response.status === 404) {
                errorMessage = 'The requested data could not be found.';
            } else if (response.status === 401) {
                errorMessage = 'Authentication required. Please log in.';
            } else if (response.status === 403) {
                errorMessage = 'You don\'t have permission to access this data.';
            }

            throw new APIError(errorMessage, response.status, response.statusText, errorData);
        }

        if (!timeoutIncludesBody) return response.json();
        return await response.json().catch((error: unknown) => {
            if (requestSignal.aborted) throw error;
            throw new APIResponseDecodeError(response.status);
        });
    } catch (error: any) {
        // Handle timeout
        if (error.name === 'AbortError') {
            if (!timedOut) {
                throw error;
            }
            const timeoutSec = Math.round(timeout / 1000);
            throw new APIError(
                `Request timed out after ${timeoutSec} seconds. The server is slow or unavailable.`,
                408,
                'Timeout'
            );
        }

        // Handle network errors
        if (error instanceof TypeError && error.message.includes('fetch')) {
            throw new APIError('Network error. Unable to connect to the server.', 0, 'NetworkError');
        }

        // Re-throw API errors
        if (error instanceof APIError) {
            throw error;
        }

        // Generic fallback
        throw new APIError(error.message || 'An unexpected error occurred', 0, 'UnknownError');
    } finally {
        clearTimeout(timeoutId);
        if (signal) signal.removeEventListener('abort', abortFromCaller);
    }
}

// ============ Equity API ============

import type { EquityHistoricalResponse, EquityProfileResponse, CompanyNewsResponse, CompanyEventsResponse, AnalystEstimatesResponse, FundamentalAnalysisResponse, ShareholdersResponse, OfficersResponse, IntradayResponse, FinancialRatiosResponse, RatioHistoryResponse, ForeignTradingResponse, TransactionFlowResponse, CorrelationMatrixResponse, SubsidiariesResponse, BalanceSheetResponse, IncomeStatementResponse, CashFlowResponse, MarketOverviewResponse } from '@/types/equity';
import type { ScreenerResponse } from '@/types/screener';
import type {
    Dashboard,
    DashboardCreate,
    DashboardUpdate,
    SystemDashboardTemplateBundleResponse,
    SystemDashboardTemplateListResponse,
    WidgetCreate,
} from '@/types/dashboard';
import type {
    FibonacciRetracementResponse,
    FullTechnicalAnalysis,
    IchimokuSeriesResponse,
    SignalSummary,
    TechnicalIndicators,
} from '@/types/technical';
import type {
    InsiderTrade,
    BlockTrade,
    InsiderAlert,
    AlertSettings,
    InsiderSentiment
} from '@/types/insider';

export async function getHistoricalPrices(
    symbol: string,
    options?: {
        startDate?: string;
        endDate?: string;
        interval?: string;
        source?: 'VCI';
        adjustmentMode?: 'raw' | 'adjusted';
        signal?: AbortSignal;
    }
): Promise<EquityHistoricalResponse> {
    return fetchAPI<EquityHistoricalResponse>('/equity/historical', {
        params: {
            symbol,
            start_date: options?.startDate,
            end_date: options?.endDate,
            interval: options?.interval,
            source: options?.source,
            adjustment_mode: options?.adjustmentMode,
        },
        signal: options?.signal,
    });
}

async function getAuthorizationToken(): Promise<string | null> {
    if (typeof window === 'undefined') {
        return null;
    }

    if (window.localStorage.getItem('vnibb_dev_user')) {
        return null;
    }

    if (supabase && isSupabaseConfigured) {
        const { data: { session } } = await supabase.auth.getSession();
        if (session?.access_token) {
            return session.access_token;
        }
    }

    return null;
}

function buildCopilotRequestPayload(request: CopilotStreamRequest): CopilotStreamRequest {
    if (!request.settings) {
        return request;
    }

    const mappedSettings = {
        mode: request.settings.mode,
        provider: request.settings.provider,
        model: request.settings.model,
        apiKey: request.settings.apiKey,
        baseUrl: request.settings.baseUrl,
        webSearch: request.settings.webSearch,
        preferDatabaseData: request.settings.preferDatabaseData,
        // Compat: legacy backends read `preferAppwriteData`; send both for one release.
        preferAppwriteData: request.settings.preferDatabaseData,
        enableWorkflowOutputs: request.settings.enableSidebarWorkflowOutputs,
    }

    if (request.settings.mode === 'app_default' && request.settings.provider === 'openrouter') {
        return {
            ...request,
            settings: {
                ...mappedSettings,
                mode: 'app_default',
                provider: 'openrouter',
                model: '',
                apiKey: '',
                baseUrl: '',
                enableSidebarWorkflowOutputs: request.settings.enableSidebarWorkflowOutputs,
            } as CopilotTransportSettings,
        };
    }

    return {
        ...request,
        settings: {
            ...mappedSettings,
            enableSidebarWorkflowOutputs: request.settings.enableSidebarWorkflowOutputs,
        } as CopilotTransportSettings,
    };
}

export async function getProfile(symbol: string, signal?: AbortSignal): Promise<EquityProfileResponse> {
    return fetchAPI<EquityProfileResponse>(`/equity/${symbol}/profile`, {
        timeout: 20000,
        signal,
    });
}


// Quote data for real-time price information
export interface QuoteData {
    symbol: string;
    price: number | null;
    open: number | null;
    day_open?: number | null;
    high: number | null;
    day_high?: number | null;
    low: number | null;
    day_low?: number | null;
    prevClose: number | null;
    prev_close?: number | null;
    reference_price?: number | null;
    ref_price?: number | null;
    change: number | null;
    change_1d?: number | null;
    changePct: number | null;
    change_pct?: number | null;
    changePercent?: number | null;
    volume: number | null;
    value: number | null;
    updatedAt: string | null;
    updated_at?: string | null;
    price_unit?: 'VND' | 'index_points' | 'unknown';
    as_of?: string | null;
    upstream_source?: string | null;
}

export interface QuoteResponse {
    symbol?: string;
    data: QuoteData | null;
    cached?: boolean;
    error?: string | null;
    meta?: {
        source?: string | null;
        upstream_source?: string | null;
        as_of?: string | null;
        stale?: boolean | null;
    } | null;
}

export async function getQuote(symbol: string, signal?: AbortSignal): Promise<QuoteResponse> {
    // Quote data can be slow, use 20s timeout
    return fetchAPI<QuoteResponse>(`/equity/${symbol}/quote`, {
        timeout: 20000,
        signal
    });
}

export async function getCompanyNews(
    symbol: string,
    options?: { limit?: number }
): Promise<CompanyNewsResponse> {
    return fetchAPI<CompanyNewsResponse>(`/equity/${symbol}/news`, {
        params: {
            limit: options?.limit,
        },
    });
}

export async function getFundamentalAnalysis(symbol: string, signal?: AbortSignal): Promise<FundamentalAnalysisResponse> {
    return fetchAPI<FundamentalAnalysisResponse>(`/equity/${symbol}/fundamental-analysis`, {
        timeout: 20000,
        signal,
    });
}

export type WorldNewsRegion = 'vietnam' | 'asia' | 'us' | 'europe' | 'middleeast' | 'africa' | 'latam' | 'oceania' | 'global';
export type WorldNewsCategory = 'markets' | 'economy' | 'business' | 'geopolitics' | 'technology';
export type WorldNewsLanguage = 'vi' | 'en';

export interface WorldNewsArticle {
    id: string;
    title: string;
    summary: string | null;
    source_id: string;
    source: string;
    source_domain: string;
    source_url: string;
    feed_url: string;
    url: string;
    published_at: string | null;
    region: WorldNewsRegion;
    category: WorldNewsCategory;
    language: WorldNewsLanguage;
    tags: string[];
    relevance_score: number;
    live: boolean;
}

export interface WorldNewsFailedFeed {
    source_id: string;
    source: string;
    source_domain: string;
    source_url: string;
    feed_url: string;
    failed_at: string;
    reason: string;
}

export interface WorldNewsFeedResponse {
    articles: WorldNewsArticle[];
    total: number;
    fetched_at: string;
    source_count: number;
    feed_count: number;
    failed_feed_count: number;
    failed_feeds?: WorldNewsFailedFeed[];
    region: WorldNewsRegion | null;
    category: WorldNewsCategory | null;
    language: WorldNewsLanguage | null;
    source: string | null;
    freshness_hours: number;
}

export interface WorldNewsSourceInfo {
    id: string;
    name: string;
    domain: string;
    region: WorldNewsRegion;
    category: WorldNewsCategory;
    language: WorldNewsLanguage;
    tier: number;
    homepage_url: string;
    feed_urls: string[];
    country_code: string;
    country_name: string;
    latitude: number;
    longitude: number;
    map_region: string;
}

export interface WorldNewsSourcesResponse {
    sources: WorldNewsSourceInfo[];
    total: number;
}

export interface WorldNewsMapBucket {
    id: string;
    label: string;
    region: string;
    country_code: string;
    country_name: string;
    latitude: number;
    longitude: number;
    article_count: number;
    source_count: number;
    failed_feed_count: number;
    failed_feeds?: WorldNewsFailedFeed[];
    top_category: WorldNewsCategory | null;
    top_sources: string[];
    latest_headline: string | null;
    latest_published_at: string | null;
    latest_articles: WorldNewsArticle[];
}

export interface WorldNewsMapResponse {
    buckets: WorldNewsMapBucket[];
    total_articles: number;
    source_count: number;
    feed_count: number;
    failed_feed_count: number;
    failed_feeds?: WorldNewsFailedFeed[];
    fetched_at: string;
    region: WorldNewsRegion | null;
    category: WorldNewsCategory | null;
    language: WorldNewsLanguage | null;
    freshness_hours: number;
}

export async function getWorldNews(options?: {
    region?: WorldNewsRegion;
    category?: WorldNewsCategory;
    language?: WorldNewsLanguage;
    source?: string;
    customFeedUrl?: string;
    customSourceName?: string;
    limit?: number;
    freshnessHours?: number;
    signal?: AbortSignal;
}): Promise<WorldNewsFeedResponse> {
    return fetchAPI<WorldNewsFeedResponse>('/news/world', {
        params: {
            region: options?.region,
            category: options?.category,
            language: options?.language,
            source: options?.source,
            custom_feed_url: options?.customFeedUrl,
            custom_source_name: options?.customSourceName,
            limit: options?.limit,
            freshness_hours: options?.freshnessHours,
        },
        signal: options?.signal,
        timeout: 20000,
    });
}

export async function getWorldNewsSources(options?: {
    region?: WorldNewsRegion;
    category?: WorldNewsCategory;
    language?: WorldNewsLanguage;
    signal?: AbortSignal;
}): Promise<WorldNewsSourcesResponse> {
    return fetchAPI<WorldNewsSourcesResponse>('/news/world/sources', {
        params: {
            region: options?.region,
            category: options?.category,
            language: options?.language,
        },
        signal: options?.signal,
        timeout: 10000,
    });
}

export async function getWorldNewsMap(options?: {
    region?: WorldNewsRegion;
    category?: WorldNewsCategory;
    language?: WorldNewsLanguage;
    customFeedUrl?: string;
    customSourceName?: string;
    limit?: number;
    freshnessHours?: number;
    signal?: AbortSignal;
}): Promise<WorldNewsMapResponse> {
    return fetchAPI<WorldNewsMapResponse>('/news/world/map', {
        params: {
            region: options?.region,
            category: options?.category,
            language: options?.language,
            custom_feed_url: options?.customFeedUrl,
            custom_source_name: options?.customSourceName,
            limit: options?.limit,
            freshness_hours: options?.freshnessHours,
        },
        signal: options?.signal,
        timeout: 20000,
    });
}

export async function getCompanyEvents(
    symbol: string,
    options?: { limit?: number }
): Promise<CompanyEventsResponse> {
    return fetchAPI<CompanyEventsResponse>(`/equity/${symbol}/events`, {
        params: {
            limit: options?.limit,
        },
    });
}

export async function getAnalystEstimates(symbol: string): Promise<AnalystEstimatesResponse> {
    return fetchAPI<AnalystEstimatesResponse>(`/equity/${symbol}/estimates`);
}

export async function getShareholders(symbol: string): Promise<ShareholdersResponse> {
    return fetchAPI<ShareholdersResponse>(`/equity/${symbol}/shareholders`);
}

const companyReferenceFetchOptions = { cache: 'no-store', timeoutIncludesBody: true } as const;

export async function getOfficers(symbol: string, signal?: AbortSignal): Promise<OfficersResponse> {
    return fetchAPI<OfficersResponse>(`/equity/${symbol}/officers`, { ...companyReferenceFetchOptions, signal });
}

export async function getIntraday(
    symbol: string,
    options?: { limit?: number; signal?: AbortSignal }
): Promise<IntradayResponse> {
    return fetchAPI<IntradayResponse>(`/equity/${symbol}/intraday`, {
        params: { limit: options?.limit },
        signal: options?.signal,
    });
}

export async function getFinancialRatios(
    symbol: string,
    options?: { period?: string },
    signal?: AbortSignal
): Promise<FinancialRatiosResponse> {
    return fetchAPI<FinancialRatiosResponse>(`/equity/${symbol}/ratios`, {
        params: { period: normalizeFinancialRatioPeriod(options?.period) },
        signal
    });
}

export async function getRatioHistory(
    symbol: string,
    options?: { ratios?: string[]; period?: 'year' | 'quarter'; limit?: number },
    signal?: AbortSignal
): Promise<RatioHistoryResponse> {
    return fetchAPI<RatioHistoryResponse>(`/equity/${symbol}/ratios/history`, {
        params: {
            ratios: options?.ratios?.join(','),
            period: options?.period,
            limit: options?.limit,
        },
        signal,
    });
}

export interface MetricsHistoryResponse {
    symbol: string;
    roe: (number | null)[];
    roa: (number | null)[];
    pe_ratio: (number | null)[];
    pb_ratio: (number | null)[];
    periods: string[];
}


export async function getMetricsHistory(
    symbol: string,
    days: number = 30,
    metrics: string[] = ['roe', 'roa', 'pe_ratio']
): Promise<MetricsHistoryResponse> {
    const params: Record<string, any> = { days };
    // Note: our fetchAPI doesn't support array params directly yet, but we can join them or modify fetchAPI
    // The task suggests appending multiple times. Let's adjust params handling if needed.

    return fetchAPI<MetricsHistoryResponse>(`/equity/${symbol}/metrics/history`, {
        params: {
            days,
            metrics: metrics.join(',')
        },
    });
}


export async function getForeignTrading(
    symbol: string,
    options?: { limit?: number; sessions?: number; window_contract?: 'sessions-v2' }
): Promise<ForeignTradingResponse> {
    return fetchAPI<ForeignTradingResponse>(`/equity/${symbol}/foreign-trading`, {
        params: { limit: options?.limit, sessions: options?.sessions, window_contract: options?.window_contract },
    });
}

export async function getTransactionFlow(
    symbol: string,
    options?: { days?: number }
): Promise<TransactionFlowResponse> {
    return fetchAPI<TransactionFlowResponse>(`/equity/${symbol}/transaction-flow`, {
        params: { days: options?.days },
    });
}

export interface FlowCoverageEntry {
    symbol: string;
    days_with_buckets: number;
}

export interface FlowCoverageResponse {
    window_days: number;
    last_data_date: string | null;
    count: number;
    data: FlowCoverageEntry[];
}

export async function getFlowCoverage(
    options?: { days?: number }
): Promise<FlowCoverageResponse> {
    return fetchAPI<FlowCoverageResponse>(`/market/flow-coverage`, {
        params: { days: options?.days },
    });
}

export type FreshnessStatus = 'fresh' | 'stale' | 'critical' | 'unknown';

/**
 * Additive unit of a published `age_days`. `market_sessions` counts completed
 * sessions; `calendar_days` counts plain Vietnam calendar days. A null or
 * absent basis means the age was not measured — never a third unit.
 */
export type AgeBasis = 'market_sessions' | 'calendar_days' | null;

export interface FreshnessBucket {
    label: string;
    last_data_date: string | null;
    /**
     * Legacy usable maximum: the latest row carrying a usable value. Every
     * older bundle read it with this meaning, so it is never repurposed.
     */
    raw_last_data_date?: string | null;
    /** Additive unrestricted maximum; a raw-only newer row rides only here. */
    latest_raw_data_date?: string | null;
    raw_ahead_of_validation?: boolean | null;
    usable_last_data_date?: string | null;
    settled_last_data_date?: string | null;
    timestamp_basis?: string;
    scope?: string;
    fetched_at?: string | null;
    age_days: number | null;
    age_basis?: AgeBasis;
    status: FreshnessStatus;
    /** Additive timing of a scheduled event date, never a health status. */
    event_timing?: 'upcoming' | 'current' | 'past' | 'unknown' | null;
    reason?:
        | 'latest_sync_unsettled'
        | 'awaiting_settlement_validation'
        | 'future_observation'
        | 'future_event_date'
        | 'current_event_date'
        | 'event_date_only'
        | 'observation_unavailable'
        | null;
    detail: string | null;
}

export interface FreshnessResponse {
    timestamp: string;
    overall: 'fresh' | 'stale' | 'critical';
    buckets: FreshnessBucket[];
}

export async function getMarketFreshness(): Promise<FreshnessResponse> {
    return fetchAPI<FreshnessResponse>(`/market/freshness`);
}

// Phase 2 — public per-source freshness for the Settings → Data Sources tab.
// Mirrors the curated source list defined in
// `apps/api/vnibb/api/v1/market.py` (search "_PUBLIC_SOURCES"). Additive
// fields are optional so a legacy response stays renderable.
export interface DataSourceEntry {
    key: string;
    label: string;
    description: string;
    last_updated: string | null;
    timestamp_basis?: string;
    scope?: string;
    value_basis?: 'ict_date' | 'ict_wall_clock' | 'utc_instant';
    fetched_at?: string | null;
    age_days: number | null;
    age_basis?: AgeBasis;
    /** Always the legacy vocabulary; event timing is a separate field. */
    status: FreshnessStatus;
    /** Legacy informational cadence text. Never a predicted execution. */
    next_sync: string | null;
    next_sync_label?: string | null;
    stale_after_days?: number | null;
    critical_after_days?: number | null;
    raw_last_updated?: string | null;
    usable_last_updated?: string | null;
    validated_last_updated?: string | null;
    crawler_last_seen?: string | null;
    publication_scope?: string | null;
    schedule_status?: string | null;
    worker_heartbeat_at?: string | null;
    schedule_expires_at?: string | null;
    stopped_at?: string | null;
    scheduled_next_run_at?: string | null;
    scheduled_last_run_at?: string | null;
    last_job_outcome_at?: string | null;
    last_job_outcome?: string | null;
    job_group?: string | null;
    source_eligibility?: 'active' | 'pending' | 'unknown' | null;
    /** Absent or `unknown` means the payload did not classify the date. */
    event_timing?: 'upcoming' | 'current' | 'past' | 'unknown' | null;
    /** Corporate actions only: storage write instant (UTC) or null. */
    event_storage_last_written_at?: string | null;
    reason?: string | null;
}

export interface DataSourcesFreshnessResponse {
    timestamp: string;
    /** Monotonic server elapsed time through the evidence timestamp. */
    evidence_read_ms?: number;
    overall: 'fresh' | 'stale' | 'critical';
    sources: DataSourceEntry[];
}

export async function getDataSourcesFreshness(): Promise<DataSourcesFreshnessResponse> {
    const startedAt = beginDataSourcesFreshnessRequest();
    const data = await fetchAPI<DataSourcesFreshnessResponse>(`/market/data-sources/freshness`, { cache: 'no-store' });
    attachDataSourcesFreshnessRequest(data, startedAt);
    return data;
}

export async function getCorrelationMatrix(
    symbol: string,
    options?: { days?: number; top_n?: number }
): Promise<CorrelationMatrixResponse> {
    return fetchAPI<CorrelationMatrixResponse>(`/equity/${symbol}/correlation-matrix`, {
        params: { days: options?.days, top_n: options?.top_n },
    });
}

export async function getSubsidiaries(symbol: string, signal?: AbortSignal): Promise<SubsidiariesResponse> {
    return fetchAPI<SubsidiariesResponse>(`/equity/${symbol}/subsidiaries`, { ...companyReferenceFetchOptions, signal });
}

/**
 * Map every UI period selection to the canonical backend value.
 *
 * UI surfaces send: `FY | Q | Q1 | Q2 | Q3 | Q4 | TTM`. The backend's
 * statement endpoints (`income-statement`, `balance-sheet`, `cash-flow`)
 * canonicalize internally on `year | quarter | ttm`, so we map up-front
 * to keep the wire contract narrow. Per-quarter filtering is still
 * performed client-side via `matchesFinancialQuarterSelection` in
 * `financialPeriods.ts`, so a single `quarter` request fans out into
 * Q1..Q4 in the table without extra HTTP round-trips.
 */
export function normalizeFinancialStatementPeriod(period?: string): string | undefined {
    if (!period) return undefined;
    const upper = period.trim().toUpperCase();
    if (!upper) return undefined;
    if (upper === 'FY' || upper === 'YEAR' || upper === 'ANNUAL' || upper === 'A') return 'year';
    // Use uppercase 'TTM' to match the backend Literal[...] (case-sensitive in pydantic).
    // Mirrors `normalizeFinancialRatioPeriod` so both routes share a single canonical wire token.
    if (upper === 'TTM' || upper === 'TRAILING') return 'TTM';
    if (upper === 'Q' || upper === 'QUARTER' || /^Q[1-4]$/.test(upper)) return 'quarter';
    return upper.toLowerCase();
}

function normalizeFinancialRatioPeriod(period?: string): string | undefined {
    if (!period) return undefined;
    const upper = period.trim().toUpperCase();
    if (!upper) return undefined;
    if (upper === 'FY' || upper === 'YEAR' || upper === 'ANNUAL' || upper === 'A') return 'FY';
    if (upper === 'TTM' || upper === 'TRAILING') return 'TTM';
    if (upper === 'Q' || upper === 'QUARTER' || /^Q[1-4]$/.test(upper)) return 'quarter';
    return upper;
}

export async function getBalanceSheet(
    symbol: string,
    options?: { period?: string; limit?: number }
): Promise<BalanceSheetResponse> {
    return fetchAPI<BalanceSheetResponse>(`/equity/${symbol}/balance-sheet`, {
        params: { period: normalizeFinancialStatementPeriod(options?.period), limit: options?.limit },
    });
}

export async function getIncomeStatement(
    symbol: string,
    options?: { period?: string; limit?: number }
): Promise<IncomeStatementResponse> {
    return fetchAPI<IncomeStatementResponse>(`/equity/${symbol}/income-statement`, {
        params: { period: normalizeFinancialStatementPeriod(options?.period), limit: options?.limit },
    });
}

export async function getCashFlow(
    symbol: string,
    options?: { period?: string; limit?: number }
): Promise<CashFlowResponse> {
    return fetchAPI<CashFlowResponse>(`/equity/${symbol}/cash-flow`, {
        params: { period: normalizeFinancialStatementPeriod(options?.period), limit: options?.limit },
    });
}


export async function getMarketOverview(signal?: AbortSignal): Promise<MarketOverviewResponse> {
    // Market overview is slow (4 indices), use 15s timeout
    return fetchAPI<MarketOverviewResponse>('/market/indices', {
        timeout: 15000,
        signal
    });
}

export interface WorldIndexData {
    symbol: string;
    name: string;
    value: number | null;
    change: number | null;
    change_pct: number | null;
    updated_at?: string | null;
}

export interface WorldIndicesResponse {
    count: number;
    data: WorldIndexData[];
    source: string;
    error?: string | null;
}

export interface ForexRateData {
    currency_code: string;
    currency_name?: string | null;
    buy_cash: number | null;
    buy_transfer: number | null;
    sell: number | null;
    date?: string | null;
}

export interface ForexRatesResponse {
    count: number;
    data: ForexRateData[];
    source: string;
    error?: string | null;
}

export interface CommodityData {
    source: string;
    name?: string | null;
    symbol?: string | null;
    buy_price: number | null;
    sell_price: number | null;
    reference_price?: number | null;
    time?: string | null;
}

export interface CommoditiesResponse {
    count: number;
    data: CommodityData[];
    source: string;
    error?: string | null;
}

export async function getWorldIndices(options?: { limit?: number }): Promise<WorldIndicesResponse> {
    return fetchAPI<WorldIndicesResponse>('/market/world-indices', {
        params: { limit: options?.limit },
        timeout: 20000,
    });
}

export async function getForexRates(options?: { limit?: number }): Promise<ForexRatesResponse> {
    return fetchAPI<ForexRatesResponse>('/market/forex-rates', {
        params: { limit: options?.limit },
        timeout: 20000,
    });
}

export async function getCommodities(options?: { limit?: number }): Promise<CommoditiesResponse> {
    return fetchAPI<CommoditiesResponse>('/market/commodities', {
        params: { limit: options?.limit },
        timeout: 20000,
    });
}

// ============ Screener API ============

export interface ScreenerFilterParams {
    symbol?: string;
    universe?: 'ALL' | 'VN30' | 'VN100' | 'HNX30';
    exchange?: string;
    as_of_date?: string;
    min_listing_age_days?: number;
    target_upside_min?: number;
    industry?: string;
    limit?: number;
    source?: 'VCI';

    // Dynamic Filters
    filters?: string; // JSON FilterGroup
    sort?: string;    // Multi-sort string (e.g. "field:order,field2:order")
    columns?: string;
    // Legacy filters (keep for compatibility)
    pe_min?: number;
    pe_max?: number;
    pb_min?: number;
    pb_max?: number;
    ps_min?: number;
    ps_max?: number;
    roe_min?: number;
    roa_min?: number;
    debt_to_equity_max?: number;
    market_cap_min?: number;
    market_cap_max?: number;
    volume_min?: number;
    sort_by?: string;
    sort_order?: 'asc' | 'desc';
}

export async function getScreenerData(options?: ScreenerFilterParams, signal?: AbortSignal): Promise<ScreenerResponse> {
    // Dynamically build params to include all options
    const params: Record<string, any> = {};
    if (options) {
        Object.entries(options).forEach(([key, value]) => {
            if (value !== undefined) {
                params[key] = value;
            }
        });
    }

    const response = await fetchAPI<ScreenerResponse>('/screener/', {
        params,
        timeout: 45000,
        signal,
    });

    return {
        ...response,
        data: Array.isArray(response.data)
            ? response.data.map((row: any) => {
                const resolvedSymbol = row?.symbol ?? row?.ticker ?? null;
                return {
                    ...row,
                    symbol: resolvedSymbol,
                    ticker: row?.ticker ?? resolvedSymbol,
                };
            })
            : [],
    };
}


// ============ Dashboard API ============

export async function getDashboards(userId = 'anonymous'): Promise<{ count: number; data: Dashboard[] }> {
    void userId;
    return fetchAPI('/dashboard/', {
        auth: 'optional',
        headers: withDashboardClientHeader(),
    });
}

export async function getDashboard(id: number): Promise<Dashboard> {
    return fetchAPI(`/dashboard/${id}`, {
        auth: 'optional',
        headers: withDashboardClientHeader(),
    });
}

export async function createDashboard(data: DashboardCreate): Promise<Dashboard> {
    return fetchAPI('/dashboard/', {
        method: 'POST',
        body: JSON.stringify(data),
        auth: 'optional',
        headers: withDashboardClientHeader(),
    });
}

export async function updateDashboard(
    id: number,
    data: DashboardUpdate
): Promise<Dashboard> {
    if (!Number.isInteger(id) || id <= 0) {
        throw new Error(
            `[dashboard] refusing to PATCH /dashboard/${id} — invalid dashboard id (likely still a local placeholder).`
        );
    }
    try {
        return await fetchAPI(`/dashboard/${id}`, {
            method: 'PATCH',
            body: JSON.stringify(data),
            auth: 'optional',
            headers: withDashboardClientHeader(),
        });
    } catch (error) {
        const message = error instanceof Error ? error.message : String(error);
        throw new Error(`PATCH /dashboard/${id} failed: ${message}`);
    }
}

export async function deleteDashboard(id: number): Promise<void> {
    return fetchAPI(`/dashboard/${id}`, {
        method: 'DELETE',
        auth: 'optional',
        headers: withDashboardClientHeader(),
    });
}

export async function addWidget(dashboardId: number, data: WidgetCreate): Promise<Dashboard> {
    return fetchAPI(`/dashboard/${dashboardId}/widgets`, {
        method: 'POST',
        body: JSON.stringify(data),
        auth: 'optional',
        headers: withDashboardClientHeader(),
    });
}

export async function removeWidget(dashboardId: number, widgetId: number): Promise<void> {
    return fetchAPI(`/dashboard/${dashboardId}/widgets/${widgetId}`, {
        method: 'DELETE',
        auth: 'optional',
        headers: withDashboardClientHeader(),
    });
}

export async function getPublishedSystemDashboardTemplates(): Promise<SystemDashboardTemplateListResponse> {
    return fetchAPI<SystemDashboardTemplateListResponse>('/dashboard/system-layouts/published');
}

export interface AdminSessionResponse {
    id: string;
    role: 'admin';
}

export async function getAdminSession(): Promise<AdminSessionResponse> {
    return fetchAPI<AdminSessionResponse>('/admin/session', { auth: 'required' });
}

export async function getAdminSystemDashboardTemplateBundle(
    dashboardKey: string,
): Promise<SystemDashboardTemplateBundleResponse> {
    return fetchAPI<SystemDashboardTemplateBundleResponse>(`/admin/system-layouts/${dashboardKey}`, {
        auth: 'required',
    });
}

export async function saveAdminSystemDashboardTemplate(
    dashboardKey: string,
    payload: { dashboard: Dashboard; notes?: string; publish?: boolean },
): Promise<SystemDashboardTemplateBundleResponse> {
    return fetchAPI<SystemDashboardTemplateBundleResponse>(`/admin/system-layouts/${dashboardKey}`, {
        method: 'PUT',
        auth: 'required',
        body: payload as unknown as BodyInit,
    });
}

// ============ Listing API ============

export interface SymbolsResponse {
    count: number;
    data: Array<{ symbol: string; organ_name: string | null; exchange?: string | null; industry?: string | null }>;
}

export interface IndustriesResponse {
    count: number;
    data: Array<{
        symbol: string;
        organ_name: string;
        icb_name2: string;
        icb_name3: string;
        icb_name4: string;
    }>;
}

export interface MarketSentimentResponse {
    overall: string;
    bullish_count: number;
    neutral_count: number;
    bearish_count: number;
    total_articles: number;
    bullish_percentage: number;
    bearish_percentage: number;
    trend_direction: string;
}

export interface TrendingAnalysisResponse {
    topics: string[];
    stocks_mentioned: string[];
    sentiment: string;
}

export async function getSymbols(options?: { limit?: number }): Promise<SymbolsResponse> {
    const response = await fetchAPI<Omit<SymbolsResponse, 'data'> & { data: Array<Omit<SymbolsResponse['data'][number], 'organ_name'> & { organName?: string | null; organ_name?: string | null }> }>('/listing/symbols', {
        params: { limit: options?.limit },
    });
    return { ...response, data: response.data.map(({ organName, ...item }) => ({ ...item, organ_name: organName ?? item.organ_name ?? null })) };
}

export async function getSymbolsByExchange(exchange: 'HOSE' | 'HNX' | 'UPCOM'): Promise<SymbolsResponse> {
    return fetchAPI<SymbolsResponse>('/listing/exchanges', {
        params: { exchange },
    });
}

export async function getSymbolsByGroup(group: string): Promise<SymbolsResponse> {
    return fetchAPI<SymbolsResponse>(`/listing/groups/${group}`);
}

export async function getIndustries(): Promise<IndustriesResponse> {
    return fetchAPI<IndustriesResponse>('/listing/industries');
}

export interface TTMSnapshotResponse {
    data: {
        symbol: string;
        income?: Record<string, any> | null;
        balance?: Record<string, any> | null;
        cash_flow?: Record<string, any> | null;
    };
    meta?: { count?: number };
    error?: string | null;
}

export interface GrowthComparisonDetail {
    value?: number | null;
    current?: number | null;
    previous?: number | null;
    negative_base?: boolean;
    transition?: 'loss_to_profit' | 'profit_to_loss' | null;
    unavailable_reason?: string | null;
    field_unavailable_reason?: { current?: string | null; previous?: string | null };
    current_period?: string | null;
    previous_period?: string | null;
    basis_status?: 'confirmed' | 'unconfirmed' | 'incompatible';
    currency?: string | null;
    value_unit?: string | null;
    consolidation_basis?: string | null;
    flow_basis?: string | null;
}

export interface GrowthRatesResponse {
    data: {
        symbol: string;
        yoy: Record<string, number | null>;
        qoq: Record<string, number | null>;
        growth_convention?: 'absolute_prior_denominator';
        growth_formula?: string;
        comparisons?: {
            yoy?: Record<string, GrowthComparisonDetail>;
            qoq?: Record<string, GrowthComparisonDetail>;
        };
        as_of: {
            annual?: string | null;
            quarter?: string | null;
        };
    };
    meta?: { count?: number };
    error?: string | null;
}

export async function getTTMSnapshot(symbol: string): Promise<TTMSnapshotResponse> {
    return fetchAPI<TTMSnapshotResponse>(`/equity/${symbol}/ttm`)
}

export async function getGrowthRates(symbol: string): Promise<GrowthRatesResponse> {
    return fetchAPI<GrowthRatesResponse>(`/equity/${symbol}/growth`)
}

export async function getMarketSentiment(): Promise<MarketSentimentResponse> {
    return fetchAPI<MarketSentimentResponse>('/news/sentiment');
}

export async function getTrendingAnalysis(): Promise<TrendingAnalysisResponse> {
    return fetchAPI<TrendingAnalysisResponse>('/news/trending');
}

// ============ Trading API ============

export interface PriceBoardResponse {
    count: number;
    data: Array<{
        symbol: string;
        price?: number | null;
        ceiling?: number | null;
        floor?: number | null;
        bestBidVol?: number | null;
        bestAskVol?: number | null;
        source?: string | null;
        refreshedAt?: string | null;
    }>;
}

export type ForeignFlowMetric = 'net_volume' | 'net_value';
export type ForeignFlowWindow = '1D' | '5D' | '20D';

export interface ForeignFlowLeaderboardRow {
    symbol: string;
    net_volume: number | null;
    net_value: number | null;
    observations: number;
    settlement_dates: string[];
}

export interface ForeignFlowLeaderboardResponse {
    trade_date: string | null;
    requested_metric: ForeignFlowMetric;
    requested_window: ForeignFlowWindow;
    metric_unit: 'shares' | 'provider_native_value';
    available_settlement_dates: number;
    window_coverage: string;
    settlement_dates: string[];
    source: string;
    source_precedence: string[];
    freshness: string;
    fallback_used: boolean;
    universe_symbols: number;
    symbols_covered: number;
    symbols_unavailable: number;
    available_fields: ForeignFlowMetric[];
    breadth: { positive: number; negative: number; flat: number };
    top_net_buy: ForeignFlowLeaderboardRow[];
    top_net_sell: ForeignFlowLeaderboardRow[];
}

export async function getPriceBoard(symbols: string[]): Promise<PriceBoardResponse> {
    return fetchAPI<PriceBoardResponse>('/trading/price-board', {
        params: { symbols: symbols.slice(0, 50).join(',') },
    });
}

export async function getForeignFlowLeaderboard(
    limit = 10,
    options: { metric?: ForeignFlowMetric; window?: ForeignFlowWindow } = {},
): Promise<ForeignFlowLeaderboardResponse> {
    return fetchAPI<ForeignFlowLeaderboardResponse>('/market/foreign-flow-leaderboard', {
        params: {
            limit: Math.min(Math.max(limit, 1), 50),
            metric: options.metric ?? 'net_volume',
            window: options.window ?? '1D',
        },
    });
}

// ============ Derivatives API ============

export interface DerivativesContractsResponse {
    count: number;
    data: Array<{ symbol: string; name: string; expiry: string }>;
}

export interface DerivativesHistoryResponse {
    count: number;
    symbol: string;
    data: Array<{
        time: string;
        open: number;
        high: number;
        low: number;
        close: number;
        volume: number;
    }>;
}

export async function getDerivativesContracts(): Promise<DerivativesContractsResponse> {
    return fetchAPI<DerivativesContractsResponse>('/derivatives/contracts');
}

export async function getDerivativesHistory(
    symbol: string,
    options?: { startDate?: string; endDate?: string }
): Promise<DerivativesHistoryResponse> {
    return fetchAPI<DerivativesHistoryResponse>(`/derivatives/${symbol}/history`, {
        params: {
            start_date: options?.startDate,
            end_date: options?.endDate,
        },
    });
}

// ============ Additional Equity Endpoints ============

export interface PriceDepthResponse extends IntradayEnvelope {
    data: {
        symbol: string;
        entries: Array<{
            level?: number;
            price?: number;
            bid_vol?: number;
            ask_vol?: number;
            price_status?: string;
        }>;
        total_bid_volume?: number;
        total_ask_volume?: number;
        last_price?: number;
        last_volume?: number;
        reference_price?: number;
        snapshot_time?: string | null;
        is_stale?: boolean;
        market_status?: string | null;
        price_source?: string | null;
        unit_corrected?: boolean;
    };
}

export interface InsiderDealsResponse {
    count: number;
    data: Array<{
        id: string;
        person_name: string;
        position: string;
        transaction_type: string;
        quantity: number;
        price: number;
        date: string;
    }>;
}

export interface DividendRecord {
    symbol?: string;
    source?: string | null;
    source_event_id?: string | null;
    revision?: number | null;
    source_url?: string | null;
    observation_basis?: 'retained_dividend_record' | 'verified_event';
    dataset?: 'dividends' | 'company_events';
    observation_id?: number;
    status?: 'observed' | 'announced' | 'scheduled' | 'confirmed' | 'paid';
    published_at?: string | null;
    event_date?: string | null;
    ex_date?: string | null;
    record_date?: string | null;
    payment_date?: string | null;
    type?: string | null;
    dividend_type?: string | null;
    cash_dividend?: number | null;
    currency?: 'VND' | null;
    cash_unit?: 'VND/share' | null;
    stock_dividend?: number | null;
    stock_unit?: 'percent_of_existing_shares' | null;
    dividend_ratio?: number | null;
    fiscal_year?: number | null;
    issue_year?: number | null;
    year?: number | null;
    annual_dps?: null;
    dividend_yield?: null;
    description?: string | null;
}

export type DividendActionDate = 'ex_date' | 'record_date' | 'payment_date';

export interface DividendDiscrepancy {
    code: string;
    dataset: 'dividends' | 'company_events';
    observation_id: number;
    source?: string | null;
    source_event_id?: string | null;
    revision?: number | null;
    distribution_type?: 'cash' | 'stock' | 'mixed' | null;
    fiscal_year?: number | null;
    observed_date?: string | null;
    observed_date_type?: DividendActionDate | 'event_date' | 'publication_date' | null;
}

export interface DividendCoverage {
    scope: 'retained_observations';
    status: 'partial' | 'unavailable';
    latest_covered_date: string | null;
    latest_covered_date_type: DividendActionDate | null;
    admitted_count: number;
    discrepancy_count: number;
    discrepancies: DividendDiscrepancy[];
    payout_window_certified: false;
    annual_dps_unavailable_reason: 'uncertified_payout_window';
    yield_unavailable_reason: 'uncertified_payout_window_and_price_basis';
}

export interface DividendsResponse {
    count?: number;
    data: DividendRecord[];
    meta?: {
        count?: number;
        limit?: number;
        coverage?: DividendCoverage;
    };
    error?: string | null;
}

export interface TradingStatsResponse {
    symbol: string;
    data: {
        high_52w: number;
        low_52w: number;
        avg_volume_10d: number;
        avg_volume_30d: number;
        beta: number;
    };
}

export type MicrostructureInput = 'trade_ticks' | 'price_depth' | 'daily_prices';

export interface MicrostructureResponse extends IntradayEnvelope {
    meta?: (IntradayMeta & {
        input_errors?: Partial<Record<MicrostructureInput, string>>;
        trade_as_of_basis?: 'admitted_trade_time' | 'completed_tick_session' | null;
    }) | null;
    data: {
        symbol: string;
        source: string;
        data_quality: Record<string, string>;
        unsupported_reasons: string[];
        deep_trades: {
            quality: string;
            latest_cvd: number;
            total_aggressive_buy_volume: number;
            total_aggressive_sell_volume: number;
            bars: Array<{
                time: string;
                aggressive_buy_volume: number;
                aggressive_sell_volume: number;
                unknown_volume: number;
                delta: number;
                cumulative_delta: number;
                trade_count: number;
            }>;
        };
        volume_profile: {
            quality: string;
            poc_price: number | null;
            vah_price: number | null;
            val_price: number | null;
            total_volume: number;
            bins: Array<{
                price: number;
                volume: number;
                buy_volume?: number;
                sell_volume?: number;
            }>;
        };
        vwap: {
            quality: string;
            points: Array<{
                time: string;
                volume: number;
                vwap: number | null;
                upper1: number | null;
                lower1: number | null;
                upper2: number | null;
                lower2: number | null;
            }>;
        };
        price_action: {
            quality: string;
            trend: string;
            candles: Array<Record<string, unknown>>;
            swings: Array<Record<string, unknown>>;
        };
        footprint: {
            quality: string;
            bars: Array<Record<string, unknown>>;
        };
    };
}

export async function getMicrostructureAnalysis(
    symbol: string,
    options?: {
        features?: string[];
        interval?: string;
        lookbackDays?: number;
        valueAreaPct?: number;
        fractalWindow?: number;
        imbalanceRatio?: number;
    },
    signal?: AbortSignal,
): Promise<MicrostructureResponse> {
    return fetchAPI<MicrostructureResponse>(`/microstructure/${symbol}`, {
        params: {
            features: options?.features?.join(','),
            interval: options?.interval,
            lookback_days: options?.lookbackDays,
            value_area_pct: options?.valueAreaPct,
            fractal_window: options?.fractalWindow,
            imbalance_ratio: options?.imbalanceRatio,
        },
        timeout: 45000,
        signal,
    });
}

export async function getPriceDepth(symbol: string, signal?: AbortSignal): Promise<PriceDepthResponse> {
    return fetchAPI<PriceDepthResponse>(`/equity/${symbol}/orderbook`, { signal });
}

export async function getInsiderDeals(
    symbol: string,
    options?: { limit?: number }
): Promise<InsiderTrade[]> {
    return fetchAPI<InsiderTrade[]>(`/insider/${symbol}/deals`, {
        params: { limit: options?.limit },
    });
}

export async function getRecentInsiderDeals(
    options?: { limit?: number }
): Promise<InsiderTrade[]> {
    return fetchAPI<InsiderTrade[]>('/insider/recent', {
        params: { limit: options?.limit },
    });
}

export async function getInsiderSentiment(
    symbol: string,
    days = 90
): Promise<InsiderSentiment> {
    return fetchAPI<InsiderSentiment>(`/insider/${symbol}/sentiment`, {
        params: { days },
    });
}

export async function getBlockTrades(
    options?: { symbol?: string; limit?: number }
): Promise<BlockTrade[]> {
    return fetchAPI<BlockTrade[]>('/insider/block-trades', {
        params: {
            symbol: options?.symbol,
            limit: options?.limit
        },
    });
}

export async function getInsiderAlerts(
    options?: { userId?: number; unreadOnly?: boolean; limit?: number }
): Promise<InsiderAlert[]> {
    const response = await fetchAPI<InsiderAlert[] | { data?: InsiderAlert[] }>('/alerts/insider', {
        params: {
            user_id: options?.userId,
            unread_only: options?.unreadOnly,
            limit: options?.limit,
        },
    });
    // Trust boundary. The bell panel iterates this synchronously, so a malformed
    // body must not reach it — but it must also not masquerade as a healthy empty
    // feed ("No alert activity"). Rejecting routes it to the panel's existing
    // error path, which is the truthful state.
    if (Array.isArray(response)) return response;
    if (Array.isArray(response?.data)) return response.data;
    throw new Error('Unexpected alerts payload');
}

export async function markAlertRead(alertId: number): Promise<InsiderAlert> {
    return fetchAPI<InsiderAlert>(`/alerts/${alertId}/read`, {
        method: 'PUT',
    });
}

export async function getAlertSettings(userId: number): Promise<AlertSettings> {
    return fetchAPI<AlertSettings>('/alerts/settings', {
        params: { user_id: userId },
    });
}

export async function updateAlertSettings(
    userId: number,
    settings: Partial<AlertSettings>
): Promise<AlertSettings> {
    return fetchAPI<AlertSettings>('/alerts/settings', {
        method: 'PUT',
        params: { user_id: userId },
        body: JSON.stringify(settings),
    });
}

export async function getDividends(symbol: string): Promise<DividendsResponse> {
    return fetchAPI<DividendsResponse>(`/equity/${symbol}/dividends`);
}

export async function getTradingStats(symbol: string): Promise<TradingStatsResponse> {
    return fetchAPI<TradingStatsResponse>(`/equity/${symbol}/trading-stats`);
}

// ============ Top Movers API ============

export interface TopMoverData {
    symbol: string;
    index: string;
    last_price?: number;
    price_change?: number;
    price_change_pct?: number;
    volume?: number;
    value?: number;
    avg_volume_20d?: number;
    volume_spike_pct?: number;
    updated_at?: string | null;
    is_last_session?: boolean;
    session_label?: string | null;
}

export interface TopMoversResponse {
    type: string;
    index: string;
    count: number;
    data: TopMoverData[];
    updated_at?: string | null;
    error?: string | null;
    is_last_session?: boolean;
    session_label?: string | null;
}

export async function getTopGainers(options?: {
    index?: 'VNINDEX' | 'HNX' | 'VN30';
    limit?: number;
}): Promise<TopMoversResponse> {
    return fetchAPI<TopMoversResponse>('/trading/top-gainers', {
        params: { index: options?.index, limit: options?.limit },
    });
}

export async function getTopLosers(options?: {
    index?: 'VNINDEX' | 'HNX' | 'VN30';
    limit?: number;
}): Promise<TopMoversResponse> {
    return fetchAPI<TopMoversResponse>('/trading/top-losers', {
        params: { index: options?.index, limit: options?.limit },
    });
}

export async function getTopVolume(options?: {
    index?: 'VNINDEX' | 'HNX' | 'VN30';
    limit?: number;
}): Promise<TopMoversResponse> {
    return fetchAPI<TopMoversResponse>('/trading/top-volume', {
        params: { index: options?.index, limit: options?.limit },
    });
}

export async function getTopValue(options?: {
    index?: 'VNINDEX' | 'HNX' | 'VN30';
    limit?: number;
}): Promise<TopMoversResponse> {
    return fetchAPI<TopMoversResponse>('/trading/top-value', {
        params: { index: options?.index, limit: options?.limit },
    });
}

export async function getTopMovers(options?: {
    type?: 'gainer' | 'loser' | 'volume' | 'value';
    index?: 'VNINDEX' | 'HNX' | 'VN30';
    limit?: number;
}): Promise<TopMoversResponse> {
    return fetchAPI<TopMoversResponse>('/market/top-movers', {
        params: {
            type: options?.type,
            index: options?.index,
            limit: options?.limit
        },
    });
}

// Sector Top Movers
export interface SectorStockData {
    symbol: string;
    price?: number;
    change?: number;
    change_pct?: number;
    volume?: number;
    market_cap?: number | null;
    market_cap_provenance?: MarketCapProvenance | null;
}

export interface SectorTopMoversData {
    sector: string;
    sector_vi?: string;
    stocks: SectorStockData[];
}

export interface SectorTopMoversResponse {
    count: number;
    type: string;
    sectors?: SectorTopMoversData[];
    data?: SectorTopMoversData[];
    updated_at?: string;
}

export interface SectorCatalogEntry {
    name: string;
    name_en: string;
    symbols: string[];
    keywords?: string[];
    icb_codes?: string[];
}

export type SectorCatalogResponse = Record<string, SectorCatalogEntry>;

export async function getSectorsCatalog(options?: {
    symbolLimit?: number;
}): Promise<SectorCatalogResponse> {
    return fetchAPI<SectorCatalogResponse>('/sectors', {
        params: {
            symbol_limit: options?.symbolLimit,
        },
    });
}

export async function getSectorTopMovers(options?: {
    type?: 'gainers' | 'losers';
    limit?: number;
    source?: 'VCI';

}): Promise<SectorTopMoversResponse> {
    const params = {
        type: options?.type,
        limit: options?.limit,
        source: options?.source,
    };

    try {
        return await fetchAPI<SectorTopMoversResponse>('/sectors/top-movers', { params });
    } catch {
        return fetchAPI<SectorTopMoversResponse>('/trading/sector-top-movers', { params });
    }
}

// ============ Sector Performance API ============

export interface StockBrief {
    symbol: string;
    price?: number | null;
    changePct?: number | null;
}

export interface SectorPerformanceData {
    sectorId: string;
    sectorName: string;
    sectorNameEn: string;
    changePct?: number | null;
    topGainer?: StockBrief | null;
    topLoser?: StockBrief | null;
    totalStocks: number;
    stocks: StockBrief[];
}

export interface SectorPerformanceResponse {
    count: number;
    data: SectorPerformanceData[];
}

export async function getSectorPerformance(_options?: {
    source?: 'VCI';

}): Promise<SectorPerformanceResponse> {
    return fetchAPI<SectorPerformanceResponse>('/market/sector-performance');
}

export interface SectorBoardStock {
    symbol: string;
    price?: number | null;
    change_pct?: number | null;
    volume?: number | null;
    market_cap?: number | null;
    market_cap_provenance?: MarketCapProvenance | null;
    color: string;
}

export interface SectorBoardSector {
    name: string;
    change_pct: number | null;
    stocks: SectorBoardStock[];
}

export interface SectorBoardResponse {
    market_summary: Record<string, { value?: number | null; change_pct?: number | null; time?: string | null }>;
    sectors: SectorBoardSector[];
    sort_by: string;
    limit_per_sector: number;
    updated_at?: string | null;
}

export async function getSectorBoard(options?: {
    limit_per_sector?: number;
    sectors?: string;
    sort_by?: 'volume' | 'market_cap' | 'change_pct';
}): Promise<SectorBoardResponse> {
    return fetchAPI<SectorBoardResponse>('/market/sector-board', { params: options });
}

export interface MoneyFlowTrailPoint {
    date: string;
    s_trend?: number | null;
    s_strength?: number | null;
}

export interface MoneyFlowTrendStock {
    symbol: string;
    name?: string | null;
    sector?: string | null;
    price?: number | null;
    change_pct?: number | null;
    s_trend?: number | null;
    s_strength?: number | null;
    quadrant: string;
    color: string;
    trail: MoneyFlowTrailPoint[];
}

export interface MoneyFlowTrendResponse {
    timeframe: 'short' | 'medium' | 'long';
    benchmark: string;
    center: [number, number];
    reference_symbol?: string | null;
    sector?: string | null;
    stocks: MoneyFlowTrendStock[];
    updated_at?: string | null;
}

export async function getMoneyFlowTrend(options?: {
    symbol?: string;
    symbols?: string;
    sector?: string;
    timeframe?: 'short' | 'medium' | 'long';
    trail_length?: number;
}): Promise<MoneyFlowTrendResponse> {
    return fetchAPI<MoneyFlowTrendResponse>('/market/money-flow-trend', { params: options });
}

export type ResearchRssSource = 'cafef' | 'vietstock' | 'vnexpress'

export interface ResearchRssItem {
    title: string
    url: string
    published_at?: string | null
    description?: string | null
}

export interface ResearchRssFeedResponse {
    source: ResearchRssSource
    count: number
    data: ResearchRssItem[]
    fetched_at: string
    error?: string | null
}

export async function getResearchRssFeed(
    source: ResearchRssSource,
    limit = 10
): Promise<ResearchRssFeedResponse> {
    return fetchAPI<ResearchRssFeedResponse>('/market/research/rss-feed', {
        params: {
            source,
            limit,
        },
        timeout: 15000,
    })
}

// ============ Ownership & Rating API ============

export interface OwnershipData {
    symbol: string;
    owner_name?: string;
    owner_type?: string;
    shares?: number;
    ownership_pct?: number;
    change_shares?: number;
    change_pct?: number;
    report_date?: string;
}

export interface OwnershipResponse {
    symbol: string;
    count: number;
    data: OwnershipData[];
}

export interface GeneralRatingData {
    symbol: string;
    valuation_score?: number;
    financial_health_score?: number;
    business_model_score?: number;
    business_operation_score?: number;
    overall_score?: number;
    industry_rank?: number;
    industry_total?: number;
    recommendation?: string;
    target_price?: number;
    upside_pct?: number;
}

export interface GeneralRatingResponse {
    symbol: string;
    data: GeneralRatingData;
}

export async function getOwnership(symbol: string): Promise<OwnershipResponse> {
    return fetchAPI<OwnershipResponse>(`/equity/${symbol}/ownership`);
}

export async function getRating(symbol: string): Promise<GeneralRatingResponse> {
    return fetchAPI<GeneralRatingResponse>(`/equity/${symbol}/rating`);
}

// ============ Financials API ============

export interface FinancialStatementData {
    symbol: string;
    period: string;
    statement_type: string;
    revenue?: number;
    gross_profit?: number;
    operating_income?: number;
    net_income?: number;
    ebitda?: number;
    eps?: number;
    eps_diluted?: number;
    cost_of_revenue?: number;
    pre_tax_profit?: number;
    profit_before_tax?: number;
    tax_expense?: number;
    interest_expense?: number;
    depreciation?: number;
    selling_general_admin?: number;
    research_development?: number;
    other_income?: number;
    total_assets?: number;
    current_assets?: number;
    fixed_assets?: number;
    total_liabilities?: number;
    current_liabilities?: number;
    long_term_liabilities?: number;
    short_term_debt?: number;
    long_term_debt?: number;
    total_equity?: number;
    retained_earnings?: number;
    cash_and_equivalents?: number;
    cash?: number;
    inventory?: number;
    accounts_receivable?: number;
    accounts_payable?: number;
    customer_deposits?: number;
    goodwill?: number;
    intangible_assets?: number;
    operating_cash_flow?: number;
    investing_cash_flow?: number;
    financing_cash_flow?: number;
    free_cash_flow?: number;
    net_change_in_cash?: number;
    net_cash_flow?: number;
    capex?: number;
    capital_expenditure?: number;
    dividends_paid?: number;
    stock_repurchased?: number;
    debt_repayment?: number;
    raw_data?: Record<string, unknown>;
}

export interface FinancialsResponse {
    symbol: string;
    statement_type: string;
    period: string;
    count: number;
    data: FinancialStatementData[];
}

export async function getFinancials(
    symbol: string,
    options?: {
        type?: 'income' | 'balance' | 'cashflow';
        period?: 'year' | 'quarter' | 'FY' | 'Q1' | 'Q2' | 'Q3' | 'Q4' | 'TTM';
        limit?: number;
    }
): Promise<FinancialsResponse> {
    return fetchAPI<FinancialsResponse>(`/equity/${symbol}/financials`, {
        params: {
            statement_type: options?.type,
            period: options?.period,
            limit: options?.limit,
        },
    });
}

// ============ Comparison Analysis API ============

export interface MetricDefinition {
    id?: string;
    key?: string;
    name?: string;
    label?: string;
    format?: string;
}

export interface StockMetrics {
    symbol: string;
    name?: string | null;
    price?: number | null;
    changePct?: number | null;
    marketCap?: number | null;
    peRatio?: number | null;
    pbRatio?: number | null;
    roe?: number | null;
    roa?: number | null;
    eps?: number | null;
    dividendYield?: number | null;
    volume?: number | null;
    high52w?: number | null;
    low52w?: number | null;
    beta?: number | null;
    debtEquity?: number | null;
    revenueGrowth?: number | null;
}

export type ValuationKey = 'ev_ebitda' | 'ps_ratio';
export interface ValuationEvidence {
    origin?: 'screener' | 'persisted_ratio' | 'provider_ratio' | null;
    source?: string | null;
    fiscal_period?: string | null;
    valuation_as_of?: string | null;
    denominator_basis?: string | null;
}
export type ValuationBasis = Partial<Record<ValuationKey, ValuationEvidence | null>>;

export interface StockComparison {
    valuation_basis?: ValuationBasis | null;
    symbol: string;
    company_name: string;
    metrics: Record<string, number | null>;
}

export interface ComparisonResponse {
    metrics: MetricDefinition[];
    stocks: StockComparison[];
    period: string;
    generated_at?: string;
}

export type ComparisonPerformancePeriod = '1M' | '3M' | '6M' | '1Y' | '3Y' | '5Y' | 'YTD' | 'ALL'

export interface ComparisonPerformancePoint {
    date: string
    [symbol: string]: string | number
}

export async function getComparisonPerformance(
    symbols: string[],
    period: ComparisonPerformancePeriod = '1M'
): Promise<ComparisonPerformancePoint[]> {
    return fetchAPI<ComparisonPerformancePoint[]>('/comparison/performance', {
        params: {
            symbols: symbols.join(','),
            period,
        },
    })
}


export async function compareStocks(symbols: string[], period: string = "FY"): Promise<ComparisonResponse> {
    return fetchAPI<ComparisonResponse>('/comparison', {
        params: {
            symbols: symbols.join(','),
            period
        },
    });
}


// Peer Companies API
export interface PeerCompany {
    symbol: string;
    name?: string | null;
    market_cap?: number | null;
    pe_ratio?: number | null;
    sector?: string | null;
    industry?: string | null;
}

export interface PeersResponse {
    symbol: string;
    sector?: string | null;
    industry?: string | null;
    count: number;
    peers: PeerCompany[];
}

export interface SearchTickerResult {
    symbol: string;
    name: string;
    type: 'vn_stock' | 'crypto' | 'index' | 'us_stock';
    exchange?: string | null;
    tv_symbol?: string | null;
}

export interface SearchTickersResponse {
    count: number;
    results: SearchTickerResult[];
}

export async function searchTickers(query: string, options?: { limit?: number }): Promise<SearchTickersResponse> {
    return fetchAPI<SearchTickersResponse>('/search/tickers', {
        params: { q: query, limit: options?.limit },
    });
}

export async function getPeerCompanies(symbol: string, limit = 5): Promise<PeersResponse> {
    return fetchAPI<PeersResponse>(`/equity/${symbol}/peers`, {
        params: { limit },
    });
}

// ============ Quant API ============

export type QuantPeriod = '1M' | '6M' | '1Y' | '3Y' | '5Y' | 'ALL'
export type SeasonalityGranularity = 'monthly' | 'weekly' | 'daily' | 'hourly'

export type QuantMetric =
    | 'seasonality'
    | 'volume_delta'
    | 'rsi_seasonal'
    | 'gap_stats'
    | 'bollinger'
    | 'atr'
    | 'sortino'
    | 'calmar'
    | 'macd_crossovers'
    | 'parkinson_volatility'
    | 'garch_volatility'
    | 'ema_respect'
    | 'drawdown_recovery'
    | 'benchmark_risk'

export interface GarchVolatilityMetric {
    omega?: number | null
    alpha?: number | null
    beta?: number | null
    persistence?: number | null
    current_conditional_vol_pct?: number | null
    long_run_vol_pct?: number | null
    note?: string | null
    series?: Array<{
        date?: string | null
        conditional_vol_pct?: number | null
        long_run_vol_pct?: number | null
    }>
}

export interface QuantResponse {
    data: {
        symbol: string
        period: QuantPeriod
        adjustment_mode?: 'raw' | 'adjusted'
        computed_at: string
        last_data_date?: string | null
        metrics: Record<string, unknown> & { garch_volatility?: GarchVolatilityMetric }
        warning?: string | null
    }
    meta?: {
        count?: number
    } & QuantPriceDiagnostics
    error?: string | null
}

export interface SeasonalityMatrixRow {
    row_key: string
    column: string
    label: string
    start_date?: string
    return_pct: number | null
}

export interface SeasonalityMatrixResponse {
    data: {
        symbol: string
        period: QuantPeriod
        granularity: SeasonalityGranularity
        adjustment_mode?: 'raw' | 'adjusted'
        computed_at: string
        last_data_date?: string | null
        source: string
        columns: string[]
        rows: SeasonalityMatrixRow[]
        averages: Record<string, number | null>
        best_period?: string | null
        worst_period?: string | null
        hit_rate_pct?: number | null
        current_period?: SeasonalityMatrixRow | null
        warning?: string | null
        data_quality_note?: string | null
    }
    meta?: {
        count?: number
    }
    error?: string | null
}

export interface QuantBacktestRequest {
    period?: QuantPeriod
    as_of_date?: string
    initial_capital?: number
    fee_bps?: number
    source?: 'VCI'
    adjustment_mode?: 'raw' | 'adjusted'
    strategy?: {
        type: 'moving_average_crossover'
        fast_window?: number
        slow_window?: number
    }
}

export interface QuantBacktestTrade {
    signal_date?: string | null
    entry_date?: string | null
    exit_signal_date?: string | null
    exit_date?: string | null
    entry_price?: number | null
    exit_price?: number | null
    pnl?: number | null
    return_pct?: number | null
    holding_days?: number | null
    status?: string | null
}

export interface QuantBasis {
    include_latest_quote?: boolean
    period?: string
    start_date?: string
    end_date?: string
    adjustment_mode?: string
    source?: string
    objective?: string
    fast_windows?: number[]
    slow_windows?: number[]
    // Server-stated run parameters (issue #106): a backtest and a sweep cell are
    // only comparable when these match.
    initial_capital?: number
    fee_bps?: number
    execution?: string
    fast_window?: number
    slow_window?: number
    sharpe_convention?: string
}

export interface QuantPriceDiagnostics {
    unit_status?: string | null
    observed_session_count?: number | null
    excluded_session_count?: number | null
    excluded_price_unit_dates?: string[] | null
    unresolved_excluded_dates?: string[] | null
}

export interface QuantBacktestResponse {
    data: {
        symbol: string
        strategy: Record<string, unknown>
        period: QuantPeriod
        as_of_date: string
        adjustment_mode?: 'raw' | 'adjusted'
        computed_at: string
        last_data_date?: string | null
        metrics: Record<string, number | null>
        equity_curve_summary: {
            points?: Array<{ date: string; equity: number | null; position?: number }>
            start_date?: string
            end_date?: string
            data_points?: number
            min_equity?: number | null
            max_equity?: number | null
        }
        trades: QuantBacktestTrade[]
        warnings?: string[]
        basis?: QuantBasis
    }
    meta?: {
        count?: number
        data_points?: number
        last_data_date?: string | null
    } & QuantPriceDiagnostics
    error?: string | null
}

export interface QuantSweepRequest {
    period?: QuantPeriod
    initial_capital?: number
    fee_bps?: number
    source?: 'VCI'
    adjustment_mode?: 'raw' | 'adjusted'
    fast_windows?: number[]
    slow_windows?: number[]
    objective?: 'total_return_pct' | 'sharpe_daily_rf0' | 'max_drawdown_pct' | 'annualized_return_pct'
}

export interface QuantSweepCell {
    fast_window: number
    slow_window: number
    total_return_pct?: number | null
    annualized_return_pct?: number | null
    max_drawdown_pct?: number | null
    sharpe_daily_rf0?: number | null
    trade_count?: number | null
    win_rate_pct?: number | null
    exposure_pct?: number | null
    final_equity?: number | null
    data_points?: number | null
    open_trade_count?: number | null
    sample_trades?: QuantBacktestTrade[]
}

export interface QuantSweepResponse {
    data: {
        symbol: string
        period: QuantPeriod
        adjustment_mode?: 'raw' | 'adjusted'
        objective: QuantSweepRequest['objective']
        computed_at: string
        last_data_date?: string | null
        best?: QuantSweepCell | null
        cells: QuantSweepCell[]
        warnings?: string[]
        basis?: QuantBasis
    }
    meta?: {
        count?: number
        data_points?: number
        last_data_date?: string | null
    } & QuantPriceDiagnostics
    error?: string | null
}

export async function getQuantMetrics(
    symbol: string,
    options?: {
        period?: QuantPeriod
        metrics?: QuantMetric[]
        source?: 'VCI'
        adjustmentMode?: 'raw' | 'adjusted'
    }
): Promise<QuantResponse> {
    return fetchAPI<QuantResponse>(`/quant/${symbol}`, {
        params: {
            period: options?.period ?? '5Y',
            metrics: options?.metrics?.join(','),
            source: options?.source,
            adjustment_mode: options?.adjustmentMode,
        },
        timeout: 30000,
    })
}

export async function getSeasonalityMatrix(
    symbol: string,
    options?: {
        granularity?: SeasonalityGranularity
        period?: QuantPeriod
        source?: 'VCI'
        adjustmentMode?: 'raw' | 'adjusted'
    }
): Promise<SeasonalityMatrixResponse> {
    return fetchAPI<SeasonalityMatrixResponse>(`/quant/${symbol}/seasonality-matrix`, {
        params: {
            granularity: options?.granularity ?? 'monthly',
            period: options?.period ?? '5Y',
            source: options?.source,
            adjustment_mode: options?.adjustmentMode,
        },
        timeout: 45000,
    })
}

export async function runQuantBacktest(
    symbol: string,
    request?: QuantBacktestRequest
): Promise<QuantBacktestResponse> {
    const body = {
        period: request?.period ?? '5Y',
        as_of_date: request?.as_of_date,
        initial_capital: request?.initial_capital ?? 100_000_000,
        fee_bps: request?.fee_bps ?? 15,
        source: request?.source,
        adjustment_mode: request?.adjustment_mode ?? 'adjusted',
        strategy: {
            type: 'moving_average_crossover',
            fast_window: request?.strategy?.fast_window ?? 20,
            slow_window: request?.strategy?.slow_window ?? 50,
        },
    }
    return fetchAPI<QuantBacktestResponse>(`/quant/${symbol}/backtest`, {
        method: 'POST',
        body: body as unknown as BodyInit,
        timeout: 45000,
    })
}

export async function runQuantSweep(
    symbol: string,
    request?: QuantSweepRequest
): Promise<QuantSweepResponse> {
    const body = {
        period: request?.period ?? '5Y',
        initial_capital: request?.initial_capital ?? 100_000_000,
        fee_bps: request?.fee_bps ?? 15,
        source: request?.source,
        adjustment_mode: request?.adjustment_mode ?? 'adjusted',
        fast_windows: request?.fast_windows ?? [10, 20, 50],
        slow_windows: request?.slow_windows ?? [50, 100, 200],
        objective: request?.objective ?? 'sharpe_daily_rf0',
    }
    return fetchAPI<QuantSweepResponse>(`/quant/${symbol}/sweep`, {
        method: 'POST',
        body: body as unknown as BodyInit,
        timeout: 60000,
    })
}

export interface GammaExposureBand {
    strike: number | null;
    offset_pct: number | null;
    net_gamma: number | null;
}

export interface GammaExposurePayload {
    symbol: string;
    period: QuantPeriod;
    adjustment_mode?: 'raw' | 'adjusted';
    computed_at: string;
    last_data_date?: string | null;
    current_close: number | null;
    current_realized_vol_30d_pct: number | null;
    regime_z_score: number | null;
    net_gamma_proxy: number | null;
    dealer_position_proxy: 'long_gamma' | 'short_gamma' | 'neutral' | 'unknown';
    regime_label: string;
    bands: GammaExposureBand[];
    data_quality_note?: string;
}

export interface GammaExposureResponse {
    data: GammaExposurePayload;
    meta?: { count?: number } & QuantPriceDiagnostics;
    error?: string | null;
}

export interface MomentumPeerPoint {
    symbol: string;
    momentum_12_1_pct: number | null;
}

export interface MomentumProfilePayload {
    symbol: string;
    period: QuantPeriod;
    adjustment_mode?: 'raw' | 'adjusted';
    computed_at: string;
    last_data_date?: string | null;
    data_quality_note?: string;
    returns_pct: {
        r1m?: number | null;
        r3m?: number | null;
        r6m?: number | null;
        r12m?: number | null;
        momentum_12_1?: number | null;
    };
    momentum_score: number;
    trend_label: string;
    sector?: string | null;
    sector_rank?: number | null;
    sector_total?: number | null;
    sector_percentile?: number | null;
    peer_distribution: MomentumPeerPoint[];
}

export interface MomentumProfileResponse {
    data: MomentumProfilePayload;
    meta?: { count?: number };
    error?: string | null;
}

export interface EarningsQualitySeriesPoint {
    period: string;
    accruals_ratio_pct?: number | null;
    revenue_quality_pct?: number | null;
    eps?: number | null;
    net_income?: number | null;
    operating_cash_flow?: number | null;
}

export interface EarningsQualityAvailability {
    status: 'available' | 'partial' | 'unavailable';
    unavailable_reason: string | null;
    admitted_periods?: number;
    component_availability?: Record<string, Record<string, string | null>>;
}

export interface EarningsQualityPayload {
    symbol: string;
    computed_at: string;
    // Absent when no period was admitted: a grade or trend implies coverage.
    grade: string | null;
    quality_score: number | null;
    trend: 'Improving' | 'Stable' | 'Declining' | string | null;
    accruals_ratio_pct: number | null;
    revenue_quality_pct: number | null;
    earnings_persistence: number | null;
    component_scores: {
        accrual?: number | null;
        revenue_quality?: number | null;
        persistence?: number | null;
    };
    checks: string[];
    coverage?: EarningsQualityAvailability;
    series: EarningsQualitySeriesPoint[];
}

export interface EarningsQualityResponse {
    data: EarningsQualityPayload;
    meta?: { count?: number };
    error?: string | null;
}

export interface SmartMoneyEvent {
    date: string;
    volume?: number | null;
    value?: number | null;
    type: 'accumulation' | 'distribution' | string;
    source?: string;
}

export interface SmartMoneyPayload {
    symbol: string;
    computed_at: string;
    net_institutional: 'buying' | 'selling' | 'neutral' | string;
    flow_score: number;
    net_foreign_20d_value?: number | null;
    block_buy_20d_value?: number | null;
    block_sell_20d_value?: number | null;
    synthetic_block_bias?: number | null;
    block_trades: SmartMoneyEvent[];
}

export interface SmartMoneyResponse {
    data: SmartMoneyPayload;
    meta?: { count?: number } & QuantPriceDiagnostics;
    error?: string | null;
}

export interface RelativeRotationPoint {
    symbol: string;
    rs_ratio: number | null;
    rs_momentum: number | null;
    quadrant: 'Leading' | 'Weakening' | 'Lagging' | 'Improving' | 'Unknown' | string;
    trail: Array<{
        rs_ratio: number | null;
        rs_momentum: number | null;
    }>;
}

export interface RelativeRotationPayload {
    symbol: string;
    benchmark: string;
    computed_at: string;
    selected: RelativeRotationPoint | null;
    universe: RelativeRotationPoint[];
    coverage?: {
        lookback_days?: number;
        min_overlap_days?: number;
        price_symbol_count?: number;
        benchmark_rows?: number;
        eligible_symbols?: number;
        skipped_symbols?: Array<{
            symbol: string;
            overlap_days?: number;
            reason?: string;
        }>;
    };
}

export interface RelativeRotationResponse {
    data: RelativeRotationPayload;
    meta?: { count?: number };
    error?: string | null;
}

export interface MarketStructureVarianceRatio {
    q: number
    vr: number | null
    z: number | null
    p_value: number | null
}

export interface MarketStructureTestsPayload {
    symbol: string
    period: QuantPeriod
    adjustment_mode?: 'raw' | 'adjusted'
    metric?: string
    computed_at: string
    last_data_date?: string | null
    variance_ratio: MarketStructureVarianceRatio[]
    squared_return_acf: Array<number | null>
    hurst_rs: number | null
    sample_returns: number
    note?: string
    warning?: string | null
}

export interface MarketStructureTestsResponse {
    data: MarketStructureTestsPayload
    meta?: { count?: number }
    error?: string | null
}

export interface PairDiagnosticsPayload {
    symbol: string
    pair_symbol: string
    period: QuantPeriod
    adjustment_mode?: 'raw' | 'adjusted'
    metric?: string
    computed_at: string
    last_data_date?: string | null
    aligned_days: number
    hedge_ratio_ols: number | null
    hedge_intercept: number | null
    adf_tstat: number | null
    adf_critical_values: Record<string, number>
    adf_verdict: string | null
    adf_caveat: string
    half_life_days: number | null
    rolling_correlation_63d: number | null
    spread_z_score: number | null
    note?: string
    warning?: string | null
}

export interface PairDiagnosticsResponse {
    data: PairDiagnosticsPayload
    meta?: { count?: number }
    error?: string | null
}

export async function getMarketStructureTests(
    symbol: string,
    options?: {
        period?: QuantPeriod
        source?: 'VCI'
        adjustmentMode?: 'raw' | 'adjusted'
    }
): Promise<MarketStructureTestsResponse> {
    return fetchAPI<MarketStructureTestsResponse>(`/quant/${symbol}/market-structure-tests`, {
        params: {
            period: options?.period ?? '5Y',
            source: options?.source,
            adjustment_mode: options?.adjustmentMode ?? 'adjusted',
        },
        timeout: 30000,
    })
}

export async function getPairDiagnostics(
    symbol: string,
    other: string,
    options?: {
        period?: QuantPeriod
        source?: 'VCI'
        adjustmentMode?: 'raw' | 'adjusted'
    }
): Promise<PairDiagnosticsResponse> {
    return fetchAPI<PairDiagnosticsResponse>(`/quant/${symbol}/pair/${other}`, {
        params: {
            period: options?.period ?? '3Y',
            source: options?.source,
            adjustment_mode: options?.adjustmentMode ?? 'adjusted',
        },
        timeout: 30000,
    })
}

export async function getGammaExposure(
    symbol: string,
    options?: {
        period?: QuantPeriod;
        source?: 'VCI';
        adjustmentMode?: 'raw' | 'adjusted';
    }
): Promise<GammaExposureResponse> {
    return fetchAPI<GammaExposureResponse>(`/quant/${symbol}/gamma-exposure`, {
        params: {
            period: options?.period ?? '3Y',
            source: options?.source,
            adjustment_mode: options?.adjustmentMode,
        },
        timeout: 30000,
    });
}

export async function getMomentumProfile(
    symbol: string,
    options?: {
        period?: QuantPeriod;
        source?: 'VCI';
        adjustmentMode?: 'raw' | 'adjusted';
    }
): Promise<MomentumProfileResponse> {
    return fetchAPI<MomentumProfileResponse>(`/quant/${symbol}/momentum`, {
        params: {
            period: options?.period ?? '3Y',
            source: options?.source,
            adjustment_mode: options?.adjustmentMode,
        },
        timeout: 30000,
    });
}

export async function getEarningsQuality(symbol: string): Promise<EarningsQualityResponse> {
    return fetchAPI<EarningsQualityResponse>(`/quant/${symbol}/earnings-quality`, {
        timeout: 30000,
    });
}

export async function getSmartMoneyFlow(symbol: string): Promise<SmartMoneyResponse> {
    return fetchAPI<SmartMoneyResponse>(`/quant/${symbol}/smart-money`, {
        timeout: 30000,
    });
}

export async function getRelativeRotation(
    symbol: string,
    options?: {
        lookbackDays?: number;
    }
): Promise<RelativeRotationResponse> {
    return fetchAPI<RelativeRotationResponse>(`/quant/${symbol}/relative-rotation`, {
        params: {
            lookback_days: options?.lookbackDays,
        },
        timeout: 30000,
    });
}

// ============ AI Copilot API ============

export interface WidgetContext {
    widgetType: string;
    symbol: string;
    activeTab?: string | null;
    dataSnapshot?: Record<string, unknown>;
    widgetPayload?: Record<string, unknown> | null;
}

export interface CopilotQuery {
    query: string;
    context?: WidgetContext;
}

export interface CopilotResponse {
    answer: string;
    data?: Record<string, unknown> | null;
    suggested_actions: string[];
    intent?: string | null;
}

export interface PromptTemplate {
    id: string;
    label: string;
    template: string;
    category?: 'analysis' | 'comparison' | 'fundamentals' | 'technical' | 'news' | 'custom';
    recommendedWidgetKeys?: string[];
    isDefault?: boolean;
    source?: string;
    revision?: number;
    scope?: 'symbol' | 'market' | 'symbol_market' | 'matrix';
    requiredEvidenceKinds?: string[];
    limits?: string[];
}

export interface CopilotDocumentContext {
    id: string;
    filename: string;
    contentType?: string | null;
    documentType: string;
    text: string;
    preview: string;
    charCount: number;
}

export interface ModelOption {
    id: string;
    name: string;
    provider: string;
    description?: string | null;
    recommended?: boolean;
    tier?: string | null;
    context_length?: number | null;
    is_free?: boolean;
    pricing?: {
        prompt?: string | null;
        completion?: string | null;
    } | null;
}

export interface CopilotRuntimeConfig {
    provider: string;
    model: string;
    // Backend reports false when no AI key is configured (llm_service.is_available).
    // Older/fallback endpoints omit it, so treat missing as available.
    available?: boolean;
}

export interface CopilotHistoryMessage {
    role: 'user' | 'assistant';
    content: string;
}

export interface CuratedWorkflowSelection {
    id: string;
    revision: number;
    symbol?: string;
}

export interface CopilotStreamRequest {
    message: string;
    context?: WidgetContext | null;
    matrix_selection?: MatrixSelection;
    workflow?: CuratedWorkflowSelection;
    history: CopilotHistoryMessage[];
    settings?: AISettings;
}

type CopilotTransportSettings = AISettings & {
    enableWorkflowOutputs?: boolean;
}

export interface CopilotSourceRef {
    id: string;
    scope?: string;
    kind?: string;
    label?: string;
    source?: string;
    symbol?: string;
    asOf?: string;
    url?: string;
    priority?: number;
    /** True only when the server actually resolved this reference. */
    referenceChecked?: boolean;
    widgetTarget?: CopilotWidgetTarget;
}

export interface CopilotWidgetTarget {
    widgetType: string;
    label?: string;
    symbol?: string;
    config?: Record<string, unknown>;
}

export type CopilotArtifactValueKind = 'text' | 'number' | 'percent' | 'currency' | 'large_number';

export interface CopilotTableArtifactColumn {
    key: string;
    label: string;
    kind?: CopilotArtifactValueKind;
}

export interface CopilotTableArtifact {
    id: string;
    type: 'table';
    title: string;
    description?: string;
    columns: CopilotTableArtifactColumn[];
    rows: Array<Record<string, string | number | null>>;
    sourceIds?: string[];
    widgetTarget?: CopilotWidgetTarget;
}

export interface CopilotChartArtifactSeries {
    key: string;
    label: string;
    color?: string;
}

export interface CopilotChartArtifact {
    id: string;
    type: 'chart';
    title: string;
    description?: string;
    chartType: 'line' | 'bar';
    xKey: string;
    valueKind?: CopilotArtifactValueKind;
    series: CopilotChartArtifactSeries[];
    rows: Array<Record<string, string | number | null>>;
    sourceIds?: string[];
    widgetTarget?: CopilotWidgetTarget;
}

export type CopilotArtifact = CopilotTableArtifact | CopilotChartArtifact;

export interface CopilotActionSuggestion {
    id: string;
    type: 'set_global_symbol' | 'add_widget';
    label: string;
    description?: string;
    confirmText?: string;
    payload: Record<string, unknown>;
    sourceIds?: string[];
}

export interface CopilotFollowUp {
    id: string;
    label: string;
    prompt: string;
    sourceIds?: string[];
}

export interface CopilotReasoningStep {
    eventType: 'INFO' | 'SUCCESS' | 'WARNING' | 'ERROR';
    message: string;
    details?: Record<string, unknown>;
}

export interface CopilotResponseMeta {
    responseId: string;
    provider: string;
    model: string;
    mode: string;
    latencyMs: number;
}

export interface CopilotFeedbackRequest {
    responseId: string;
    vote: 'up' | 'down';
    surface: 'sidebar' | 'widget' | 'analysis';
    notes?: string;
    reasons?: string[];
}

export interface CopilotFeedbackResponse {
    accepted: boolean;
    matched: boolean;
}

export interface AdminAIRuntimeConfigResponse {
    provider: string;
    model: string;
    updated_at?: string | null;
}

export interface CopilotOutcomeRequest {
    responseId: string;
    kind: 'artifact' | 'action';
    itemId: string;
    status: 'shown' | 'executed' | 'failed' | 'liked' | 'disliked';
    surface: 'sidebar' | 'widget' | 'analysis';
    notes?: string;
}

export interface CopilotOutcomeResponse {
    accepted: boolean;
    matched: boolean;
}

export interface AdminAITelemetryOutcome {
    kind: string;
    item_id: string;
    status: string;
    surface: string;
    notes?: string | null;
    recorded_at: string;
}

export interface AdminAITelemetryRecord {
    response_id: string;
    provider: string;
    model: string;
    mode: string;
    latency_ms: number;
    used_source_ids: string[];
    artifact_ids: string[];
    action_ids: string[];
    reasoning_events: Array<Record<string, unknown>>;
    current_symbol?: string | null;
    prompt_preview?: string;
    created_at: string;
    feedback?: {
        vote: string;
        surface: string;
        notes?: string | null;
        reasons?: string[];
        received_at: string;
    } | null;
    outcomes?: AdminAITelemetryOutcome[];
}

export interface AdminAITelemetryResponse {
    count: number;
    data: AdminAITelemetryRecord[];
    summary?: {
        total: number;
        feedback_total: number;
        positive_feedback: number;
        negative_feedback: number;
        acceptance_rate?: number | null;
        average_latency_ms?: number | null;
        artifact_ratings?: { liked: number; disliked: number };
        providers?: string[];
        models?: string[];
        symbols?: string[];
    };
}

export interface AdminAIPromptLibraryResponse {
    count: number;
    data: PromptTemplate[];
    version: number;
    updated_at?: string | null;
    history?: Array<{ version: number; updated_at?: string | null; prompt_count: number }>;
}

export interface AdminProviderStatusResponse {
    environment: string;
    providers: {
        data_backend_requested: string;
        data_backend: string;
        cache_backend: string;
        vnstock_source: string;
        vnstock_timeout_seconds: number;
        vnstock_api_key_configured: boolean;
        openrouter_configured: boolean;
        openrouter_reachable?: boolean;
        openrouter_catalog_source?: string | null;
        openrouter_free_model_count?: number | null;
        openrouter_free_models_url?: string | null;
        ai_runtime_provider?: string | null;
        ai_runtime_model?: string | null;
    };
}

export interface UnitRuntimeConfigResponse {
    usd_vnd_default_rate: number;
    usd_vnd_rates_by_year: Record<string, number>;
    updated_at?: string | null;
}

export interface CopilotStreamEvent {
    chunk?: string;
    done?: boolean;
    error?: string;
    usedSourceIds?: string[];
    sources?: CopilotSourceRef[];
    reasoning?: CopilotReasoningStep;
    artifacts?: CopilotArtifact[];
    actions?: CopilotActionSuggestion[];
    followUps?: CopilotFollowUp[];
    responseMeta?: CopilotResponseMeta;
}

interface RawCopilotSourceRef {
    id?: string;
    scope?: string;
    kind?: string;
    label?: string;
    source?: string;
    symbol?: string;
    as_of?: string;
    url?: string;
    source_url?: string;
    priority?: number;
    reference_checked?: boolean;
    widget_target?: CopilotWidgetTarget;
}

interface RawCopilotReasoningStep {
    eventType?: string;
    event_type?: string;
    message?: string;
    details?: Record<string, unknown>;
}

interface RawCopilotTableArtifactColumn {
    key?: string;
    label?: string;
    kind?: string;
}

interface RawCopilotTableArtifact {
    id?: string;
    type?: string;
    title?: string;
    description?: string;
    columns?: RawCopilotTableArtifactColumn[];
    rows?: Array<Record<string, string | number | null>>;
    sourceIds?: string[];
    source_ids?: string[];
    widgetTarget?: CopilotWidgetTarget;
    widget_target?: CopilotWidgetTarget;
}

interface RawCopilotChartArtifactSeries {
    key?: string;
    label?: string;
    color?: string;
}

interface RawCopilotChartArtifact {
    id?: string;
    type?: string;
    title?: string;
    description?: string;
    chartType?: string;
    chart_type?: string;
    xKey?: string;
    x_key?: string;
    valueKind?: string;
    value_kind?: string;
    series?: RawCopilotChartArtifactSeries[];
    rows?: Array<Record<string, string | number | null>>;
    sourceIds?: string[];
    source_ids?: string[];
    widgetTarget?: CopilotWidgetTarget;
    widget_target?: CopilotWidgetTarget;
}

interface RawCopilotActionSuggestion {
    id?: string;
    type?: string;
    label?: string;
    description?: string;
    confirmText?: string;
    confirm_text?: string;
    payload?: Record<string, unknown>;
    sourceIds?: string[];
    source_ids?: string[];
}

interface RawCopilotFollowUp {
    id?: string;
    label?: string;
    prompt?: string;
    sourceIds?: string[];
    source_ids?: string[];
}

interface RawCopilotResponseMeta {
    responseId?: string;
    response_id?: string;
    provider?: string;
    model?: string;
    mode?: string;
    latencyMs?: number;
    latency_ms?: number;
}

function normalizeWidgetTarget(value: unknown): CopilotWidgetTarget | undefined {
    if (!value || typeof value !== 'object') {
        return undefined;
    }
    const target = value as Record<string, unknown>;
    const widgetType = typeof target.widgetType === 'string' ? target.widgetType : undefined;
    if (!widgetType) {
        return undefined;
    }
    return {
        widgetType,
        label: typeof target.label === 'string' ? target.label : undefined,
        symbol: typeof target.symbol === 'string' ? target.symbol : undefined,
        config: target.config && typeof target.config === 'object' ? target.config as Record<string, unknown> : undefined,
    };
}

function normalizeCopilotStreamEvent(rawEvent: unknown): CopilotStreamEvent {
    const event = (rawEvent && typeof rawEvent === 'object' ? rawEvent : {}) as Record<string, unknown>;
    const rawSources = Array.isArray(event.sources) ? event.sources as RawCopilotSourceRef[] : [];
    const rawArtifacts = Array.isArray(event.artifacts)
        ? event.artifacts as Array<RawCopilotTableArtifact | RawCopilotChartArtifact>
        : [];
    const rawActions = Array.isArray(event.actions) ? event.actions as RawCopilotActionSuggestion[] : [];
    const rawFollowUps = Array.isArray(event.followUps)
        ? event.followUps as RawCopilotFollowUp[]
        : Array.isArray(event.follow_ups)
            ? event.follow_ups as RawCopilotFollowUp[]
            : [];
    const rawResponseMeta = (event.responseMeta && typeof event.responseMeta === 'object'
        ? event.responseMeta
        : event.response_meta && typeof event.response_meta === 'object'
            ? event.response_meta
            : null) as RawCopilotResponseMeta | null;
    const rawReasoning = (event.reasoning && typeof event.reasoning === 'object'
        ? event.reasoning
        : null) as RawCopilotReasoningStep | null;

    return {
        chunk: typeof event.chunk === 'string' ? event.chunk : undefined,
        done: event.done === true,
        error: typeof event.error === 'string' ? event.error : undefined,
        usedSourceIds: Array.isArray(event.usedSourceIds)
            ? event.usedSourceIds.filter((item): item is string => typeof item === 'string')
            : Array.isArray(event.used_source_ids)
                ? event.used_source_ids.filter((item): item is string => typeof item === 'string')
                : undefined,
        sources: rawSources.map((source) => ({
            id: String(source.id || ''),
            scope: typeof source.scope === 'string' ? source.scope : undefined,
            kind: typeof source.kind === 'string' ? source.kind : undefined,
            label: typeof source.label === 'string' ? source.label : undefined,
            source: typeof source.source === 'string' ? source.source : undefined,
            symbol: typeof source.symbol === 'string' ? source.symbol : undefined,
            asOf: typeof source.as_of === 'string' ? source.as_of : undefined,
            url: typeof source.url === 'string' ? source.url : typeof source.source_url === 'string' ? source.source_url : undefined,
            priority: typeof source.priority === 'number' ? source.priority : undefined,
            referenceChecked: source.reference_checked === true,
            widgetTarget: normalizeWidgetTarget(source.widget_target),
        })).filter((source) => Boolean(source.id)),
        artifacts: rawArtifacts.map((artifact) => {
            const normalizedType = String((artifact as RawCopilotChartArtifact).type || '').toLowerCase();
            const normalizedSourceIds = Array.isArray((artifact as RawCopilotChartArtifact).sourceIds)
                ? (artifact as RawCopilotChartArtifact).sourceIds!.filter((item): item is string => typeof item === 'string')
                : Array.isArray((artifact as RawCopilotChartArtifact).source_ids)
                    ? (artifact as RawCopilotChartArtifact).source_ids!.filter((item): item is string => typeof item === 'string')
                    : undefined;

            if (normalizedType === 'chart') {
                const chartArtifact = artifact as RawCopilotChartArtifact;
                return {
                    id: String(chartArtifact.id || ''),
                    type: 'chart' as const,
                    title: String(chartArtifact.title || ''),
                    description: typeof chartArtifact.description === 'string' ? chartArtifact.description : undefined,
                    chartType: ((chartArtifact.chartType || chartArtifact.chart_type || 'line').toLowerCase() as CopilotChartArtifact['chartType']),
                    xKey: String(chartArtifact.xKey || chartArtifact.x_key || ''),
                    valueKind: typeof (chartArtifact.valueKind || chartArtifact.value_kind) === 'string'
                        ? (chartArtifact.valueKind || chartArtifact.value_kind) as CopilotArtifactValueKind
                        : undefined,
                    series: Array.isArray(chartArtifact.series)
                        ? chartArtifact.series
                            .map((series) => ({
                                key: String(series.key || ''),
                                label: String(series.label || ''),
                                color: typeof series.color === 'string' ? series.color : undefined,
                            }))
                            .filter((series) => Boolean(series.key && series.label))
                        : [],
                    rows: Array.isArray(chartArtifact.rows)
                        ? chartArtifact.rows.filter((row) => row && typeof row === 'object')
                        : [],
                    sourceIds: normalizedSourceIds,
                    widgetTarget: normalizeWidgetTarget(chartArtifact.widgetTarget || chartArtifact.widget_target),
                } satisfies CopilotChartArtifact;
            }

            const tableArtifact = artifact as RawCopilotTableArtifact;
            return {
                id: String(tableArtifact.id || ''),
                type: 'table' as const,
                title: String(tableArtifact.title || ''),
                description: typeof tableArtifact.description === 'string' ? tableArtifact.description : undefined,
                columns: Array.isArray(tableArtifact.columns)
                    ? tableArtifact.columns
                        .map((column) => ({
                            key: String(column.key || ''),
                            label: String(column.label || ''),
                            kind: typeof column.kind === 'string'
                                ? column.kind as CopilotArtifactValueKind
                                : undefined,
                        }))
                        .filter((column) => Boolean(column.key && column.label))
                    : [],
                rows: Array.isArray(tableArtifact.rows)
                    ? tableArtifact.rows.filter((row) => row && typeof row === 'object')
                    : [],
                sourceIds: normalizedSourceIds,
                widgetTarget: normalizeWidgetTarget(tableArtifact.widgetTarget || tableArtifact.widget_target),
            } satisfies CopilotTableArtifact;
        }).filter((artifact) => {
            if (artifact.type === 'chart') {
                return Boolean(artifact.id && artifact.title && artifact.xKey && artifact.series.length && artifact.rows.length);
            }
            return Boolean(artifact.id && artifact.title && artifact.columns.length && artifact.rows.length);
        }),
        actions: rawActions.map((action) => ({
            id: String(action.id || ''),
            type: action.type === 'set_global_symbol'
                ? ('set_global_symbol' as const)
                : ('add_widget' as const),
            label: String(action.label || ''),
            description: typeof action.description === 'string' ? action.description : undefined,
            confirmText: typeof action.confirmText === 'string'
                ? action.confirmText
                : typeof action.confirm_text === 'string'
                    ? action.confirm_text
                    : undefined,
            payload: action.payload && typeof action.payload === 'object' ? action.payload : {},
            sourceIds: Array.isArray(action.sourceIds)
                ? action.sourceIds.filter((item): item is string => typeof item === 'string')
                : Array.isArray(action.source_ids)
                    ? action.source_ids.filter((item): item is string => typeof item === 'string')
                    : undefined,
        })).filter((action) => Boolean(action.id && action.label)),
        followUps: rawFollowUps.map((followUp) => ({
            id: String(followUp.id || ''),
            label: String(followUp.label || ''),
            prompt: String(followUp.prompt || ''),
            sourceIds: Array.isArray(followUp.sourceIds)
                ? followUp.sourceIds.filter((item): item is string => typeof item === 'string')
                : Array.isArray(followUp.source_ids)
                    ? followUp.source_ids.filter((item): item is string => typeof item === 'string')
                    : undefined,
        })).filter((followUp) => Boolean(followUp.id && followUp.label && followUp.prompt)),
        responseMeta: rawResponseMeta && typeof (rawResponseMeta.responseId || rawResponseMeta.response_id) === 'string'
            ? {
                responseId: String(rawResponseMeta.responseId || rawResponseMeta.response_id || ''),
                provider: String(rawResponseMeta.provider || ''),
                model: String(rawResponseMeta.model || ''),
                mode: String(rawResponseMeta.mode || ''),
                latencyMs: typeof rawResponseMeta.latencyMs === 'number'
                    ? rawResponseMeta.latencyMs
                    : typeof rawResponseMeta.latency_ms === 'number'
                        ? rawResponseMeta.latency_ms
                        : 0,
            }
            : undefined,
        reasoning: rawReasoning && typeof rawReasoning.message === 'string'
            ? {
                eventType: ((rawReasoning.eventType || rawReasoning.event_type || 'INFO').toUpperCase() as CopilotReasoningStep['eventType']),
                message: rawReasoning.message,
                details: rawReasoning.details,
            }
            : undefined,
    };
}

export async function askCopilot(query: CopilotQuery): Promise<CopilotResponse> {
    return fetchAPI<CopilotResponse>('/copilot/ask', {
        method: 'POST',
        body: JSON.stringify(query),
    });
}

export async function submitCopilotFeedback(
    request: CopilotFeedbackRequest,
): Promise<CopilotFeedbackResponse> {
    return fetchAPI<CopilotFeedbackResponse>('/copilot/feedback', {
        method: 'POST',
        body: JSON.stringify(request),
    });
}

export async function submitCopilotOutcome(
    request: CopilotOutcomeRequest,
): Promise<CopilotOutcomeResponse> {
    return fetchAPI<CopilotOutcomeResponse>('/copilot/outcome', {
        method: 'POST',
        body: JSON.stringify(request),
    });
}

export async function getAdminAITelemetry(
    limit = 25,
    filters: {
        provider?: string;
        model?: string;
        symbol?: string;
        vote?: string;
        surface?: string;
        search?: string;
    } = {},
): Promise<AdminAITelemetryResponse> {
    return fetchAPI<AdminAITelemetryResponse>('/admin/ai-telemetry', {
        auth: 'required',
        params: { limit, ...filters },
        timeout: 20000,
    });
}

export async function getAdminAIPromptLibrary(): Promise<AdminAIPromptLibraryResponse> {
    return fetchAPI<AdminAIPromptLibraryResponse>('/admin/ai-prompts', {
        auth: 'required',
        timeout: 15000,
    });
}

export async function saveAdminAIPromptLibrary(
    prompts: PromptTemplate[],
): Promise<AdminAIPromptLibraryResponse> {
    return fetchAPI<AdminAIPromptLibraryResponse>('/admin/ai-prompts', {
        method: 'PUT',
        auth: 'required',
        body: JSON.stringify({ prompts }),
        timeout: 15000,
    });
}

export async function getAdminAIRuntimeConfig(): Promise<AdminAIRuntimeConfigResponse> {
    return fetchAPI<AdminAIRuntimeConfigResponse>('/admin/ai-runtime', {
        auth: 'required',
        timeout: 15000,
    });
}

export async function getPublicUnitRuntimeConfig(): Promise<UnitRuntimeConfigResponse> {
    return fetchAPI<UnitRuntimeConfigResponse>('/admin/unit-runtime/public', {
        timeout: 10000,
    });
}

export async function getAdminUnitRuntimeConfig(): Promise<UnitRuntimeConfigResponse> {
    return fetchAPI<UnitRuntimeConfigResponse>('/admin/unit-runtime', {
        auth: 'required',
        timeout: 15000,
    });
}

export async function getAdminProviderStatus(): Promise<AdminProviderStatusResponse> {
    return fetchAPI<AdminProviderStatusResponse>('/admin/providers/status', {
        auth: 'required',
        timeout: 15000,
    });
}

export async function getCopilotModelCatalog(provider: 'openrouter' = 'openrouter'): Promise<{ models: ModelOption[] }> {
    return fetchAPI<{ models: ModelOption[] }>('/copilot/models', {
        params: { provider },
        timeout: 15000,
    });
}

export async function getCopilotRuntimeConfig(): Promise<CopilotRuntimeConfig> {
    try {
        return await fetchAPI<CopilotRuntimeConfig>('/copilot/runtime', {
            timeout: 10000,
        });
    } catch (error) {
        if (error instanceof APIError && error.status !== 404) {
            throw error;
        }

        try {
            return await fetchAPI<CopilotRuntimeConfig>('/admin/ai-runtime/public', {
                timeout: 10000,
            });
        } catch {
            return {
                provider: 'openrouter',
                model: 'openai/gpt-4o-mini',
            };
        }
    }
}

export async function createCopilotDocumentContext(file: File): Promise<{ document: CopilotDocumentContext }> {
    const formData = new FormData()
    formData.append('file', file)
    const headers = new Headers()
    const token = await getAuthorizationToken()
    if (token) {
        headers.set('Authorization', `Bearer ${token}`)
    }
    const response = await fetch(`${API_BASE_URL}/copilot/document-context`, {
        method: 'POST',
        headers,
        body: formData,
    })
    if (!response.ok) {
        throw new APIError(await response.text(), response.status, response.statusText)
    }
    return await response.json() as { document: CopilotDocumentContext }
}

export async function saveAdminAIRuntimeConfig(
    model: string,
): Promise<AdminAIRuntimeConfigResponse> {
    return fetchAPI<AdminAIRuntimeConfigResponse>('/admin/ai-runtime', {
        method: 'PUT',
        auth: 'required',
        body: JSON.stringify({ model }),
        timeout: 15000,
    });
}

export async function saveAdminUnitRuntimeConfig(
    usdVndDefaultRate: number,
    usdVndRatesByYear: Record<string, number> = {},
): Promise<UnitRuntimeConfigResponse> {
    return fetchAPI<UnitRuntimeConfigResponse>('/admin/unit-runtime', {
        method: 'PUT',
        auth: 'required',
        body: JSON.stringify({
            usd_vnd_default_rate: usdVndDefaultRate,
            usd_vnd_rates_by_year: usdVndRatesByYear,
        }),
        timeout: 15000,
    });
}

export async function openCopilotChatStream(
    request: CopilotStreamRequest,
    signal?: AbortSignal,
): Promise<Response> {
    const isBrowser = typeof window !== 'undefined';
    if (isBrowser && window.location.protocol === 'https:' && API_BASE_URL.startsWith('http://')) {
        throw new APIError(
            'Mixed content blocked. API URL must use HTTPS for secure pages.',
            0,
            'MixedContent'
        );
    }
    if (isBrowser && !navigator.onLine) {
        throw new APIError('You are offline. Please check your internet connection.', 0, 'Offline');
    }

    const headers = new Headers({
        'Content-Type': 'application/json',
    });

    const token = await getAuthorizationToken();
    if (request.matrix_selection && !token) {
        throw new APIError('Sign in to send a Matrix selection.', 401, 'Unauthorized');
    }
    if (token) {
        headers.set('Authorization', `Bearer ${token}`);
    }
    const { matrix_selection: selection, ...payload } = buildCopilotRequestPayload(request);
    const handoff: MatrixHandoff | undefined = selection ? { matrix_run_ref: selection.snapshot_id, candidate_ids: selection.result_ids } : undefined;

    return fetch(`${API_BASE_URL}/copilot/chat/stream`, {
        method: 'POST',
        headers,
        body: JSON.stringify({ ...payload, ...handoff }),
        signal,
    });
}

export async function consumeCopilotStream(
    response: Response,
    handlers: {
        onChunk?: (chunk: string) => void;
        onReasoning?: (reasoning: CopilotReasoningStep) => void;
        onDone?: (event: CopilotStreamEvent) => void;
    } = {},
): Promise<void> {
    if (!response.ok) {
        const errorText = await response.text();
        throw new APIError(errorText || `API Error: ${response.status}`, response.status, response.statusText);
    }

    const reader = response.body?.getReader();
    if (!reader) {
        throw new APIError('No response body', response.status, response.statusText);
    }

    const decoder = new TextDecoder();
    let buffer = '';

    while (true) {
        const { value, done } = await reader.read();
        if (done) {
            break;
        }

        buffer += decoder.decode(value, { stream: true });
        const events = buffer.split('\n\n');
        buffer = events.pop() || '';

        for (const eventBlock of events) {
            const dataLine = eventBlock
                .split('\n')
                .find((line) => line.startsWith('data: '));

            if (!dataLine) {
                continue;
            }

            let event: CopilotStreamEvent;
            try {
                event = normalizeCopilotStreamEvent(JSON.parse(dataLine.slice(6)));
            } catch {
                continue;
            }

            if (event.error) {
                throw new APIError(event.error, response.status, response.statusText);
            }

            if (event.chunk) {
                handlers.onChunk?.(event.chunk);
            }

            if (event.reasoning) {
                handlers.onReasoning?.(event.reasoning);
            }

            if (event.done) {
                handlers.onDone?.(event);
            }
        }
    }

    if (buffer.trim().startsWith('data: ')) {
        const trailing = buffer.trim().slice(6);
        let event: CopilotStreamEvent;
        try {
            event = normalizeCopilotStreamEvent(JSON.parse(trailing));
        } catch {
            // Ignore incomplete trailing chunks.
            return;
        }

        if (event.error) {
            throw new APIError(event.error, response.status, response.statusText);
        }
        if (event.chunk) {
            handlers.onChunk?.(event.chunk);
        }
        if (event.reasoning) {
            handlers.onReasoning?.(event.reasoning);
        }
        if (event.done) {
            handlers.onDone?.(event);
        }
    }
}


export async function getCopilotSuggestions(): Promise<{ suggestions: string[] }> {
    return fetchAPI<{ suggestions: string[] }>('/copilot/suggestions');
}

export async function getCopilotPrompts(): Promise<{ prompts: PromptTemplate[] }> {
    return fetchAPI<{ prompts: PromptTemplate[] }>('/copilot/prompts');
}

// ============ Data Export API ============

export function getExportUrl(endpoint: string, params: Record<string, string | number>): string {
    const searchParams = new URLSearchParams();
    Object.entries(params).forEach(([key, value]) => {
        if (value !== undefined) {
            searchParams.append(key, String(value));
        }
    });
    return `${API_BASE_URL}${endpoint}?${searchParams.toString()}`;
}

export async function exportFinancials(
    symbol: string,
    options: {
        type: 'income' | 'balance' | 'cashflow';
        period?: 'year' | 'quarter';
        limit?: number;
        format?: 'csv' | 'excel';
    }
): Promise<void> {
    const url = getExportUrl(`/export/financials/${symbol}`, {
        statement_type: options.type,
        period: options.period || 'year',
        limit: options.limit || 5,
        format: options.format || 'excel'
    });

    // Trigger download by opening in new window/tab or creating a link
    window.open(url, '_blank');
}

export async function exportHistorical(
    symbol: string,
    options: {
        startDate?: string;
        endDate?: string;
        interval?: string;
        format?: 'csv' | 'excel';
    }
): Promise<void> {
    const params: Record<string, string | number> = {
        format: options.format || 'csv'
    };
    if (options.startDate) params.start_date = options.startDate;
    if (options.endDate) params.end_date = options.endDate;
    if (options.interval) params.interval = options.interval;

    const url = getExportUrl(`/export/historical/${symbol}`, params);
    window.open(url, '_blank');
}

// ============ Analysis / Technical API ============

export async function getTechnicalIndicators(
    symbol: string,
    options?: { lookbackDays?: number }
): Promise<any> {
    return fetchAPI(`/analysis/ta/${symbol}`, { params: options });
}

export async function getFullTechnicalAnalysis(
    symbol: string,
    options?: { timeframe?: string; lookbackDays?: number }
): Promise<FullTechnicalAnalysis> {
    return fetchAPI<FullTechnicalAnalysis>(`/analysis/ta/${symbol}/full`, { params: options });
}

export async function getTechnicalHistory(
    symbol: string,
    options?: { days?: number }
): Promise<{ symbol: string; indicators: any[] }> {
    return fetchAPI<{ symbol: string; indicators: any[] }>(`/analysis/ta/${symbol}/history`, { params: options });
}

export async function getIchimokuSeries(
    symbol: string,
    options?: { period?: '1M' | '3M' | '6M' | '1Y' | '3Y' | '5Y' }
): Promise<IchimokuSeriesResponse> {
    return fetchAPI<IchimokuSeriesResponse>(`/analysis/ta/${symbol}/ichimoku`, {
        params: { period: options?.period || '1Y' },
    });
}

export async function getFibonacciRetracement(
    symbol: string,
    options?: { lookbackDays?: number; direction?: 'auto' | 'up' | 'down' }
): Promise<FibonacciRetracementResponse> {
    return fetchAPI<FibonacciRetracementResponse>(`/analysis/ta/${symbol}/fibonacci`, {
        params: {
            lookback_days: options?.lookbackDays,
            direction: options?.direction || 'auto',
        },
    });
}

// ============ Market Heatmap API ============

export interface HeatmapStock {
    symbol: string;
    name: string;
    sector: string;
    industry?: string | null;
    market_cap: number | null;
    market_cap_provenance: MarketCapProvenance | null;
    size_value: number;
    price: number;
    change: number;
    change_pct: number;
    volume?: number | null;
}

export interface SectorGroup {
    sector: string;
    stocks: HeatmapStock[];
    total_market_cap: number | null;
    total_size_value: number;
    cap_count: number;
    avg_change_pct: number | null;
    stock_count: number;
}

export interface HeatmapResponse {
    count: number;
    group_by: string;
    color_metric: string;
    size_metric: string;
    sectors: SectorGroup[];
    cached: boolean;
    updated_at?: string | null;
    price_updated_at?: string | null;
    constituents_as_of?: string | null;
    constituents_stale?: boolean;
    partial?: boolean;
}

export interface MarketBreadthExchangeRow {
    exchange: 'HOSE' | 'HNX' | 'UPCOM';
    total: number;
    advancers: number;
    decliners: number;
    unchanged: number;
    ad_ratio?: number | null;
    pct_above_sma20?: number | null;
    pct_above_sma50?: number | null;
    new_highs_52w: number;
    new_lows_52w: number;
}

export interface MarketBreadthResponse {
    count: number;
    data: MarketBreadthExchangeRow[];
    updated_at?: string | null;
    error?: string | null;
}

export interface EarningsSeasonItem {
    symbol: string;
    name: string;
    exchange?: string | null;
    period: string;
    updated_at?: string | null;
    revenue?: number | null;
    net_income?: number | null;
    eps?: number | null;
    gross_margin?: number | null;
    revenue_yoy?: number | null;
    earnings_yoy?: number | null;
    gross_margin_delta?: number | null;
    score?: number | null;
    signal: string;
}

export interface EarningsSeasonResponse {
    count: number;
    season?: string | null;
    data: EarningsSeasonItem[];
    updated_at?: string | null;
    error?: string | null;
}

export async function getMarketBreadth(): Promise<MarketBreadthResponse> {
    return fetchAPI<MarketBreadthResponse>('/market/breadth');
}

export async function getEarningsSeason(options?: {
    limit?: number;
    exchange?: string;
}): Promise<EarningsSeasonResponse> {
    return fetchAPI<EarningsSeasonResponse>('/market/earnings-season', {
        params: { limit: options?.limit, exchange: options?.exchange },
    });
}

export async function getMarketHeatmap(options?: {
    group_by?: 'sector' | 'industry' | 'vn30' | 'hnx30';
    color_metric?: 'change_pct' | 'weekly_pct' | 'monthly_pct' | 'ytd_pct';
    size_metric?: 'market_cap' | 'volume' | 'value_traded';
    exchange?: 'HOSE' | 'HNX' | 'UPCOM' | 'ALL';
    limit?: number;
    use_cache?: boolean;
}): Promise<HeatmapResponse> {
    return fetchAPI<HeatmapResponse>('/market/heatmap', { params: options });
}

export interface IndustryBubblePoint {
    symbol: string;
    name: string;
    sector: string;
    industry?: string | null;
    x: number;
    y: number;
    size: number;
    market_cap?: number | null;
    market_cap_provenance?: MarketCapProvenance | null;
    price?: number | null;
    change_pct?: number | null;
    color: string;
    is_reference: boolean;
}

export interface IndustryBubbleResponse {
    sector: string;
    reference_symbol: string;
    x_metric: string;
    y_metric: string;
    size_metric: string;
    top_n: number;
    sector_average: {
        x?: number | null;
        y?: number | null;
    };
    data: IndustryBubblePoint[];
    updated_at?: string | null;
}

export async function getIndustryBubble(options: {
    symbol: string;
    x_metric?: string;
    y_metric?: string;
    size_metric?: string;
    top_n?: number;
}): Promise<IndustryBubbleResponse> {
    return fetchAPI<IndustryBubbleResponse>('/market/industry-bubble', { params: options });
}

// ============ RS Rating API ============

export type RSPriceUnit = 'VND' | 'index_points' | 'unknown';

export interface RSStockItem {
    symbol: string;
    company_name?: string | null;
    rs_rating: number;
    rs_rank?: number | null;
    price?: number | null;
    /** The stored price's own unit evidence; never inferred from magnitude. */
    price_unit?: RSPriceUnit | null;
    price_source?: string | null;
    /** Observation date of `price`, never the request or fetch time. */
    price_asof?: string | null;
    /** Date the RS score was calculated. */
    rating_asof?: string | null;
    industry?: string | null;
}

export interface RSGainerItem extends RSStockItem {
    rs_rating_prev: number;
    rs_rating_change: number;
}

export interface RSLeadersResponse {
    leaders: RSStockItem[];
    total: number;
    sector?: string | null;
}

export interface RSLaggardsResponse {
    laggards: RSStockItem[];
    total: number;
    sector?: string | null;
}

export interface RSGainersResponse {
    gainers: RSGainerItem[];
    total: number;
    lookback_days: number;
}

export interface RSRatingResponse {
    symbol: string;
    rs_rating: number;
    rs_rank?: number | null;
    snapshot_date: string;
}

export async function getRSLeaders(options?: {
    limit?: number;
    sector?: string;
}): Promise<RSLeadersResponse> {
    return fetchAPI<RSLeadersResponse>('/rs/leaders', {
        params: {
            limit: options?.limit,
            sector: options?.sector,
        },
    });
}

export async function getRSLaggards(options?: {
    limit?: number;
    sector?: string;
}): Promise<RSLaggardsResponse> {
    return fetchAPI<RSLaggardsResponse>('/rs/laggards', {
        params: {
            limit: options?.limit,
            sector: options?.sector,
        },
    });
}

export async function getRSGainers(options?: {
    limit?: number;
    lookbackDays?: number;
}): Promise<RSGainersResponse> {
    return fetchAPI<RSGainersResponse>('/rs/gainers', {
        params: {
            limit: options?.limit,
            lookback_days: options?.lookbackDays,
        },
    });
}

export async function getRSRating(symbol: string): Promise<RSRatingResponse> {
    return fetchAPI<RSRatingResponse>(`/rs/${symbol}`);
}

export async function getRSHistory(symbol: string, limit: number = 250): Promise<Array<{ time: string; value: number }>> {
    return fetchAPI<Array<{ time: string; value: number }>>(`/rs/${symbol}/history`, {
        params: { limit }
    });
}

// ============ Chart Data API ============

export interface ChartDataPoint {
    time: string;
    open: number;
    high: number;
    low: number;
    close: number;
    volume: number;
    price_unit?: 'VND' | 'index_points' | 'unknown';
    price_source?: string | null;
}

export interface ChartDataResponse {
    symbol: string;
    period: string;
    count: number;
    data: ChartDataPoint[];
}

export async function getChartData(
    symbol: string,
    period: string = '5Y',
    signal?: AbortSignal
): Promise<ChartDataResponse> {
    return fetchAPI<ChartDataResponse>(`/chart-data/${symbol}`, {
        params: { period },
        timeout: 30000,
        signal,
    });
}

// ============ Admin Data Health API ============

export interface DataHealthTableEntry {
    count: number
    latest: string | null
    freshness: 'fresh' | 'recent' | 'stale' | 'critical' | 'unknown'
    age_seconds: number | null
    age_days: number | null
}

export interface DataHealthAlert {
    table: string
    freshness: 'stale' | 'critical' | 'unknown'
    days_stale: number | null
    severity: 'warning' | 'critical'
}

export interface AdminDataHealthResponse {
    timestamp: string
    tables: Record<string, DataHealthTableEntry>
    staleness_alerts: DataHealthAlert[]
    summary: {
        fresh?: number
        recent?: number
        stale?: number
        critical?: number
        unknown?: number
    }
}

export interface AdminAutoBackfillJob {
    job: string
    reason: string
    args: Record<string, unknown>
}

export interface AdminAutoBackfillResponse {
    timestamp: string
    dry_run: boolean
    threshold_days: number
    stale_tables: string[]
    selected_symbol_count: number
    selected_symbols_preview: string[]
    jobs: AdminAutoBackfillJob[]
    jobs_scheduled: number
}

export async function getAdminDataHealth(): Promise<AdminDataHealthResponse> {
    return fetchAPI<AdminDataHealthResponse>('/admin/data-health', {
        auth: 'required',
        timeout: 20000,
    })
}

export async function triggerAdminDataHealthAutoBackfill(options?: {
    daysStale?: number
    limitSymbols?: number
    dryRun?: boolean
}): Promise<AdminAutoBackfillResponse> {
    return fetchAPI<AdminAutoBackfillResponse>('/admin/data-health/auto-backfill', {
        method: 'POST',
        auth: 'required',
        params: {
            days_stale: options?.daysStale,
            limit_symbols: options?.limitSymbols,
            dry_run: options?.dryRun ?? true,
        },
        timeout: 30000,
    })
}
