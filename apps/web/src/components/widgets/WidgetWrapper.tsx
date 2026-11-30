// Enhanced Widget Wrapper with OpenBB-style controls and sync integration

'use client';

import React, { useCallback, useState, useEffect, useLayoutEffect, useMemo, useRef, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { withInjectedWidgetProps } from './widgetChildProps';
import {
    Download,
    FileJson,
    FileSpreadsheet,
    Image,
    Copy,
    Minimize2,
    Settings,
    Move,
    MoreHorizontal,
    BadgeInfo,
} from 'lucide-react';
import { WidgetCapabilityPanel } from './WidgetCapabilityPanel';
import { useDashboard } from '@/contexts/DashboardContext';
import { useGlobalMarketsSymbol } from '@/contexts/GlobalMarketsSymbolContext';
import { useWidgetGroups } from '@/contexts/WidgetGroupContext';
import { WidgetGroupId } from '@/types/widget';
import type { WidgetType } from '@/types/dashboard';
import { TickerCombobox } from './TickerCombobox';
import { WidgetGroupSelector } from './WidgetGroupSelector';
import {
    WidgetParameterDropdown,
    WidgetMultiSelectDropdown,
    type WidgetParameter,
    type ParameterOption
} from './WidgetParameterDropdown';
import { WidgetHeaderVisibilityProvider } from '@/components/ui/WidgetContainer';
import { WidgetToolbar } from '@/components/ui/WidgetToolbar';
import { WidgetSkeleton } from '@/components/ui/widget-skeleton';
import { WidgetErrorBoundary } from './ErrorBoundary';
import { MaximizedWidgetPortal } from './MaximizedWidgetPortal';
import { useProfile } from '@/lib/queries';
import { logClientError } from '@/lib/clientLogger';
import {
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuTrigger,
    DropdownMenuSub,
    DropdownMenuSubTrigger,
    DropdownMenuSubContent
} from '@/components/ui/dropdown-menu';
import { isTradingViewWidget, usesTradingViewWidgetSymbol } from '@/lib/tradingViewWidgets';
import {
    GROUP_TICKER_SCOPE,
    readTickerScope,
    resolveWidgetSymbol,
    type TickerScope,
    type TickerScopeMode,
} from '@/lib/widgetScope';
import { getWidgetLayoutInsight } from '@/lib/dashboardIntelligence';
import { ANALYTICS_EVENTS, captureAnalyticsEvent } from '@/lib/analytics';
import { cn } from '@/lib/utils';
import { exportCompanyReferenceStatusCSV, exportToCSV, exportToJSON, exportToPNG, type ExportProvenance } from '@/lib/exportWidget';
import { WidgetHealthChip } from '@/components/ui/WidgetHealthChip';
import { deriveWidgetHealth } from '@/lib/widgetHealth';
import { getWidgetExportData, type WidgetRuntime } from '@/lib/widgetRuntime';
import { buildPriceHistoryRuntime, PriceChartScopeContext, usePriceChartScope } from '@/lib/priceChartScope';
import { buildCompanyReferenceRuntime, isCompanyReferenceWidget } from '@/lib/companyReferenceRuntime';
import { projectFinancialRatioAgentSample } from './financialRatioValues';

type WidgetRuntimePayload = { readonly __widgetRuntime?: WidgetRuntime };

function readWidgetRuntime(data: unknown) {
    return data && typeof data === 'object' && !Array.isArray(data)
        ? (data as WidgetRuntimePayload).__widgetRuntime
        : undefined;
}

function readAdmittedWidgetData(data: unknown, runtime = readWidgetRuntime(data)) {
    if (runtime?.layoutHint?.empty && runtime.exportData === undefined) return null;
    return getWidgetExportData(data);
}

// Outgoing context allowlist, not another runtime schema. The additive fields
// can be forwarded when published without making older producers supply them.
const agentProvenanceFields = new Set([
    'sourceLabel', 'updatedAt', 'fetchedAt', 'period', 'periodScope', 'units', 'basis',
    'coverage', 'adjustmentMode', 'cached', 'stale', 'localOnly', 'expectedClosedSession',
    'observationStatus', 'refreshStatus', 'admissionReason',
]);
const agentCoverageDateFields = new Set([
    'requestedStart', 'requestedEnd', 'observedStart', 'observedEnd', 'lastValidatedSession',
]);
const agentCoverageCountFields = new Set(['requestedSessions', 'observedSessions', 'gapSessions']);
const MAX_AGENT_QUALIFIER_LENGTH = 500;
const MAX_AGENT_WARNINGS = 5;

function projectAgentCoverageDetail(detail: unknown) {
    if (!detail || typeof detail !== 'object' || Array.isArray(detail)) return undefined;

    const fields: Record<string, string | number | boolean | null> = {};
    for (const [key, value] of Object.entries(detail)) {
        if (agentCoverageDateFields.has(key)) {
            if (value === null || (typeof value === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(value)
                && new Date(value).toJSON()?.slice(0, 10) === value)) fields[key] = value;
        } else if (agentCoverageCountFields.has(key)) {
            if (value === null || (typeof value === 'number' && Number.isSafeInteger(value) && value >= 0)) fields[key] = value;
        } else if (key === 'calendarVerified' && (value === null || typeof value === 'boolean')) {
            fields[key] = value;
        }
    }
    return Object.keys(fields).length ? fields : undefined;
}

function projectAgentProvenance(provenance: Partial<ExportProvenance>, widgetType: WidgetType) {
    const publicFields: Record<string, string | number | boolean | null | string[]> = {};
    let coverageDetail: ReturnType<typeof projectAgentCoverageDetail>;
    const entries: [string, unknown][] = Object.entries(provenance);
    for (const [key, value] of entries) {
        if (key === 'coverageDetail') {
            coverageDetail = projectAgentCoverageDetail(value);
            continue;
        }
        if (!agentProvenanceFields.has(key)) continue;
        if (typeof value === 'string') publicFields[key] = value.slice(0, MAX_AGENT_QUALIFIER_LENGTH);
        else if (value === null || typeof value === 'boolean' || (typeof value === 'number' && Number.isFinite(value))) {
            publicFields[key] = value;
        } else if (value instanceof Date && (key === 'updatedAt' || key === 'fetchedAt')) {
            publicFields[key] = value.toJSON();
        }
    }

    if (isCompanyReferenceWidget(widgetType) && provenance.failureKind) {
        publicFields.failureKind = provenance.failureKind;
        const failedAt = provenance.failedAt;
        if (typeof failedAt === 'string') publicFields.failedAt = failedAt;
        // These widgets publish only the bounded public reasons from their reference queries.
        if (provenance.warnings?.length) publicFields.warnings = provenance.warnings.slice(0, 1);
    }

    // Cash Flow publishes admission/withholding notices here. Other publishers
    // can put raw refresh errors in the same field; don't forward those messages.
    if (widgetType === 'cash_flow' && provenance.warnings?.length) {
        publicFields.warnings = provenance.warnings.slice(0, MAX_AGENT_WARNINGS)
            .map(warning => warning.slice(0, MAX_AGENT_QUALIFIER_LENGTH));
    }
    return coverageDetail ? { ...publicFields, coverageDetail } : publicFields;
}

// Multi-select parameter interface
export interface WidgetMultiSelectParam {
    id: string;
    label: string;
    currentValues: string[];
    options: ParameterOption[];
    onChange: (values: string[]) => void;
}

export interface WidgetWrapperProps {
    id: string; // Widget Instance ID
    title: string;
    widgetType: WidgetType;
    children: ReactNode;
    symbol?: string; // Current symbol passed to child
    tabId: string;
    dashboardId: string;
    syncGroupId?: number;
    widgetGroup?: WidgetGroupId;
    isEditing?: boolean;
    isCollapsed?: boolean;

    showTickerSelector?: boolean;
    showGroupLabels?: boolean; // Controls visibility of sync badge
    parameters?: WidgetParameter[]; // Inline parameter controls (OpenBB-style)
    multiSelectParams?: WidgetMultiSelectParam[]; // Multi-select params (for indicators)
    data?: unknown; // Fallback data for export (CSV/JSON) and agent context
    onRemove?: () => void;

    onMaximize?: () => void;
    onRefresh?: () => void;
    onSymbolChange?: (symbol: string) => void;

    onSettingsClick?: () => void;
    onCopilotClick?: (context?: Record<string, unknown>) => void;
    onCopilotContextChange?: (context: Record<string, unknown> | undefined) => void;
}

type ResolvedWidgetProps = {
    id: string;
    symbol: string;
    widgetGroup: WidgetGroupId;
    onDataChange: (data: unknown) => void;
};

function withResolvedWidgetProps(children: ReactNode, props: ResolvedWidgetProps): ReactNode {
    if (!React.isValidElement<Record<string, unknown>>(children)) return children;
    if (children.type === React.Suspense || children.type === React.Fragment) {
        const content = children.props.children;
        return React.cloneElement(children, {
            children: React.Children.map(content as ReactNode, child => withResolvedWidgetProps(child, props)),
        });
    }
    if (typeof children.type === 'string') return children;
    return withInjectedWidgetProps(children, props);
}

export function WidgetWrapper({
    id,
    title,
    widgetType,
    children,
    symbol,
    tabId,
    dashboardId,
    syncGroupId,
    widgetGroup: initialWidgetGroup = 'global',
    isEditing = false,
    showTickerSelector = false,
    showGroupLabels = true,
    parameters = [],
    multiSelectParams = [],
    data: widgetData,
    onRemove,
    onMaximize,
    onRefresh,
    onSymbolChange,
    onSettingsClick,
    onCopilotClick,
    onCopilotContextChange,
    isCollapsed: initialCollapsed = false,
}: WidgetWrapperProps) {
    const { state, addWidget, cloneWidget, updateWidget } = useDashboard();
    const { setGlobalMarketsSymbol } = useGlobalMarketsSymbol();
    const {
        getColorForGroup,
        getSymbolForGroup,
        groups,
        setGroupSymbol,
        tickerOverrideFor,
        setWidgetTickerOverride,
        clearWidgetTickerOverride,
    } = useWidgetGroups();
    const [isMaximized, setIsMaximized] = useState(false);
    const [isCollapsed, setIsCollapsed] = useState(initialCollapsed);
    const [isTickerDropdownOpen, setIsTickerDropdownOpen] = useState(false);
    const [showCapabilities, setShowCapabilities] = useState(false);
    const [widgetGroup, setWidgetGroup] = useState<WidgetGroupId>(initialWidgetGroup);
    const [publishedData, setPublishedData] = useState<unknown>();
    const [isContentVisible, setIsContentVisible] = useState(false);
    const contentHostRef = useRef<HTMLDivElement | null>(null);
    const tickerTriggerRef = useRef<HTMLButtonElement | null>(null);
    const [widgetHost] = useState<HTMLDivElement | null>(() => {
        if (typeof document === 'undefined') return null;
        const host = document.createElement('div');
        host.className = 'h-full min-h-0 min-w-0';
        return host;
    });
    const maximizedContentRef = useRef<HTMLDivElement | null>(null);
    useLayoutEffect(() => {
        if (!widgetHost) return;
        const target = isMaximized ? maximizedContentRef.current : contentHostRef.current;
        if (target && !isCollapsed && isContentVisible) target.appendChild(widgetHost);
        return () => {
            if (widgetHost.parentNode) widgetHost.remove();
        };
    }, [isMaximized, widgetHost, isCollapsed, isContentVisible]);
    const currentDashboard = state.dashboards.find((dashboard) => dashboard.id === dashboardId) || null;
    const currentTab = currentDashboard?.tabs.find((tab) => tab.id === tabId) || null;
    const currentWidget = currentTab?.widgets.find((widget) => widget.id === id) || null;
    const shouldEagerMount = currentDashboard?.isEditable === false || (currentWidget?.layout.y ?? Number.POSITIVE_INFINITY) <= 18;
    const copyTargets = state.dashboards.filter(
        (dashboard) =>
            dashboard.id !== dashboardId &&
            dashboard.isEditable !== false &&
            dashboard.tabs.length > 0
    );

    // Sync widgetGroup state when prop changes
    useEffect(() => {
        setWidgetGroup(initialWidgetGroup);
    }, [initialWidgetGroup]);

    useEffect(() => {
        setIsCollapsed(initialCollapsed);
    }, [initialCollapsed]);

    useEffect(() => {
        if (shouldEagerMount) {
            setIsContentVisible(true);
            return;
        }

        if (isContentVisible || isCollapsed || isMaximized) {
            if (isMaximized && !isContentVisible) {
                setIsContentVisible(true);
            }
            return;
        }

        if (typeof window === 'undefined' || typeof IntersectionObserver === 'undefined') {
            setIsContentVisible(true);
            return;
        }

        const node = contentHostRef.current;
        if (!node) {
            setIsContentVisible(true);
            return;
        }

        // Lazy-mount via IntersectionObserver. The earlier 6 second fallback
        // was too long: many widgets sit inside transform-clipped grid cells
        // where IntersectionObserver never resolves at all (zero-size during
        // breakpoint transitions, sub-pixel rounding inside react-grid-
        // layout). Result was a "blank widget" that silently waited 6
        // seconds before showing anything. We now:
        //
        //   1. Force-mount immediately if the cell is already on-screen via
        //      a synchronous getBoundingClientRect() check.
        //   2. Drop the IO fallback to 1.5s so worst-case the user sees the
        //      skeleton briefly rather than a blank cell.
        //   3. Also drop the IntersectionObserver entirely once the host has
        //      a measured width >= 32 px (the chart-mount-guard threshold)
        //      because such a cell is "ready" even if the observer hasn't
        //      fired yet.
        try {
            const rect = node.getBoundingClientRect();
            const viewportH = window.innerHeight || document.documentElement.clientHeight || 0;
            const inViewport = rect.bottom > -300 && rect.top < viewportH + 300;
            const hasSize = rect.width >= 32 && rect.height >= 16;
            if (inViewport && hasSize) {
                setIsContentVisible(true);
                return;
            }
        } catch {
            // ignore; fall through to observer.
        }

        const observer = new IntersectionObserver(
            (entries) => {
                const entry = entries[0];
                if (entry?.isIntersecting) {
                    setIsContentVisible(true);
                    observer.disconnect();
                }
            },
            { rootMargin: '320px 0px' }
        );

        const fallbackTimer = window.setTimeout(() => {
            setIsContentVisible(true);
            observer.disconnect();
        }, 1500);

        observer.observe(node);
        return () => {
            window.clearTimeout(fallbackTimer);
            observer.disconnect();
        };
    }, [isCollapsed, isContentVisible, isMaximized, shouldEagerMount]);


    // Get current group details if assigned
    const configuredScope = readTickerScope(currentWidget?.config, isTradingViewWidget(widgetType) && usesTradingViewWidgetSymbol(widgetType));
    const [tickerScope, setTickerScope] = useState<TickerScope>(configuredScope);
    const previousConfiguredScope = useRef(configuredScope);
    useEffect(() => {
        const previous = previousConfiguredScope.current;
        if (previous.mode === configuredScope.mode && previous.symbol === configuredScope.symbol) {
            if (configuredScope.mode === 'override' && configuredScope.symbol
                && tickerOverrideFor(id) !== configuredScope.symbol) {
                setWidgetTickerOverride(id, configuredScope.symbol);
            }
            return;
        }
        previousConfiguredScope.current = configuredScope;
        setTickerScope(configuredScope);
        if (configuredScope.mode === 'override' && configuredScope.symbol) {
            setWidgetTickerOverride(id, configuredScope.symbol);
        } else {
            clearWidgetTickerOverride(id);
        }
    }, [configuredScope.mode, configuredScope.symbol, id, tickerOverrideFor, setWidgetTickerOverride, clearWidgetTickerOverride]);
    const isTradingViewLinkedWidget = Boolean(
        currentWidget &&
        isTradingViewWidget(widgetType) &&
        usesTradingViewWidgetSymbol(widgetType) &&
        currentWidget.config?.useLinkedSymbol !== false
    );
    const groupSymbol = getSymbolForGroup(widgetGroup);
    const tickerOverride = tickerOverrideFor(id);
    // A persisted override is authoritative over the in-memory scope: it means
    // the user detached this widget, so it keeps its own ticker until reset.
    const scopeMode: TickerScopeMode = tickerOverride ? 'override' : tickerScope.mode;
    const effectiveScope: TickerScope = tickerOverride
        ? { mode: 'override', symbol: tickerOverride }
        : tickerScope;
    // The widget shows its own ticker when detached, otherwise its group's.
    // A local TradingView ticker takes precedence over the workspace symbol.
    const scopedSymbol = resolveWidgetSymbol(effectiveScope, groupSymbol);
    const displaySymbol = isTradingViewWidget(widgetType)
        ? (scopeMode === 'override' ? scopedSymbol : symbol || scopedSymbol)
        : scopedSymbol;
    const usesExternalTradingViewSymbol =
        isTradingViewWidget(widgetType) &&
        usesTradingViewWidgetSymbol(widgetType) &&
        displaySymbol.includes(':');

    const { data: profileData } = useProfile(displaySymbol || '', Boolean(displaySymbol) && !usesExternalTradingViewSymbol);
    const rawExchangeBadge = usesExternalTradingViewSymbol
        ? displaySymbol.split(':')[0]?.trim().toUpperCase()
        : profileData?.data?.exchange?.toString().trim().toUpperCase();
    const exchangeBadge =
        rawExchangeBadge && rawExchangeBadge !== 'VN' && rawExchangeBadge !== 'UNKNOWN'
            ? rawExchangeBadge
            : null;
    const isDashboardPriceChart = widgetType === 'price_chart' && currentWidget?.type === 'price_chart';
    const referenceWidgetType = isCompanyReferenceWidget(widgetType) ? widgetType : null;
    const isFundamentalAnalysis = widgetType === 'fundamental_analysis';
    const priceChartScope = usePriceChartScope(displaySymbol, currentWidget?.config, isDashboardPriceChart && !isCollapsed);
    const { request: chartRequest, controls: chartControls } = priceChartScope;
    const usesSymbolScopedHistory = widgetType === 'atr_regime' || widgetType === 'gap_fill_stats';
    const internalData = useMemo(() => {
        if (referenceWidgetType) {
            const scope = readWidgetRuntime(publishedData)?.requestScope;
            if (scope && 'symbol' in scope && scope.symbol === displaySymbol &&
                'widgetType' in scope && scope.widgetType === referenceWidgetType) return publishedData;
            // Do not label an old ticker's rows (or a generic fallback) as the new ticker.
            return buildCompanyReferenceRuntime(referenceWidgetType, displaySymbol);
        }
        if (isFundamentalAnalysis) {
            // Never attach the previous issuer's retained snapshot while this issuer loads.
            const scope = readWidgetRuntime(publishedData)?.requestScope;
            return scope && 'symbol' in scope && scope.symbol === displaySymbol ? publishedData : undefined;
        }
        // Keep the widget fallback separate so the child's own empty/withheld state wins.
        if (usesSymbolScopedHistory) {
            const scope = readWidgetRuntime(publishedData)?.requestScope;
            return scope && 'symbol' in scope && scope.symbol === displaySymbol.toUpperCase() ? publishedData : undefined;
        }
        if (!isDashboardPriceChart) return publishedData === undefined ? widgetData : publishedData;
        if (!chartRequest) return undefined;
        // The toolbar and portal see the new selection before the child can publish it.
        if (readWidgetRuntime(publishedData)?.requestScope === chartRequest) {
            return { ...publishedData as WidgetRuntimePayload, chartType: chartControls.chartType };
        }
        return buildPriceHistoryRuntime(chartRequest, chartControls.chartType);
    }, [chartControls.chartType, chartRequest, displaySymbol, isDashboardPriceChart, publishedData, usesSymbolScopedHistory, widgetData]);
    const widgetRuntime = readWidgetRuntime(internalData);
    const dataToExport = useMemo(() => {
        const data = readAdmittedWidgetData(internalData, widgetRuntime);
        // An older publisher may supply only metadata in its runtime envelope.
        return !usesSymbolScopedHistory && !isDashboardPriceChart && data === undefined && internalData !== widgetData
            ? readAdmittedWidgetData(widgetData) : data;
    }, [internalData, isDashboardPriceChart, usesSymbolScopedHistory, widgetData, widgetRuntime]);
    const layoutInsight = useMemo(
        () => (currentWidget ? getWidgetLayoutInsight(currentWidget) : null),
        [currentWidget]
    );

    const publishedProvenance = widgetRuntime?.provenance;

    // Keep the whole runtime provenance intact so the shared helper, not the
    // toolbar, decides the precedence of observation, delivery, and refresh.
    const widgetHealth = useMemo(
        () => publishedProvenance ? deriveWidgetHealth(publishedProvenance) : null,
        [publishedProvenance]
    );
    const healthChip = widgetHealth ? (
        <WidgetHealthChip health={widgetHealth} details={publishedProvenance} />
    ) : null;

    const trackWidgetAction = (action: string, properties?: Record<string, string | number | boolean | string[] | null | undefined>) => {
        captureAnalyticsEvent(ANALYTICS_EVENTS.widgetAction, {
            action,
            widget_id: id,
            widget_type: widgetType,
            widget_title: title,
            symbol: displaySymbol,
            dashboard_id: dashboardId,
            tab_id: tabId,
            widget_group: widgetGroup,
            ...properties,
        });
    };

    // #209: a widget's inner controls own the value actually on screen. In a
    // protected workspace the wrapper never receives onConfigChange, so deriving
    // the header label from saved `config` alone published the stale default
    // while the chart rendered something else. Widgets publish live control
    // values as top-level `extra` fields of the runtime payload; those win.
    const liveParameterValues = useMemo<Record<string, string>>(() => {
        if (
            !internalData
            || typeof internalData !== 'object'
            || Array.isArray(internalData)
        ) {
            return {};
        }
        const values: Record<string, string> = {};
        for (const [key, value] of Object.entries(internalData as Record<string, unknown>)) {
            if (key !== '__widgetRuntime' && typeof value === 'string') values[key] = value;
        }
        return values;
    }, [internalData]);

    const trackedParameters = useMemo(() => parameters.map((parameter) => {
        const chartValue = chartRequest && (parameter.id === 'timeframe' || parameter.id === 'chartType')
            ? chartControls[parameter.id] : undefined;
        const currentValue = chartValue ?? liveParameterValues[parameter.id] ?? parameter.currentValue;
        return {
            ...parameter,
            currentValue,
            onChange: (value: string) => {
                captureAnalyticsEvent(ANALYTICS_EVENTS.widgetControlChanged, {
                    control_type: 'parameter',
                    parameter_id: parameter.id,
                    parameter_label: parameter.label,
                    previous_value: currentValue,
                    value,
                    widget_id: id,
                    widget_type: widgetType,
                    widget_title: title,
                    symbol: displaySymbol,
                    dashboard_id: dashboardId,
                    tab_id: tabId,
                });
                parameter.onChange(value);
            },
        };
    }), [chartControls, chartRequest, dashboardId, displaySymbol, id, liveParameterValues, parameters, tabId, title, widgetType]);

    const trackedMultiSelectParams = useMemo(() => multiSelectParams.map((parameter) => ({
        ...parameter,
        onChange: (values: string[]) => {
            captureAnalyticsEvent(ANALYTICS_EVENTS.widgetControlChanged, {
                control_type: 'multi_select_parameter',
                parameter_id: parameter.id,
                parameter_label: parameter.label,
                previous_values: parameter.currentValues,
                values,
                widget_id: id,
                widget_type: widgetType,
                widget_title: title,
                symbol: displaySymbol,
                dashboard_id: dashboardId,
                tab_id: tabId,
            });
            parameter.onChange(values);
        },
    })), [dashboardId, displaySymbol, id, multiSelectParams, tabId, title, widgetType]);




    const handleMaximize = () => {
        const nextMaximized = !isMaximized;
        setIsMaximized(nextMaximized);
        trackWidgetAction(nextMaximized ? 'maximize' : 'restore');
        onMaximize?.();
    };

    const handleCollapseToggle = () => {
        const nextCollapsed = !isCollapsed;
        setIsCollapsed(nextCollapsed);
        trackWidgetAction(nextCollapsed ? 'collapse' : 'expand');

        if (!currentWidget) return;
        updateWidget(dashboardId, tabId, id, {
            config: {
                ...currentWidget.config,
                collapsed: nextCollapsed,
            },
        });
    };

    const handleDuplicate = () => {
        trackWidgetAction('duplicate');
        cloneWidget(dashboardId, tabId, id);
    };

    const handleOpenCapabilities = () => {
        trackWidgetAction('open_capabilities');
        setShowCapabilities(true);
    };

    const handleCloseCapabilities = () => {
        trackWidgetAction('close_capabilities');
        setShowCapabilities(false);
    };

    const handleCopyToDashboard = (targetDashboardId: string) => {
        const targetDashboard = state.dashboards.find((dashboard) => dashboard.id === targetDashboardId);
        const targetTab = targetDashboard?.tabs[0];

        if (!currentWidget || !targetTab || !targetDashboard) {
            return;
        }

        addWidget(targetDashboard.id, targetTab.id, {
            type: currentWidget.type,
            tabId: targetTab.id,
            syncGroupId: currentWidget.syncGroupId,
            config: currentWidget.config,
            layout: {
                x: currentWidget.layout.x,
                y: Infinity,
                w: currentWidget.layout.w,
                h: currentWidget.layout.h,
                minW: currentWidget.layout.minW,
                minH: currentWidget.layout.minH,
            },
        });
        trackWidgetAction('copy_to_dashboard', {
            target_dashboard_id: targetDashboard.id,
            target_dashboard_name: targetDashboard.name,
            target_tab_id: targetTab.id,
        });
    };



    const handleGroupChange = (newGroup: WidgetGroupId) => {
        trackWidgetAction('group_change', {
            previous_group: widgetGroup,
            next_group: newGroup,
        });
        setWidgetGroup(newGroup);
        updateWidget(dashboardId, tabId, id, { widgetGroup: newGroup });
    };


    /** Persist a widget's ticker scope into its config. */
    const persistTickerScope = (nextScope: TickerScope) => {
        setTickerScope(nextScope);
        updateWidget(dashboardId, tabId, id, {
            config: {
                ...currentWidget?.config,
                tickerScope: nextScope.mode,
                symbol: resolveWidgetSymbol(nextScope, groupSymbol),
                ...(isTradingViewWidget(widgetType) && usesTradingViewWidgetSymbol(widgetType)
                    ? { useLinkedSymbol: nextScope.mode === 'group' }
                    : {}),
            },
        });
    };

    /** Detach: the widget keeps the ticker it shows right now as its own. */
    const handleDetachTicker = () => {
        if (scopeMode === 'override' || !displaySymbol) return;
        trackWidgetAction('ticker_scope_change', {
            previous_scope: scopeMode,
            next_scope: 'override',
            scope_group: widgetGroup,
        });
        setWidgetTickerOverride(id, displaySymbol);
        persistTickerScope({ mode: 'override', symbol: displaySymbol });
    };

    /** Reset: drop the widget's own ticker and follow the group again. */
    const handleFollowGroupTicker = () => {
        if (scopeMode !== 'override') return;
        trackWidgetAction('ticker_scope_change', {
            previous_scope: scopeMode,
            next_scope: 'group',
            scope_group: widgetGroup,
        });
        clearWidgetTickerOverride(id);
        persistTickerScope(GROUP_TICKER_SCOPE);
    };

    const handleTickerSelect = (newSymbol: string) => {
        if (newSymbol && newSymbol !== displaySymbol) {
            trackWidgetAction('symbol_change', {
                previous_symbol: displaySymbol,
                next_symbol: newSymbol,
            });
            if (scopeMode === 'override') {
                setWidgetTickerOverride(id, newSymbol);
                persistTickerScope({ mode: 'override', symbol: newSymbol });
                return;
            }
            if (isTradingViewLinkedWidget && currentWidget) {
                updateWidget(dashboardId, tabId, id, {
                    config: {
                        ...currentWidget.config,
                        symbol: newSymbol,
                    },
                });

                // QA-v4 GM-2: When the user changes the symbol on a
                // TradingView chart, propagate the new symbol to every
                // other TV widget in the same syncGroup on the same tab
                // (e.g. Technical Analysis). This keeps the TA panel
                // aligned with the chart even when both are seeded with
                // useLinkedSymbol:false (which prevents the global
                // VN-ticker channel from clobbering the TV symbol).
                if (currentTab && currentWidget.syncGroupId !== undefined) {
                    for (const peer of currentTab.widgets) {
                        if (peer.id === id) continue;
                        if (peer.syncGroupId !== currentWidget.syncGroupId) continue;
                        if (typeof peer.type !== 'string' || !peer.type.startsWith('tradingview_')) continue;
                        const peerHasOwnSymbol =
                            peer.config && typeof (peer.config as { symbol?: unknown }).symbol === 'string';
                        if (!peerHasOwnSymbol) continue;
                        updateWidget(dashboardId, tabId, peer.id, {
                            config: {
                                ...peer.config,
                                symbol: newSymbol,
                            },
                        });
                    }
                }

                setGlobalMarketsSymbol(newSymbol);
                return;
            }

            if (widgetGroup === 'global') onSymbolChange?.(newSymbol);
            // Update the group symbol so other widgets in same group sync
            setGroupSymbol(widgetGroup, newSymbol);
        }
    };

    const referenceCaptureRevision = useRef(0);
    useLayoutEffect(() => {
        if (!referenceWidgetType) return;
        return () => { referenceCaptureRevision.current += 1; };
    }, [dashboardId, displaySymbol, id, isCollapsed, isContentVisible, isMaximized, referenceWidgetType, tabId, title, widgetRuntime]);

    const handleExport = async (format: 'csv' | 'json' | 'png') => {
        const filename = `${title.replace(/\s+/g, '_')}_${displaySymbol}_${new Date().toISOString().split('T')[0]}`;

        trackWidgetAction('export', {
            export_format: format,
        });

        // Source-aware provenance: combine what the wrapper knows (widget type,
        // title, symbol) with any provenance the child widget published through
        // its runtime payload, so every export remains self-describing.
        const provenance: ExportProvenance = {
            widgetType,
            widgetTitle: title,
            symbol: displaySymbol || undefined,
            ...publishedProvenance,
        };

        switch (format) {
            case 'csv':
                if (referenceWidgetType && (dataToExport == null || (Array.isArray(dataToExport) && dataToExport.length === 0))) {
                    exportCompanyReferenceStatusCSV(filename, provenance);
                    break;
                }
                if (dataToExport !== undefined && dataToExport !== null) {
                    const rows = Array.isArray(dataToExport)
                        ? dataToExport
                        : [typeof dataToExport === 'object' ? dataToExport : { value: dataToExport }];
                    exportToCSV(rows, filename, provenance);
                }
                break;
            case 'json':
                if (dataToExport !== undefined) {
                    exportToJSON(dataToExport, filename, provenance);
                }
                break;
            case 'png': {
                if (referenceWidgetType) {
                    const target = contentHostRef.current;
                    const revision = referenceCaptureRevision.current;
                    await exportToPNG(target ?? id, filename, provenance, () => (
                        referenceCaptureRevision.current === revision && target !== null && widgetHost?.parentElement === target
                    ));
                } else {
                    await exportToPNG(id, filename, provenance);
                }
                break;
            }
        }
    };

    const buildCopilotContext = useCallback((): Record<string, unknown> => {
        // Empty widgets can export an explicit coverage summary, but it is not an observation sample.
        const sourceData = widgetRuntime?.layoutHint?.empty || (Array.isArray(dataToExport) && dataToExport.length === 0)
            ? null
            : dataToExport;
        let dataSample: unknown = null;

        if (Array.isArray(sourceData)) {
            dataSample = sourceData.slice(0, 5);
        } else if (sourceData && typeof sourceData === 'object') {
            dataSample = Object.fromEntries(Object.entries(sourceData).slice(0, 20));
        } else if (sourceData !== undefined) {
            dataSample = sourceData;
        }
        const ratioSample = widgetType === 'financial_ratios' && Array.isArray(dataSample)
            ? projectFinancialRatioAgentSample(dataSample)
            : undefined;

        return {
            widgetId: id,
            widgetType: title,
            widgetTypeKey: widgetType,
            symbol: displaySymbol,
            widgetGroup,
            tabId,
            dashboardId,
            widgetConfig: chartRequest ? { ...currentWidget?.config, ...chartControls } : currentWidget?.config || null,
            dataSample: ratioSample?.dataSample ?? dataSample,
            ...(ratioSample?.dataSampleOmissions && { dataSampleOmissions: ratioSample.dataSampleOmissions }),
            ...(publishedProvenance && { dataProvenance: projectAgentProvenance(publishedProvenance, widgetType) }),
        };
    }, [chartControls, chartRequest, currentWidget?.config, dashboardId, dataToExport, displaySymbol,
        id, publishedProvenance, tabId, title, widgetGroup, widgetRuntime?.layoutHint?.empty, widgetType]);

    useLayoutEffect(() => {
        if (referenceWidgetType && onCopilotContextChange) return () => onCopilotContextChange(undefined);
    }, [onCopilotContextChange, referenceWidgetType]);

    useLayoutEffect(() => {
        if (referenceWidgetType) onCopilotContextChange?.(isCollapsed ? undefined : buildCopilotContext());
    }, [buildCopilotContext, isCollapsed, onCopilotContextChange, referenceWidgetType]);

    return (
        <>
            {/* Normal widget - dim when maximized */}
            <div
                className={cn(
                    "widget-card-premium flex h-full min-h-0 min-w-0 flex-col",
                    isEditing ? 'ring-2 ring-[var(--color-state-border)]' : '',
                    isMaximized ? 'opacity-0 pointer-events-none' : ''
                )}
                style={{
                    borderColor: widgetGroup !== 'global'
                        ? getColorForGroup(widgetGroup)
                        : undefined
                }}
                inert={isMaximized}
                data-widget-id={id}
            >
                <WidgetToolbar
                    title={title}
                    widgetType={widgetType}
                    symbol={displaySymbol}
                    isEditing={isEditing}
                    healthChip={healthChip}
                    showSymbolSelector={showTickerSelector}
                    onSymbolChange={() => setIsTickerDropdownOpen(true)}
                    showGroupSelector={showGroupLabels}
                    groupSelector={
                        <WidgetGroupSelector
                            widgetGroup={widgetGroup}
                            groups={groups}
                            getColorForGroup={getColorForGroup}
                            getSymbolForGroup={getSymbolForGroup}
                            currentSymbol={displaySymbol}
                            onGroupChange={handleGroupChange}
                            scopeMode={scopeMode}
                            onDetachTicker={handleDetachTicker}
                            onFollowGroupTicker={handleFollowGroupTicker}
                        />
                    }
                    tickerSelector={
                        <div className="relative flex items-center min-w-[68px]">
                            <button
                                ref={tickerTriggerRef}
                                type="button"
                                onClick={() => setIsTickerDropdownOpen(open => !open)}
                                aria-haspopup="dialog"
                                aria-expanded={isTickerDropdownOpen}
                                className="inline-flex items-center gap-1 rounded border border-[var(--color-state-border)] bg-[var(--color-state-bg)] px-1.5 py-0.5 text-[10px] font-black uppercase tracking-wide text-[var(--color-accent-primary)] transition-colors hover:bg-[var(--color-state-bg)] hover:text-[var(--color-accent-primary)]"
                                title="Select widget ticker"
                            >
                                <span>{displaySymbol}</span>
                                {exchangeBadge && (
                                    <span className="rounded bg-[var(--color-state-bg)] px-1 text-[9px] text-[var(--color-accent-primary)]">
                                        {exchangeBadge}
                                    </span>
                                )}
                            </button>
                            <TickerCombobox
                                anchorRef={tickerTriggerRef}
                                isOpen={isTickerDropdownOpen}
                                onClose={() => setIsTickerDropdownOpen(false)}
                                onSelect={handleTickerSelect}
                            />
                        </div>
                    }
                    parameters={
                        <div className="flex flex-wrap items-center gap-1">
                            {trackedParameters.map((param) => (
                                <WidgetParameterDropdown key={param.id} parameter={param} />
                            ))}
                            {trackedMultiSelectParams.map((param) => (
                                <WidgetMultiSelectDropdown
                                    key={param.id}
                                    id={param.id}
                                    label={param.label}
                                    currentValues={param.currentValues}
                                    options={param.options}
                                    onChange={param.onChange}
                                />
                            ))}
                        </div>
                    }
                    compactParameters={trackedParameters.length > 0 || trackedMultiSelectParams.length > 0 ? (
                        <>
                            {trackedParameters.map(parameter => (
                                <label key={parameter.id} className="flex min-w-0 flex-col gap-1 text-xs text-[var(--text-secondary)]">
                                    {parameter.label}
                                    <select value={parameter.currentValue} onChange={event => parameter.onChange(event.target.value)} disabled={parameter.readOnly} className="max-w-full rounded border border-[var(--border-default)] bg-[var(--bg-secondary)] p-1 text-[var(--text-primary)] disabled:cursor-not-allowed disabled:opacity-70">
                                        {parameter.options.map(option => <option key={option.value} value={option.value}>{option.label}</option>)}
                                    </select>
                                </label>
                            ))}
                            {trackedMultiSelectParams.map(parameter => (
                                <fieldset key={parameter.id} className="w-full text-xs text-[var(--text-secondary)]">
                                    <legend className="mb-1">{parameter.label}</legend>
                                    <div className="flex flex-wrap gap-2">
                                        {parameter.options.map(option => (
                                            <label key={option.value} className="flex items-center gap-1">
                                                <input type="checkbox" checked={parameter.currentValues.includes(option.value)} onChange={event => parameter.onChange(event.target.checked ? [...parameter.currentValues, option.value] : parameter.currentValues.filter(value => value !== option.value))} />
                                                {option.label}
                                            </label>
                                        ))}
                                    </div>
                                </fieldset>
                            ))}
                        </>
                    ) : undefined}
                    isMaximized={isMaximized}
                    onMaximize={handleMaximize}
                    onRefresh={onRefresh ? () => {
                        trackWidgetAction('refresh');
                        onRefresh();
                    } : undefined}
                    onSettings={onSettingsClick ? () => {
                        trackWidgetAction('open_settings');
                        onSettingsClick();
                    } : undefined}
                    highlightSettings={isTradingViewWidget(widgetType)}
                    onCopilot={onCopilotClick ? () => {
                        trackWidgetAction('open_copilot');
                        onCopilotClick(buildCopilotContext());
                    } : undefined}
                    onClose={onRemove ? () => {
                        trackWidgetAction('close');
                        onRemove();
                    } : undefined}
                    actions={
                        <DropdownMenu>
                            <DropdownMenuTrigger asChild>
                                <button type="button" aria-label={`Widget actions for ${title}`} className="p-1 text-[var(--text-muted)] hover:text-[var(--text-primary)] hover:bg-[var(--bg-hover)] rounded transition-colors">
                                    <MoreHorizontal size={11} />
                                </button>
                            </DropdownMenuTrigger>
                            <DropdownMenuContent className="min-w-[150px]">
                                <DropdownMenuItem onClick={handleOpenCapabilities} className="cursor-pointer text-xs text-[var(--text-primary)] focus:bg-[var(--bg-hover)]">
                                    <BadgeInfo size={14} className="mr-2" />
                                    <span>Requirements &amp; limitations</span>
                                </DropdownMenuItem>
                                <DropdownMenuSub>
                                    <DropdownMenuSubTrigger className="cursor-pointer text-xs text-[var(--text-primary)] focus:bg-[var(--bg-hover)]">
                                        <Download size={14} className="mr-2" />
                                        <span>Export</span>
                                    </DropdownMenuSubTrigger>
                                    <DropdownMenuSubContent>
                                        <DropdownMenuItem onClick={() => handleExport('csv')} className="cursor-pointer text-xs text-[var(--text-primary)] focus:bg-[var(--bg-hover)]">
                                            <FileSpreadsheet size={14} className="mr-2" />
                                            <span>Export as CSV</span>
                                        </DropdownMenuItem>
                                        <DropdownMenuItem onClick={() => handleExport('json')} className="cursor-pointer text-xs text-[var(--text-primary)] focus:bg-[var(--bg-hover)]">
                                            <FileJson size={14} className="mr-2" />
                                            <span>Export as JSON</span>
                                        </DropdownMenuItem>
                                        <DropdownMenuItem onClick={() => handleExport('png')} className="cursor-pointer text-xs text-[var(--text-primary)] focus:bg-[var(--bg-hover)]">
                                            <Image size={14} className="mr-2" />
                                            <span>Export as PNG</span>
                                        </DropdownMenuItem>
                                    </DropdownMenuSubContent>
                                </DropdownMenuSub>
                                {onSettingsClick && (
                                    <DropdownMenuItem onClick={onSettingsClick} className="cursor-pointer text-xs text-[var(--text-primary)] focus:bg-[var(--bg-hover)]">
                                        <Settings size={14} className="mr-2" />
                                        <span>Widget Settings</span>
                                    </DropdownMenuItem>
                                )}
                                <DropdownMenuItem onClick={handleDuplicate} className="cursor-pointer text-xs text-[var(--text-primary)] focus:bg-[var(--bg-hover)]">
                                    <Copy size={14} className="mr-2" />
                                    <span>Duplicate</span>
                                </DropdownMenuItem>
                                {copyTargets.length > 0 && (
                                    <DropdownMenuSub>
                                        <DropdownMenuSubTrigger className="cursor-pointer text-xs text-[var(--text-primary)] focus:bg-[var(--bg-hover)]">
                                            <Move size={14} className="mr-2" />
                                            <span>Copy to Dashboard</span>
                                        </DropdownMenuSubTrigger>
                                        <DropdownMenuSubContent>
                                            {copyTargets.map((dashboard) => (
                                                <DropdownMenuItem
                                                    key={dashboard.id}
                                                    onClick={() => handleCopyToDashboard(dashboard.id)}
                                                    className="cursor-pointer text-xs text-[var(--text-primary)] focus:bg-[var(--bg-hover)]"
                                                >
                                                    <span>{dashboard.name}</span>
                                                </DropdownMenuItem>
                                            ))}
                                        </DropdownMenuSubContent>
                                    </DropdownMenuSub>
                                )}
                                <DropdownMenuItem onClick={handleCollapseToggle} className="cursor-pointer text-xs text-[var(--text-primary)] focus:bg-[var(--bg-hover)]">
                                    <Minimize2 size={14} className="mr-2" />
                                    <span>{isCollapsed ? 'Expand Widget' : 'Minimize'}</span>
                                </DropdownMenuItem>
                            </DropdownMenuContent>
                        </DropdownMenu>
                    }
                />
                {showCapabilities ? (
                    <div className="min-h-0 max-h-[50%] shrink overflow-auto">
                        <WidgetCapabilityPanel widgetType={widgetType} symbol={displaySymbol} config={currentWidget?.config} onClose={handleCloseCapabilities} />
                    </div>
                ) : null}

                {isEditing && layoutInsight ? (
                    <div className={cn(
                        'border-b px-3 py-2 text-[10px] leading-4',
                        layoutInsight.severity === 'warning'
                            ? 'border-[var(--color-state-border)] bg-[var(--color-state-bg)] text-[var(--color-warning)]'
                            : 'border-[var(--color-state-border)] bg-[var(--color-state-bg)] text-[var(--color-accent-primary)]'
                    )}>
                        <span className="font-semibold uppercase tracking-[0.16em]">
                            {layoutInsight.kind === 'compacted_sparse' ? 'Sparse State' : 'Layout Fit'}
                        </span>
                        <span className="ml-2">{layoutInsight.detail}</span>
                    </div>
                ) : null}


                {/* Content */}
                <div id={id} ref={contentHostRef} role="region" aria-label={`${title} content`} tabIndex={0} className="relative min-h-0 min-w-0 flex-1 overflow-auto rounded-b-lg bg-[var(--bg-secondary)] p-2 sm:p-2.5 focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-[var(--focus-ring-color)]">
                    {isMaximized ? null : isCollapsed ? (
                        <div className="flex h-full items-center justify-center text-[10px] uppercase tracking-[0.2em] text-[var(--text-muted)]">
                            Collapsed
                        </div>
                    ) : !isContentVisible ? (
                        <div className="flex h-full items-center justify-center p-3">
                            <div className="w-full max-w-sm rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-primary)]/80 p-3 shadow-sm">
                                <div className="mb-2 text-[10px] font-black uppercase tracking-[0.18em] text-[var(--text-muted)]">
                                    Preparing widget
                                </div>
                                <WidgetSkeleton lines={4} />
                            </div>
                        </div>
                    ) : null}
                </div>

            </div>

            {/* Maximized Portal - renders outside grid DOM */}
            <MaximizedWidgetPortal
                isOpen={isMaximized}
                onClose={() => setIsMaximized(false)}
                title={`${displaySymbol ? `${displaySymbol} - ` : ''}${title}`}
                contentRef={maximizedContentRef}
            />
            {/* Mount Suspense before deferred DOM attachment: cached lazy imports stranded
                React 19 retry lanes on reload. ponytail: first fetches start off-screen;
                gate them by visibility if eager fetching becomes costly. */}
            {widgetHost && !isCollapsed && createPortal(
                <WidgetHeaderVisibilityProvider hideHeader>
                    <WidgetErrorBoundary widgetName={title} onError={(error) => logClientError(`Widget ${id} (${title}) crashed:`, error)}>
                        <PriceChartScopeContext.Provider value={chartRequest ? priceChartScope : null}>
                            {withResolvedWidgetProps(children, { id, symbol: displaySymbol, widgetGroup, onDataChange: setPublishedData })}
                        </PriceChartScopeContext.Provider>
                    </WidgetErrorBoundary>
                </WidgetHeaderVisibilityProvider>, widgetHost
            )}
        </>
    );
}
