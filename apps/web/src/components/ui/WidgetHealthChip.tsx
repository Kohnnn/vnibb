'use client';

import { Clock, Database, AlertTriangle, ShieldAlert, Activity } from 'lucide-react';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { formatAbsoluteTimestamp, formatSourceObservation, formatTime } from '@/lib/formatDate';
import type { ExportProvenance } from '@/lib/exportWidget';
import type { WidgetHealthState } from '@/lib/widgetHealth';

/* System states are neutral/blue only (#197): saved, loading, warning and
   failed never borrow red/green, which are reserved for financial direction.
   Cached/stale/limited read as "attention" via the warning token; live and
   awaiting-update share the neutral info token. */
const warningBadgeStyle = {
  backgroundColor: 'var(--color-state-bg)',
  borderColor: 'var(--color-state-border)',
  color: 'var(--color-warning)',
} as const;

const infoBadgeStyle = {
  backgroundColor: 'var(--color-state-bg)',
  borderColor: 'var(--color-state-border)',
  color: 'var(--color-info)',
} as const;

const liveBadgeStyle = {
  backgroundColor: 'var(--color-state-bg)',
  borderColor: 'var(--color-state-border)',
  color: 'var(--color-info)',
} as const;

function getPresentation(status: WidgetHealthState['status']) {
  switch (status) {
    case 'awaiting_update':
    case 'unknown':
      return { icon: Clock, style: infoBadgeStyle };
    case 'cached':
      return { icon: Database, style: warningBadgeStyle };
    case 'stale':
      return { icon: AlertTriangle, style: warningBadgeStyle };
    case 'limited':
      return { icon: ShieldAlert, style: warningBadgeStyle };
    case 'live':
      return { icon: Activity, style: liveBadgeStyle };
    case 'coverage_gap':
    default:
      return { icon: AlertTriangle, style: warningBadgeStyle };
  }
}

interface WidgetHealthChipProps {
  health: WidgetHealthState;
  details?: Partial<ExportProvenance>;
}

function toDate(value?: number | string | Date | null): Date | null {
  if (value === null || value === undefined || value === '') return null;
  const date = value instanceof Date ? value : new Date(value);
  return Number.isNaN(date.getTime()) ? null : date;
}

/**
 * Compact, dashboard-wide source-health chip rendered in the widget toolbar.
 * Shows live/cached/stale/limited at a glance; the popover reveals data lineage
 * (source label, API group, endpoint, last update, adjustment mode) so users can
 * tell whether a widget is showing live, cached, stale, or local-only data.
 */
export function WidgetHealthChip({ health, details }: WidgetHealthChipProps) {
  const presentation = getPresentation(health.status);
  const Icon = presentation.icon;
  const observation = formatSourceObservation(details?.updatedAt);
  const fetchedDate = toDate(details?.fetchedAt);
  const failedDate = toDate(details?.failedAt);
  const detail = details?.admissionReason ?? health.detail;

  return (
    <Popover className="min-w-0">
      <PopoverTrigger asChild>
        <button
          type="button"
          className="inline-flex min-h-6 max-w-full items-center gap-1 rounded-full border px-1.5 py-0.5 text-[10px] font-medium hover:opacity-80 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--focus-ring-color)]"
          style={presentation.style}
          title={health.label}
          aria-label={`Data status: ${health.label}`}
        >
          <Icon size={10} aria-hidden="true" className="shrink-0" />
          <span className="min-w-0 truncate">{health.label}</span>
        </button>
      </PopoverTrigger>
      <PopoverContent
        align="end"
        className="z-[120] mt-2 w-64 rounded-md border border-[var(--border-strong)] bg-[var(--bg-elevated)] p-3 text-left text-[var(--text-primary)] shadow-lg"
      >
        <div className="mb-2 flex items-center gap-1.5 border-b border-[var(--border-subtle)] pb-2">
          <Icon size={12} />
          <span className="text-[11px] font-semibold text-[var(--text-primary)]">{health.label}</span>
        </div>
        {detail && (
          <p className="mb-2 text-[11px] leading-4 text-[var(--text-secondary)]">{detail}</p>
        )}
        <div className="space-y-1 text-[10px] text-[var(--text-secondary)]">
          {details?.sourceLabel && (
            <div className="flex justify-between gap-2">
              <span className="text-[var(--text-muted)]">Source</span>
              <span className="text-right text-[var(--text-primary)]">{details.sourceLabel}</span>
            </div>
          )}
          {details?.apiGroup && (
            <div className="flex justify-between gap-2">
              <span className="text-[var(--text-muted)]">API group</span>
              <span className="text-right text-[var(--text-primary)]">{details.apiGroup}</span>
            </div>
          )}
          {details?.endpoint && (
            <div className="flex justify-between gap-2">
              <span className="text-[var(--text-muted)]">{details.endpointKind === 'route_summary' ? 'Route summary' : 'Endpoint'}</span>
              <span className="text-right font-mono text-[9px] text-[var(--text-primary)]">{details.endpoint}</span>
            </div>
          )}
          <div className="flex justify-between gap-2">
            <span className="text-[var(--text-muted)]">Source as of</span>
            <span className="text-right text-[var(--text-primary)]" suppressHydrationWarning>
              {observation ?? 'Unknown'}
            </span>
          </div>
          {fetchedDate && (
            <div className="flex justify-between gap-2">
              <span className="text-[var(--text-muted)]">Fetched at</span>
              <span className="text-right text-[var(--text-primary)]" suppressHydrationWarning title={formatTime(fetchedDate, true)}>
                {formatAbsoluteTimestamp(fetchedDate)}
              </span>
            </div>
          )}
          {details?.failureKind && details.warnings?.[0] && (
            <div className="flex justify-between gap-2">
              <span className="text-[var(--text-muted)]">Failure</span>
              <span className="text-right text-[var(--text-primary)]">{details.warnings[0]}</span>
            </div>
          )}
          {failedDate && (
            <div className="flex justify-between gap-2">
              <span className="text-[var(--text-muted)]">Failed at</span>
              <time dateTime={failedDate.toISOString()} className="text-right text-[var(--text-primary)]" suppressHydrationWarning>
                {formatAbsoluteTimestamp(failedDate)}
              </time>
            </div>
          )}
          {details?.cached !== undefined && (
            <div className="flex justify-between gap-2">
              <span className="text-[var(--text-muted)]">Delivery</span>
              <span>{details.cached ? 'Cached snapshot' : 'Not marked cached'}</span>
            </div>
          )}
          {details?.coverage && (
            <div className="flex justify-between gap-2">
              <span className="text-[var(--text-muted)]">Coverage</span>
              <span>{details.coverage}</span>
            </div>
          )}
          {details?.period && (
            <div className="flex justify-between gap-2">
              <span className="text-[var(--text-muted)]">Period</span>
              <span>{details.period}</span>
            </div>
          )}
          {details?.basis && (
            <div className="flex justify-between gap-2">
              <span className="text-[var(--text-muted)]">Basis</span>
              <span className="text-right text-[var(--text-primary)]">{details.basis}</span>
            </div>
          )}
          {details?.adjustmentMode && (
            <div className="flex justify-between gap-2">
              <span className="text-[var(--text-muted)]">Adjustment</span>
              <span className="text-right text-[var(--text-primary)]">{details.adjustmentMode}</span>
            </div>
          )}
        </div>
      </PopoverContent>
    </Popover>
  );
}

export default WidgetHealthChip;
