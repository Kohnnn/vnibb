"""
Equity API Endpoints with Graceful Degradation.
"""

import asyncio
import json
import logging
import math
import re
import unicodedata
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Dict, List, Literal, Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from fastapi import APIRouter, Depends, Path, Query
from pydantic import BaseModel, Field
from sqlalchemy import desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vnibb.api.v1.schemas import HistoricalMetaData, HistoricalResponse, MetaData, StandardResponse
from vnibb.core.cache import build_cache_key, cached, redis_client
from vnibb.core.config import settings
from vnibb.core.database import async_session_factory, get_db
from vnibb.core.exceptions import (
    ProviderCredentialRefusedError,
    ProviderError,
    ProviderTimeoutError,
)
from vnibb.core.market_calendar import (
    OFFICIAL_MARKET_HOLIDAYS, foreign_flow_calendar_verified, market_calendar_metadata,
)
from vnibb.core.market_cap import reconcile_market_caps, resolve_market_cap
from vnibb.core.price_units import is_index_symbol, normalize_price_record, persisted_price_record, screener_price_record
from vnibb.core.ratio_units import ADMITTED_RATIO_FIELDS, admit_ratio_units, admitted_ratio_value
from vnibb.core.screener_shares import resolve_screener_shares
from vnibb.core.vn_sectors import VN_SECTORS
from vnibb.models.company import Company, Shareholder

# Models for Fallback
from vnibb.models.financials import BalanceSheet, CashFlow, IncomeStatement
from vnibb.models.news import CompanyEvent, Dividend
from vnibb.models.screener import ScreenerSnapshot
from vnibb.models.stock import Stock, StockPrice
from vnibb.models.trading import (
    FinancialRatio, ForeignTrading, IntradayTrade, OrderbookSnapshot, OrderFlowDaily,
)
from vnibb.providers.vnstock.company_events import (
    CompanyEventsQueryParams,
    VnstockCompanyEventsFetcher,
    _normalize_company_action_category,
    _parse_company_action_value,
)

# Providers
from vnibb.providers.vnstock.equity_historical import (
    EquityHistoricalData,
    EquityHistoricalQueryParams,
    HistoricalProviderRows,
    VnstockEquityHistoricalFetcher,
)
from vnibb.providers.vnstock.equity_profile import (
    EquityProfileData,
    EquityProfileQueryParams,
    VnstockEquityProfileFetcher,
)
from vnibb.providers.vnstock.equity_screener import StockScreenerParams, VnstockScreenerFetcher
from vnibb.providers.vnstock.financial_ratios import (
    FinancialRatioData,
    FinancialRatiosQueryParams,
    VnstockFinancialRatiosFetcher,
)
from vnibb.providers.vnstock.financials import (
    FinancialsQueryParams,
    FinancialStatementData,
    StatementType,
    VnstockFinancialsFetcher,
    admitted_interest_expense,
)
from vnibb.providers.vnstock.foreign_trading import (
    ForeignTradingData,
    ForeignTradingQueryParams,
    VnstockForeignTradingFetcher,
)
from vnibb.providers.vnstock.general_rating import VnstockGeneralRatingFetcher
from vnibb.providers.vnstock.intraday import (
    INTRADAY_PROVIDER_LIMIT,
    IntradayQueryParams,
    IntradayTradeData,
    VnstockIntradayFetcher,
)
from vnibb.providers.vnstock.officers import OfficersQueryParams, VnstockOfficersFetcher
from vnibb.providers.vnstock.ownership import VnstockOwnershipFetcher
from vnibb.providers.vnstock.price_depth import VnstockPriceDepthFetcher
from vnibb.providers.vnstock.shareholders import (
    ShareholderData,
    ShareholdersQueryParams,
    VnstockShareholdersFetcher,
)
from vnibb.providers.vnstock.stock_quote import StockQuoteData, VnstockStockQuoteFetcher
from vnibb.providers.vnstock.subsidiaries import SubsidiariesQueryParams, VnstockSubsidiariesFetcher
from vnibb.providers.vnstock.trading_stats import TradingStatsData, VnstockTradingStatsFetcher
from vnibb.services import statement_admission as _statement_admission
from vnibb.services.cache_manager import CacheManager, snapshot_session_coverage
from vnibb.services.comparison_service import comparison_service
from vnibb.services.data_pipeline import (
    CACHE_TTL_ORDERBOOK,
    CACHE_TTL_ORDERBOOK_DAILY,
)
from vnibb.services.data_quality import is_market_business_day
from vnibb.services.dividend_history import (
    RAW_DIVIDEND_SCOPE,
    DividendCoverage,
    DividendDistribution,
    load_dividend_history,
)
from vnibb.services.financial_service import admit_statement_rows, build_ttm_statement_rows, get_financials_with_ttm, normalize_statement_period
from vnibb.services.foreign_flow_coverage import (
    PROVIDER_ROW_CAP,
    build_foreign_flow_coverage,
    provider_row_limit,
    requested_session_dates,
)
from vnibb.services.fundamental_valuation import (
    CAGR_REQUIRED_SPAN_YEARS,
    DATASET_CASH_FLOW,
    VARIANT_YEAR_SUFFIX,
    admit_fundamental_snapshot,
    fundamental_valuation_unavailable_reason,
)
from vnibb.services.fundamental_valuation import (
    SCHEMA_VERSION as FUNDAMENTAL_SCHEMA_VERSION,
)
from vnibb.services.intraday_availability import (
    CoveredTradeWindow,
    Delivery,
    FEED_ERROR_COPY,
    FeedStatus,
    depth_observation,
    intraday_feed,
    latest_trade_observation,
    observation_time,
    provider_feed_failure,
)
from vnibb.services.market_session import (
    expected_market_session, intraday_market_session, verified_market_closure,
)
from vnibb.services.mongo_market_data_service import MongoReadRows, get_mongo_market_data_service
from vnibb.services.news_service import get_company_news_rows
from vnibb.services.vietcap_client import VietcapClient
from vnibb.services.vietcap_financials import persist_vietcap_financials
from vnibb.services.vietcap_ingestion import FinancialAcquisitionPartial, sync_symbol_financials

router = APIRouter()
logger = logging.getLogger(__name__)

VALID_RATIO_PERIOD_RE = re.compile(r"^(?:\d{4}|Q[1-4]-\d{4}|\d{4}-Q[1-4]|TTM)$")

_REFRESH_LOCK = asyncio.Lock()
_REFRESH_IN_FLIGHT: set[str] = set()
VN30_PRIORITY_SYMBOLS = {
    str(symbol).upper()
    for symbol in (VN_SECTORS.get("vn30").symbols if VN_SECTORS.get("vn30") else [])
    if symbol
}


class TransactionFlowPoint(BaseModel):
    date: str
    price: Optional[float] = None
    flow_scope: str = "unknown"
    coverage: Optional[Dict[str, Any]] = None
    observed_buy_value: Optional[float] = None
    observed_sell_value: Optional[float] = None
    observed_gross_value: Optional[float] = None
    observed_net_value: Optional[float] = None
    observed_buy_volume: Optional[int] = None
    observed_sell_volume: Optional[int] = None
    observed_volume: Optional[int] = None
    observed_net_volume: Optional[int] = None
    total_buy_value: Optional[float] = None
    total_sell_value: Optional[float] = None
    total_gross_value: Optional[float] = None
    total_net_value: Optional[float] = None
    total_buy_volume: Optional[int] = None
    total_sell_volume: Optional[int] = None
    total_volume: Optional[int] = None
    total_net_volume: Optional[int] = None
    foreign_net_value: Optional[float] = None
    foreign_net_volume: Optional[int] = None
    proprietary_net_value: Optional[float] = None
    proprietary_net_volume: Optional[int] = None
    domestic_net_value: Optional[float] = None
    domestic_net_volume: Optional[int] = None
    big_order_count: Optional[int] = None
    block_trade_count: Optional[int] = None


class TransactionFlowPayload(BaseModel):
    symbol: str
    days: int
    scopes: List[str]
    modes: List[str]
    note: Optional[str] = None
    data: List[TransactionFlowPoint]


class CorrelationMatrixCell(BaseModel):
    x: str
    y: str
    value: Optional[float] = None


class CorrelationMatrixPayload(BaseModel):
    symbol: str
    sector: Optional[str] = None
    days: int
    symbols: List[str]
    matrix: List[CorrelationMatrixCell]
    returns_count: int
    as_of_date: Optional[date] = None
    symbol_last_data_dates: Dict[str, date] = Field(default_factory=dict)
    overlap_counts: Dict[str, int] = Field(default_factory=dict)


async def _schedule_refresh(key: str, refresh_fn: Callable[[], Awaitable[None]]) -> None:
    async with _REFRESH_LOCK:
        if key in _REFRESH_IN_FLIGHT:
            return
        _REFRESH_IN_FLIGHT.add(key)

    async def runner() -> None:
        try:
            await refresh_fn()
        finally:
            async with _REFRESH_LOCK:
                _REFRESH_IN_FLIGHT.discard(key)

    asyncio.create_task(runner())


def _is_priority_symbol(symbol: str) -> bool:
    return str(symbol or "").upper() in VN30_PRIORITY_SYMBOLS


async def _schedule_critical_reinforcement(
    symbol: str,
    endpoint: str,
    domains: List[str],
) -> None:
    symbol_upper = str(symbol or "").upper()
    if not symbol_upper or not _is_priority_symbol(symbol_upper):
        return

    normalized_domains = sorted(
        {str(domain).strip().lower() for domain in domains if domain and str(domain).strip()}
    )
    if not normalized_domains:
        return

    async def _run_reinforcement() -> None:
        try:
            from vnibb.services.data_pipeline import data_pipeline

            result = await data_pipeline.run_reinforcement(
                symbols=[symbol_upper],
                domains=normalized_domains,
            )
            logger.info(
                "Critical empty payload reinforcement completed (endpoint=%s symbol=%s domains=%s status=%s)",
                endpoint,
                symbol_upper,
                ",".join(normalized_domains),
                result.get("status"),
            )
        except BaseException as exc:
            if _is_control_flow_exception(exc):
                raise
            logger.warning(
                "Critical empty payload reinforcement failed (endpoint=%s symbol=%s domains=%s): %s",
                endpoint,
                symbol_upper,
                ",".join(normalized_domains),
                exc,
            )

    refresh_key = f"reinforce:{endpoint}:{symbol_upper}:{'-'.join(normalized_domains)}"
    await _schedule_refresh(refresh_key, _run_reinforcement)


def _is_control_flow_exception(exc: BaseException) -> bool:
    return isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, GeneratorExit))


class MetricsHistoryResponse(BaseModel):
    symbol: str
    periods: List[str] = []
    roe: List[Optional[float]] = []
    roa: List[Optional[float]] = []
    pe_ratio: List[Optional[float]] = []
    pb_ratio: List[Optional[float]] = []


async def _refresh_profile_cache(symbol: str) -> None:
    cache_manager = CacheManager()
    try:
        params = EquityProfileQueryParams(symbol=symbol)
        data = await asyncio.wait_for(
            VnstockEquityProfileFetcher.fetch(params),
            timeout=10,
        )
        profile_data = data[0] if data else None
        if not profile_data:
            logger.warning(f"Profile refresh returned empty data (symbol={symbol})")
            return
        stored = await cache_manager.store_profile_data(
            symbol, profile_data.model_dump(mode="json")
        )
        if not stored:
            logger.warning("Background profile cache write failed (symbol=%s)", symbol)
            return
        logger.info(f"Background profile refresh complete (symbol={symbol})")
    except BaseException as e:
        if _is_control_flow_exception(e):
            raise
        logger.warning(f"Background profile refresh failed (symbol={symbol}): {e}")

async def _load_financial_statement_fallback(
    db: AsyncSession,
    symbol: str,
    statement_type: str,
    period: str,
    limit: int,
    *,
    source: str | None = None,
) -> list[FinancialStatementData]:
    """Read financial statements from local DB when provider data is unavailable."""
    symbol_upper = symbol.upper()
    period_upper = (period or "").upper()

    type_map = {
        "income": IncomeStatement,
        "income_statement": IncomeStatement,
        "balance": BalanceSheet,
        "balance_sheet": BalanceSheet,
        "cashflow": CashFlow,
        "cash_flow": CashFlow,
    }
    model = type_map.get(statement_type)
    if model is None:
        return []

    normalized_period = "year"
    if period_upper in {"QUARTER", "Q", "Q1", "Q2", "Q3", "Q4", "TTM"}:
        normalized_period = "quarter"

    quarter_filter: Optional[int] = None
    if period_upper in {"Q1", "Q2", "Q3", "Q4"}:
        quarter_filter = int(period_upper[1])

    stmt = (
        select(model)
        .where(
            model.symbol == symbol_upper,
            model.period_type == normalized_period,
            or_(model.source.is_(None), model.source != "issuer_report"),
        )
        .order_by(model.fiscal_year.desc(), model.fiscal_quarter.desc())
    )
    if source is not None:
        stmt = stmt.where(model.source == source)
    if quarter_filter is not None:
        stmt = stmt.where(model.fiscal_quarter == quarter_filter)
    if source is None:
        stmt = stmt.limit(max(limit, 8) if period_upper == "TTM" else limit)

    result = await db.execute(stmt)
    rows = result.scalars().all()

    # One shared projection + admission path, so a reader cannot invent a
    # spelling the writer never persisted or admit a field the loader withholds.
    fallback_rows = [
        _statement_admission.admit_persisted_statement(
            row, statement_type, "quarter" if period_upper == "TTM" else period,
        )
        for row in rows
    ]

    if period_upper == "TTM":
        return _build_ttm_financial_statement_rows(fallback_rows, statement_type=statement_type)

    return fallback_rows


async def _load_mongo_financial_statement_rows(
    symbol: str,
    statement_type: str,
    period: str,
    limit: int,
    records: list[dict[str, Any]] | None = None,
) -> list[FinancialStatementData]:
    """Read descriptor-backed IQ statements before verified free-VCI records."""

    dataset_map = {
        "income": "finance.income_statement",
        "income_statement": "finance.income_statement",
        "balance": "finance.balance_sheet",
        "balance_sheet": "finance.balance_sheet",
        "cashflow": "finance.cash_flow",
        "cash_flow": "finance.cash_flow",
    }
    statement_type_map = {
        "income": StatementType.INCOME,
        "income_statement": StatementType.INCOME,
        "balance": StatementType.BALANCE,
        "balance_sheet": StatementType.BALANCE,
        "cashflow": StatementType.CASHFLOW,
        "cash_flow": StatementType.CASHFLOW,
    }
    dataset = dataset_map.get(statement_type)
    provider_statement_type = statement_type_map.get(statement_type)
    if dataset is None or provider_statement_type is None:
        return []

    requested_period = str(period or "year").strip().upper()
    normalized_period = "quarter" if requested_period in {"QUARTER", "Q", "Q1", "Q2", "Q3", "Q4", "TTM"} else "year"
    service = get_mongo_market_data_service()
    if not service.enabled and records is None:
        return []

    from vnibb.services.vietcap_financials import load_vietcap_financial_rows

    read_limit = min(max(limit * 4, 80), 5000)
    iq_rows = await load_vietcap_financial_rows(
        symbol, dataset, normalized_period, limit=read_limit, records=records,
    )
    rows: list[FinancialStatementData] = []
    for iq_row in iq_rows:
        payload = iq_row.model_dump()
        payload["statement_type"] = provider_statement_type.value
        for source_field, target_field in {
            "profit_before_tax": "pre_tax_profit", "equity": "total_equity",
            "cash": "cash_and_equivalents", "receivables": "accounts_receivable",
            "net_cash_flow": "net_change_in_cash", "capital_expenditure": "capex",
        }.items():
            if source_field in payload:
                payload[target_field] = payload[source_field]
                if source_field in payload.get("unit_metadata", {}):
                    payload["unit_metadata"][target_field] = payload["unit_metadata"][source_field]
        rows.append(FinancialStatementData.model_validate(payload))
    if not rows:
        if records is not None:
            return []
        raw_records = await service.get_raw_dataset_records_precise(
            symbol, dataset=dataset, variant=_financial_dataset_variant(dataset, requested_period),
            limit=read_limit,
        )
        raw_rows = []
        for record in raw_records:
            raw = record.get("raw")
            if not isinstance(raw, dict):
                continue
            source = str(record.get("providerSource") or record.get("source") or "").upper()
            if source != "VCI":
                continue
            lineage = raw.get("_financial_lineage") or {}
            if isinstance(lineage.get("canonical_data"), dict):
                prepared = dict(lineage["canonical_data"])
                prepared["raw_data"] = raw
            else:
                prepared = dict(raw)
            prepared["_source"] = "VCI"
            prepared["_source_envelope"] = {key: value for key, value in record.items() if key != "raw"}
            raw_rows.append(prepared)
        if not raw_rows:
            return []
        rows = VnstockFinancialsFetcher.transform_data(
            FinancialsQueryParams(
                symbol=symbol, statement_type=provider_statement_type,
                period=normalized_period,  # type: ignore[arg-type]
                limit=min(max(limit, 1), 40),
            ),
            raw_rows,
        )
    if requested_period == "TTM":
        ttm_rows = _build_ttm_financial_statement_rows(rows, statement_type=provider_statement_type.value)
        if iq_rows:
            ttm_rows = [row.model_copy(update={"source": "vietcap"}) for row in ttm_rows]
        return ttm_rows
    if requested_period in {"Q1", "Q2", "Q3", "Q4"}:
        rows = [row for row in rows if str(row.period or "").upper().startswith(f"{requested_period}-")]
    rows = _sort_financial_statement_rows(rows)
    return rows[-limit:]


async def _load_mongo_financial_ratio_rows(
    symbol: str,
    period: str,
    *,
    limit: int = 80,
) -> list[FinancialRatioData]:
    """Read descriptor-backed IQ ratios before verified free-VCI records."""

    requested_period = str(period or "year").strip().upper()
    normalized_period = "year" if requested_period in {"YEAR", "FY"} else "quarter"
    service = get_mongo_market_data_service()
    if not service.enabled:
        return []

    from vnibb.services.vietcap_financials import load_vietcap_financial_rows

    read_limit = min(max(limit * 4, 120), 5000)
    rows = await load_vietcap_financial_rows(symbol, "finance.ratio", normalized_period, limit=read_limit)
    if rows:
        rows = [row.model_copy(update={"period": _normalize_ratio_period(row.period) or row.period}) for row in rows]
        return _filter_ratio_rows_for_period(_dedupe_ratio_rows(rows), period)[-limit:]

    raw_records = await service.get_raw_dataset_records_precise(
        symbol, dataset="finance.ratio",
        variant=_financial_dataset_variant("finance.ratio", requested_period), limit=read_limit,
    )
    raw_rows = [
        {**record["raw"], "_source": "VCI",
         "_source_envelope": {key: value for key, value in record.items() if key != "raw"}}
        for record in raw_records
        if isinstance(record.get("raw"), dict)
        and str(record.get("providerSource") or record.get("source") or "").upper() == "VCI"
    ]
    if not raw_rows:
        return []

    if normalized_period == "quarter":
        prepared_rows: list[dict[str, Any]] = []
        for raw_row in raw_rows:
            prepared = dict(raw_row)
            if not prepared.get("period"):
                year_hint = prepared.get("yearReport") or prepared.get("fiscalYear") or prepared.get("year")
                quarter_hint = prepared.get("quarter") or prepared.get("fiscalQuarter")
                try:
                    year_value = int(float(year_hint))
                    quarter_value = int(float(quarter_hint))
                except (TypeError, ValueError):
                    year_value = 0
                    quarter_value = 0
                if 1900 <= year_value <= 2100 and 1 <= quarter_value <= 4:
                    prepared["period"] = f"{year_value}-Q{quarter_value}"
                    prepared["fiscalYear"] = year_value
                    prepared["fiscalQuarter"] = quarter_value
                    prepared.pop("yearReport", None)
            prepared_rows.append(prepared)
        raw_rows = prepared_rows

    rows = VnstockFinancialRatiosFetcher.transform_data(
        FinancialRatiosQueryParams(symbol=symbol, period=normalized_period),
        raw_rows,
    )
    rows = [
        row.model_copy(update={"period": _normalize_ratio_period(row.period) or row.period})
        for row in rows
    ]
    rows = _dedupe_ratio_rows(rows)
    rows = _filter_ratio_rows_for_period(rows, period)
    return rows[-limit:]


def _build_ttm_financial_statement_rows(
    rows: list[FinancialStatementData], *, statement_type: str
) -> list[FinancialStatementData]:
    return build_ttm_statement_rows(rows, statement_type)


def _financial_dataset_variant(dataset: str, period: str) -> str:
    normalized_period = str(period or "year").strip().upper()
    suffix = "quarter" if normalized_period in {"QUARTER", "Q", "Q1", "Q2", "Q3", "Q4", "TTM"} else "year"
    return f"{dataset}.{suffix}"


# Rejected provider metrics also invalidate the alias columns that mirror them.
_FINANCIAL_METRIC_ALIASES = {
    "total_equity": ("equity",),
    "cash_and_equivalents": ("cash",),
    "net_change_in_cash": ("net_cash_flow",),
    "capex": ("capital_expenditure",),
}


def _field_metric_rejected(item: FinancialStatementData, field_name: str) -> bool:
    """True when a provider field was explicitly rejected, so it must stay unavailable.

    A rejected metric is not a missing value: merging or reconstructing it would
    present a number the provider lineage refused to certify.
    """
    metadata = item.unit_metadata.get(field_name)
    return isinstance(metadata, dict) and bool(metadata.get("unavailable_reason"))


def _financial_statement_identity(item: FinancialStatementData) -> tuple[str, int, int]:
    period_text = normalize_statement_period(
        getattr(item, "period", ""), fiscal_year=item.fiscal_year, fiscal_quarter=item.fiscal_quarter,
    ) or str(getattr(item, "period", "") or "")
    year_match = re.search(r"(20\d{2})", period_text.upper())
    quarter_match = re.search(r"Q([1-4])", period_text.upper())
    fiscal_year = getattr(item, "fiscal_year", None)
    fiscal_quarter = getattr(item, "fiscal_quarter", None)
    return (
        period_text,
        int(fiscal_year or (int(year_match.group(1)) if year_match else 0)),
        int(fiscal_quarter or (int(quarter_match.group(1)) if quarter_match else 0)),
    )


def _merge_financial_statement_rows(
    primary_rows: list[FinancialStatementData],
    fallback_rows: list[FinancialStatementData],
) -> list[FinancialStatementData]:
    if not primary_rows:
        return fallback_rows
    if not fallback_rows:
        return primary_rows

    fallback_lookup = {_financial_statement_identity(item): item for item in fallback_rows}
    merged: list[FinancialStatementData] = []
    seen: set[tuple[str, int, int]] = set()

    for item in primary_rows:
        identity = _financial_statement_identity(item)
        seen.add(identity)
        fallback = fallback_lookup.get(identity)
        if (identity == ("TTM", 0, 0)
                and item.unavailable_reason in {"missing_quarterly_source_data", "ttm_calculation_failed"}
                and not (item.source or item.value_unit or item.source_periods or item.raw_data or item.unit_metadata)):
            candidates = [candidate for candidate in fallback_rows
                if candidate.period.upper().startswith("TTM")
                and (candidate.symbol.upper(), candidate.statement_type) == (item.symbol.upper(), item.statement_type)]
            if len(candidates) == 1:
                candidate = admit_statement_rows(candidates, "TTM")[0]
                if candidate.unavailable_reason and candidate.source_periods and (candidate.raw_data or {}).get("source_rows"):
                    for field_name in FinancialStatementData.model_fields:
                        if field_name not in {"fiscal_year", "fiscal_quarter"} and isinstance(getattr(candidate, field_name), (int, float)):
                            setattr(candidate, field_name, None)
                    merged.append(candidate)
                    seen.add(_financial_statement_identity(candidate))
                    continue
                if not candidate.unavailable_reason:
                    fallback = candidate
        if fallback is None:
            merged.append(item)
            continue
        if (item.symbol.upper(), item.statement_type) != (fallback.symbol.upper(), fallback.statement_type):
            merged.append(item)
            continue
        if (
            identity[0] == "TTM"
            and item.unavailable_reason in {"missing_quarterly_source_data", "ttm_calculation_failed"}
            and not (item.source or item.value_unit or item.source_periods or item.raw_data or item.unit_metadata)
            and not fallback.unavailable_reason
            and fallback.source
            and fallback.value_unit == "VND"
            and fallback.consolidation_basis is not None
            and fallback.source_periods
            and (
                (fallback.aggregation_basis, fallback.flow_basis) == ("four_quarter_flow_sum", "trailing_twelve_months")
                or (item.statement_type == "balance" and fallback.aggregation_basis == "latest_quarter_snapshot")
            )
        ):
            merged.append(fallback)
            seen.add(_financial_statement_identity(fallback))
            continue
        snapshot_merge = (item.period.upper().startswith("TTM")
            and item.statement_type in {"balance", "balance_sheet"}
            and item.aggregation_basis == "latest_quarter_snapshot")
        if snapshot_merge:
            item, fallback = admit_statement_rows([item, fallback], "TTM")
            if (fallback.aggregation_basis != "latest_quarter_snapshot"
                    or item.source_periods != fallback.source_periods or item.source != fallback.source):
                merged.append(item)
                continue
        if item.unavailable_reason or fallback.unavailable_reason:
            merged.append(item)
            continue
        primary_basis = {str(value.get("consolidation_basis")) for value in item.unit_metadata.values()}
        fallback_basis = {str(value.get("consolidation_basis")) for value in fallback.unit_metadata.values()}
        if (item.source or fallback.source) and (item.value_unit != "VND" or fallback.value_unit != "VND"):
            merged.append(item)
            continue
        if (item.consolidation_basis, item.flow_basis) != (fallback.consolidation_basis, fallback.flow_basis):
            merged.append(item)
            continue
        if item.value_unit != fallback.value_unit or primary_basis != fallback_basis:
            merged.append(item)
            continue
        if snapshot_merge:
            # Merge the admitted quarter evidence, not the derived snapshot scalars.
            source = _merge_financial_statement_rows(
                [FinancialStatementData.model_validate(item.raw_data["source_rows"][0])],
                [FinancialStatementData.model_validate(fallback.raw_data["source_rows"][0])],
            )[0]
            merged.append(source.model_copy(update={
                "period": item.period, "aggregation_basis": item.aggregation_basis,
                "source_periods": item.source_periods, "raw_data": {
                    "primary": item.raw_data, "fallback": fallback.raw_data,
                    "source_rows": [source.model_dump(mode="json")],
                },
            }))
            continue
        item = item.model_copy(deep=True)
        for field_name in FinancialStatementData.model_fields:
            rejected = item if _field_metric_rejected(item, field_name) else fallback
            if _field_metric_rejected(rejected, field_name):
                setattr(item, field_name, None)
                item.unit_metadata[field_name] = rejected.unit_metadata[field_name]

        payload = item.model_dump(mode="json")
        fallback_payload = fallback.model_dump(mode="json")
        for field_name in FinancialStatementData.model_fields:
            if _field_metric_rejected(item, field_name) or _field_metric_rejected(fallback, field_name):
                continue
            if payload.get(field_name) is None and fallback_payload.get(field_name) is not None:
                payload[field_name] = fallback_payload[field_name]
                if field_name in fallback.unit_metadata:
                    payload["unit_metadata"][field_name] = fallback.unit_metadata[field_name]
        payload["raw_data"] = {"primary": item.raw_data, "fallback": fallback.raw_data}
        merged.append(FinancialStatementData.model_validate(payload))

    for item in fallback_rows:
        identity = _financial_statement_identity(item)
        if identity not in seen:
            merged.append(item)

    return merged




def _normalize_financial_metric_key(raw_key: Any) -> str:
    cleaned = str(raw_key or "").strip().lower()
    if not cleaned:
        return ""
    cleaned = (
        cleaned.replace("&", " and ")
        .replace("%", " pct ")
        .replace(".", "_")
        .replace("/", "_")
        .replace("-", "_")
        .replace("(", " ")
        .replace(")", " ")
        .replace(" ", "_")
    )
    cleaned = unicodedata.normalize("NFKD", cleaned).encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^a-z0-9_]", "", cleaned)
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    return cleaned


def _build_financial_metric_lookup(raw_payload: Any) -> dict[str, Any]:
    if not isinstance(raw_payload, dict):
        return {}
    lineage = raw_payload.get("_financial_lineage")
    if isinstance(lineage, dict):
        if lineage.get("unavailable_reason") or lineage.get("value_unit") != "VND":
            return {}
        raw_payload = lineage.get("canonical_data") or {}
    elif "provider_rows" in raw_payload or "source_reports" in raw_payload or raw_payload.get("unavailable_reason"):
        return {}

    lookup: dict[str, Any] = {}
    for key, value in raw_payload.items():
        normalized = _normalize_financial_metric_key(key)
        if normalized and normalized not in lookup:
            lookup[normalized] = value
    return lookup


def _metric_evidence(row: FinancialStatementData, field_name: str) -> dict | None:
    for name in (field_name, *_FINANCIAL_METRIC_ALIASES.get(field_name, ())):
        evidence = row.unit_metadata.get(name)
        if isinstance(evidence, dict) and evidence:
            return evidence
    lineage = (row.raw_data or {}).get("_financial_lineage")
    if not isinstance(lineage, dict):
        return None
    sources = (
        (lineage.get("canonical_data") or {}).get("unit_metadata") or {},
        lineage.get("unit_metadata") or {},
    )
    for source in sources:
        for name in (field_name, *_FINANCIAL_METRIC_ALIASES.get(field_name, ())):
            evidence = source.get(name)
            if isinstance(evidence, dict) and evidence:
                return evidence
    return None


def _record_derivation(
    row: FinancialStatementData,
    field_name: str,
    expression: str,
    sources: list[tuple[FinancialStatementData, str]],
) -> None:
    """Attach unit evidence to a value `row` derived from other admitted fields.

    A derived figure has no provider record of its own, so its unit is only as
    good as its components. Missing component evidence leaves the field without
    evidence, and admission withholds it instead of asserting a unit (#206).
    """
    if field_name in row.unit_metadata or not sources:
        return
    components = []
    for source_row, name in sources:
        evidence = _metric_evidence(source_row, name)
        if evidence is None:
            return
        components.append(evidence)
    row.unit_metadata[field_name] = {
        "unit": "VND",
        "value_unit": "VND",
        "derivation": expression,
        "unitEvidence": {
            "kind": "derived_from_admitted_fields",
            "expression": expression,
            "fields": [name for _, name in sources],
            "value_unit": "VND",
        },
        "components": components,
    }


def _lookup_financial_metric(raw_payload: Any, *aliases: str) -> Optional[float]:
    lookup = _build_financial_metric_lookup(raw_payload)
    for alias in aliases:
        normalized = _normalize_financial_metric_key(alias)
        if normalized in lookup:
            parsed = _coerce_optional_float(lookup.get(normalized))
            if parsed is not None:
                return parsed
    return None


def _sum_financial_metrics(raw_payload: Any, *aliases: str) -> Optional[float]:
    lookup = _build_financial_metric_lookup(raw_payload)
    values: list[float] = []
    for alias in aliases:
        normalized = _normalize_financial_metric_key(alias)
        if normalized not in lookup:
            continue
        parsed = _coerce_optional_float(lookup.get(normalized))
        if parsed is not None:
            values.append(parsed)
    if not values:
        return None
    return sum(values)


BANK_CLASSIFICATION_TERMS = (
    "bank",
    "banking",
    "commercial bank",
    "joint stock commercial bank",
    "ngan hang",
)

BANK_UNSUPPORTED_RATIO_FIELDS = (
    "ps",
    "ev_ebitda",
    "ev_sales",
    "ebitda",
    "roic",
    "current_ratio",
    "quick_ratio",
    "cash_ratio",
    "inventory_turnover",
    "gross_margin",
    "net_margin",
    "operating_margin",
    "debt_service_coverage",
    "ocf_debt",
    "ocf_sales",
    "fcf_yield",
    "debt_equity",
)

BANK_NATIVE_RATIO_FIELDS = (
    "loan_to_deposit",
    "casa_ratio",
    "deposit_growth",
    "nim",
    "equity_to_assets",
    "asset_yield",
    "credit_cost",
    "provision_coverage",
)


def _normalize_classification_text(value: Any) -> str:
    return _normalize_financial_metric_key(value).replace("_", " ")


def _is_bank_like_classification(*values: Any) -> bool:
    for value in values:
        normalized = _normalize_classification_text(value)
        if not normalized:
            continue
        if any(term in normalized for term in BANK_CLASSIFICATION_TERMS):
            return True
    return False


def _apply_bank_ratio_normalization(item: FinancialRatioData) -> FinancialRatioData:
    for field_name in BANK_UNSUPPORTED_RATIO_FIELDS:
        setattr(item, field_name, None)
    return item


def _statement_period_sort_key(period_value: Any) -> int:
    period_text = (
        str(normalize_statement_period(period_value) or period_value or "").strip().upper()
    )
    if not period_text:
        return 0

    year_match = re.search(r"(20\d{2})", period_text)
    year = int(year_match.group(1)) if year_match else 0
    quarter_match = re.search(r"Q([1-4])", period_text)
    quarter = int(quarter_match.group(1)) if quarter_match else 0

    if "TTM" in period_text:
        return year * 10 + 9
    if "YTD" in period_text:
        return year * 10 + 8
    if quarter:
        return year * 10 + quarter
    return year * 10


def _sort_financial_statement_rows(
    rows: list[FinancialStatementData],
) -> list[FinancialStatementData]:
    return sorted(rows, key=lambda item: _statement_period_sort_key(item.period))


def _select_retained_financial_rows(
    primary: list[FinancialStatementData], secondary: list[FinancialStatementData], limit: int,
) -> list[FinancialStatementData]:
    # ponytail: compare revisions only when a verified fiscal-revision contract exists.
    def valid_identity(row: FinancialStatementData) -> bool:
        return bool(re.fullmatch(r"20\d{2}", str(row.period))) and (
            row.fiscal_year is None or row.fiscal_year == int(row.period)
        ) and row.fiscal_quarter is None

    def same_basis(first: FinancialStatementData, second: FinancialStatementData) -> bool:
        return (
            first.symbol.upper() == second.symbol.upper()
            and first.statement_type == second.statement_type
            and first.currency == second.currency == "VND"
            and first.value_unit == second.value_unit == "VND"
            and first.consolidation_basis in {"consolidated", "separate"}
            and first.consolidation_basis == second.consolidation_basis
            and first.flow_basis == second.flow_basis
            and first.aggregation_basis == second.aggregation_basis
        )

    def withheld(row: FinancialStatementData, reason: str) -> FinancialStatementData:
        return admit_statement_rows([row.model_copy(update={"unavailable_reason": reason})], "year")[0]

    selected = {_financial_statement_identity(row): row for row in primary}
    for row in secondary:
        identity = _financial_statement_identity(row)
        existing = selected.get(identity)
        if existing is not None and existing.source != row.source:
            if not same_basis(existing, row) or existing.source_periods != row.source_periods:
                reason = "unverified_financial_basis"
            elif existing.unavailable_reason or row.unavailable_reason:
                reason = existing.unavailable_reason or row.unavailable_reason
            else:
                conflicting = any(
                    isinstance(getattr(existing, name, None), (int, float))
                    and isinstance(getattr(row, name, None), (int, float))
                    and getattr(existing, name) != getattr(row, name)
                    for name in FinancialStatementData.model_fields
                    if name not in {"fiscal_year", "fiscal_quarter"}
                )
                reason = "conflicting_source_observations" if conflicting else "unverified_financial_revision"
            selected[identity] = withheld(existing, reason)
        elif existing is None:
            references = [candidate for candidate in primary if valid_identity(candidate)]
            if references and valid_identity(row):
                reference = max(references, key=lambda candidate: int(candidate.period))
                if not same_basis(reference, row):
                    if int(row.period) > int(reference.period):
                        row = withheld(row, row.unavailable_reason or "unverified_financial_basis")
                    elif int(row.period) < int(reference.period):
                        current = selected[_financial_statement_identity(reference)]
                        if not current.unavailable_reason and not row.unavailable_reason and all(
                            any(isinstance(getattr(candidate, name), (int, float))
                                for name in FinancialStatementData.model_fields
                                if name not in {"fiscal_year", "fiscal_quarter"})
                            for candidate in (current, row)
                        ):
                            selected[_financial_statement_identity(reference)] = withheld(
                                current, "unverified_financial_basis"
                            )
            selected[identity] = row
    rows = list(selected.values())
    if primary and secondary:
        rows = [row for row in rows if valid_identity(row)]
    return _sort_financial_statement_rows(rows)[-limit:]


async def _is_bank_like_symbol(db: AsyncSession, symbol: str) -> bool:
    stock_row = (
        await db.execute(
            select(Stock.industry, Stock.sector).where(Stock.symbol == symbol).limit(1)
        )
    ).one_or_none()
    if stock_row is not None and _is_bank_like_classification(stock_row.industry, stock_row.sector):
        return True

    screener_row = (
        await db.execute(
            select(ScreenerSnapshot.industry)
            .where(ScreenerSnapshot.symbol == symbol)
            .order_by(ScreenerSnapshot.snapshot_date.desc())
            .limit(1)
        )
    ).one_or_none()
    if screener_row is not None and _is_bank_like_classification(screener_row.industry):
        return True

    return False


def _enrich_financial_statement_rows(
    rows: list[FinancialStatementData],
) -> list[FinancialStatementData]:
    if not rows:
        return rows

    rows_by_period = {
        str(item.period or "").upper(): item for item in rows if str(item.period or "").strip()
    }

    for item in rows:
        if item.unavailable_reason:
            continue
        raw_data = item.raw_data if isinstance(item.raw_data, dict) else {}
        # A row whose currency/unit basis was never certified cannot publish
        # anything this pass derives, so mark the refusal once and withhold the
        # fill at the end (#206).
        refused_basis = (
            "unverified_statement_currency_or_unit"
            if item.currency != "VND" or item.value_unit != "VND"
            else None
        )
        # A provider-rejected metric is not a missing value, so it must not feed
        # a lookup or an accounting identity. Resolve the set before any
        # derivation and reset those fields once, at the end.
        rejected = {
            metric for metric, metadata in item.unit_metadata.items()
            if isinstance(metadata, dict) and metadata.get("unavailable_reason")
        }
        pre_fill = {
            name: getattr(item, name, None) for name in FinancialStatementData.model_fields
        }
        if item.total_equity is None:
            item.total_equity = _pick_optional_float(
                item.total_equity,
                _lookup_financial_metric(
                    raw_data,
                    "total_equity",
                    "equity",
                    "shareholders_equity",
                    "owners_equity_bn_vnd",
                    "owners_equitybn_vnd",
                    "capital_and_reserves_bn_vnd",
                    "owner_s_equity_bn_vnd",
                    "owner_s_equity",
                ),
            )
            if (
                item.total_equity is None
                and item.total_assets not in (None, 0)
                and item.total_liabilities not in (None, 0)
            ):
                item.total_equity = item.total_assets - item.total_liabilities
                _record_derivation(
                    item,
                    "total_equity",
                    "total_assets - total_liabilities",
                    [(item, "total_assets"), (item, "total_liabilities")],
                )

        if item.cash_and_equivalents is None:
            item.cash_and_equivalents = _lookup_financial_metric(
                raw_data,
                "cash_and_equivalents",
                "cash_and_cash_equivalents",
                "cash_and_cash_equivalents_bn_vnd",
                "cash",
                "balances_with_the_sbv",
            )
        if item.cash is None:
            item.cash = item.cash_and_equivalents
        if item.equity is None:
            item.equity = item.total_equity

        if item.customer_deposits is None:
            item.customer_deposits = _lookup_financial_metric(
                raw_data,
                "customer_deposits",
                "deposits_from_customers",
                "tien_gui_cua_khach_hang",
            )

        if item.selling_general_admin is None:
            # A direct `selling_general_admin` is a reported figure; the sum of
            # the expense families is not, so its unit is only as good as the
            # operands that produced it (#206).
            combined = _lookup_financial_metric(raw_data, "selling_general_admin")
            if combined is not None:
                item.selling_general_admin = combined
            else:
                operands = [
                    (item, name, value)
                    for name, value in (
                        ("selling_expenses", _lookup_financial_metric(
                            raw_data, "selling_expenses", "chi_phi_ban_hang"
                        )),
                        ("general_and_administrative_expenses", _lookup_financial_metric(
                            raw_data,
                            "general_and_administrative_expenses",
                            "general_and_admin_expenses",
                            "chi_phi_quan_ly_dn",
                            "chi_phi_quan_ly_doanh_nghiep",
                        )),
                    )
                    if value is not None
                ]
                if operands:
                    item.selling_general_admin = sum(value for _, _, value in operands)
                    _record_derivation(
                        item,
                        "selling_general_admin",
                        " + ".join(name for _, name, _ in operands),
                        [(row, name) for row, name, _ in operands],
                    )

        if item.research_development is None:
            item.research_development = _lookup_financial_metric(
                raw_data,
                "research_development",
                "research_and_development",
                "rd_expense",
            )

        if item.depreciation is None:
            item.depreciation = _lookup_financial_metric(
                raw_data,
                "depreciation",
                "depreciation_and_amortization",
                "depreciation_and_amortisation",
                "depreciation_of_fixed_assets",
                "depreciation_of_fixed_assets_and_properties_investment",
                "chi_phi_khau_hao",
                "khau_hao_tscd",
                "khau_hao_tai_san_co_dinh",
            )

        if item.accounts_payable is None:
            item.accounts_payable = _lookup_financial_metric(
                raw_data,
                "accounts_payable",
                "trade_accounts_payable",
                "short_term_trade_accounts_payable",
                "short_term_trade_payable",
                "long_term_trade_payables",
                "phai_tra_nguoi_ban",
                "n_1_short_term_trade_accounts_payable",
                "n_8_trade_accounts_payable",
                "n_5_long_term_trade_payables",
            )

        if item.goodwill is None:
            item.goodwill = _lookup_financial_metric(
                raw_data,
                "goodwill",
                "good_will_bn_vnd",
                "loi_the_thuong_mai",
                "loi_the_thuong_mai_dong",
                "n_5_goodwill",
                "n_6_goodwill",
                "vii_goodwill_before_2015",
            )

        if item.intangible_assets is None:
            item.intangible_assets = _lookup_financial_metric(
                raw_data,
                "intangible_assets",
                "intangible_fixed_assets",
                "tai_san_vo_hinh",
                "n_3_intangible_fixed_assets",
            )

        capex_rejected = bool({"capex", "capital_expenditure"} & rejected)
        capex_value = None if capex_rejected else _pick_optional_float(item.capex, item.capital_expenditure)
        if capex_value is None and not capex_rejected:
            capex_value = _lookup_financial_metric(
                raw_data,
                "capex",
                "capital_expenditure",
                "purchase_of_fixed_assets",
                "payments_for_purchase_of_fixed_assets",
                "payment_for_fixed_assets_constructions_and_other_long_term_assets",
                "mua_sam_tai_san_co_dinh",
                "mua_sam_tscd",
                "chi_phi_dau_tu_tai_san_co_dinh",
            )
        if item.capex is None and not capex_rejected:
            item.capex = capex_value
        if item.capital_expenditure is None and not capex_rejected:
            item.capital_expenditure = capex_value

        if item.free_cash_flow is None and "free_cash_flow" not in rejected:
            item.free_cash_flow = _lookup_financial_metric(
                raw_data,
                "free_cash_flow",
                "free_cashflow",
            )
        if (
            item.free_cash_flow is None
            and "free_cash_flow" not in rejected
            and item.operating_cash_flow is not None
            and capex_value is not None
        ):
            item.free_cash_flow = item.operating_cash_flow + capex_value
            _record_derivation(
                item,
                "free_cash_flow",
                "operating_cash_flow + capex",
                [(item, "operating_cash_flow"), (item, "capex")],
            )

        if (
            item.statement_type == StatementType.INCOME.value
            and item.depreciation is None
            and "depreciation" not in rejected
        ):
            cashflow_match = rows_by_period.get(str(item.period or "").upper())
            if cashflow_match is not None and cashflow_match is not item:
                depreciation_value = _pick_optional_float(
                    item.depreciation,
                    cashflow_match.depreciation,
                    _lookup_financial_metric(
                        cashflow_match.raw_data, "depreciation", "depreciation_and_amortisation"
                    ),
                )
                item.depreciation = depreciation_value
                if depreciation_value is not None:
                    evidence = _metric_evidence(cashflow_match, "depreciation")
                    if evidence is not None:
                        item.unit_metadata.setdefault("depreciation", evidence)

        if item.ebitda is None and "ebitda" not in rejected:
            item.ebitda = _lookup_financial_metric(raw_data, "ebitda", "ebitda_bn_vnd")
        if (
            item.ebitda is None
            and "ebitda" not in rejected
            and item.operating_income is not None
            and item.depreciation is not None
        ):
            item.ebitda = item.operating_income + abs(item.depreciation)
            _record_derivation(
                item,
                "ebitda",
                "operating_income + abs(depreciation)",
                [(item, "operating_income"), (item, "depreciation")],
            )

        # A value this function filled in has no provider record of its own. Its
        # unit is only as good as the field it was copied from, so carry that
        # field's evidence forward. Without it admission withholds the value
        # rather than asserting an unsourced unit (#206).
        for name in FinancialStatementData.model_fields:
            if getattr(item, name, None) is None or pre_fill.get(name) is not None:
                continue
            evidence = _metric_evidence(item, name)
            if evidence is not None:
                # Aliases need no copy: admission resolves `cash`/`equity` to
                # `cash_and_equivalents`/`total_equity` itself.
                item.unit_metadata.setdefault(name, evidence)

        if refused_basis:
            # Nothing this pass filled can claim the row's uncertified basis.
            for name in FinancialStatementData.model_fields:
                if getattr(item, name, None) is None or pre_fill.get(name) is not None:
                    continue
                setattr(item, name, None)
                for alias in _FINANCIAL_METRIC_ALIASES.get(name, ()):
                    setattr(item, alias, None)
                item.unit_metadata.setdefault(name, {}).setdefault(
                    "unavailable_reason", refused_basis
                )

        # A provider-rejected metric is not a missing value. Filling it from a raw
        # lookup or an accounting identity would publish a number the lineage refused.
        for metric, metadata in item.unit_metadata.items():
            if not (isinstance(metadata, dict) and metadata.get("unavailable_reason")):
                continue
            if metric in FinancialStatementData.model_fields:
                setattr(item, metric, None)
            for alias in _FINANCIAL_METRIC_ALIASES.get(metric, ()):
                setattr(item, alias, None)

    return _sort_financial_statement_rows(rows)


def _final_statement_admission(
    rows: list[FinancialStatementData], period: str,
) -> list[FinancialStatementData]:
    """Re-admit rows after enrichment so no uncertified value escapes.

    #206: merge, enrichment and cross-fill run after the provider's admission, so
    a metric absent at admission could be re-derived later and returned without
    unit evidence. Every monetary field must clear the same gate before returning.
    """
    if not rows:
        return rows
    return admit_statement_rows(rows, period)


async def _cross_fill_income_statement_rows(
    db: AsyncSession,
    symbol: str,
    period: str,
    limit: int,
    rows: list[FinancialStatementData],
) -> list[FinancialStatementData]:
    if not rows:
        return rows

    cashflow_rows = _enrich_financial_statement_rows(
        await _load_financial_statement_fallback(
            db=db,
            symbol=symbol,
            statement_type=StatementType.CASHFLOW.value,
            period=period,
            limit=max(limit, len(rows)),
        )
    )
    cashflow_by_period = {
        str(item.period or "").upper(): item
        for item in cashflow_rows
        if str(item.period or "").strip()
    }

    for item in rows:
        cashflow_row = cashflow_by_period.get(str(item.period or "").upper())
        if cashflow_row is None:
            continue
        if item.unavailable_reason or cashflow_row.unavailable_reason or item.value_unit != "VND" or cashflow_row.value_unit != "VND":
            continue
        if item.consolidation_basis is None or (item.source, item.consolidation_basis, item.flow_basis) != (
            cashflow_row.source, cashflow_row.consolidation_basis, cashflow_row.flow_basis):
            continue
        depreciation_rejected = bool(
            (item.unit_metadata.get("depreciation") or {}).get("unavailable_reason")
        )
        if item.depreciation is None and not depreciation_rejected:
            filled = _coerce_optional_float(cashflow_row.depreciation)
            if filled is not None:
                # Only an admitted cashflow number counts as a fill; taking its
                # (empty) metadata anyway would erase the income row's own
                # evidence for a value this branch never supplied.
                item.depreciation = filled
                item.unit_metadata["depreciation"] = cashflow_row.unit_metadata.get("depreciation", {})
                item.raw_data = {"primary": item.raw_data, "depreciation_source": cashflow_row.raw_data}
        if (
            item.ebitda is None
            and (item.unit_metadata.get("ebitda") or {}).get("unavailable_reason") is None
            and item.operating_income is not None
            and item.depreciation is not None
        ):
            item.ebitda = item.operating_income + abs(item.depreciation)
            _record_derivation(
                item,
                "ebitda",
                "operating_income + abs(depreciation)",
                [(item, "operating_income"), (item, "depreciation")],
            )

    return _sort_financial_statement_rows(rows)


def _coerce_iso_timestamp(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()

    raw = str(value).strip()
    if not raw:
        return None

    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).isoformat()
    except ValueError:
        return _coerce_iso_date(raw)


def _pick_latest_iso_date_from_rows(rows: list[dict[str, Any]], *keys: str) -> Optional[str]:
    latest_value: date | None = None
    for row in rows:
        for key in keys:
            iso_value = _coerce_iso_date(row.get(key))
            if not iso_value:
                continue
            try:
                parsed = date.fromisoformat(iso_value)
            except ValueError:
                continue
            if latest_value is None or parsed > latest_value:
                latest_value = parsed
    return latest_value.isoformat() if latest_value else None


async def _get_model_last_updated(
    db: AsyncSession,
    model: Any,
    symbol: str,
) -> Optional[str]:
    result = await db.execute(
        select(func.max(model.updated_at)).where(model.symbol == symbol.upper())
    )
    return _coerce_iso_timestamp(result.scalar())


async def _get_profile_last_data_date(db: AsyncSession, symbol: str) -> Optional[str]:
    symbol_upper = symbol.upper()
    company_result = await db.execute(
        select(func.max(Company.updated_at)).where(Company.symbol == symbol_upper)
    )
    stock_result = await db.execute(
        select(func.max(Stock.updated_at)).where(Stock.symbol == symbol_upper)
    )

    company_last_updated = _coerce_iso_timestamp(company_result.scalar())
    if company_last_updated:
        return company_last_updated

    return _coerce_iso_timestamp(stock_result.scalar())


def _apply_adjustment_mode_to_ohlc(
    *,
    open_value: float,
    high_value: float,
    low_value: float,
    close_value: float,
    adjusted_close: Any,
    adjustment_mode: str,
) -> tuple[float, float, float, float, Optional[float], bool]:
    normalized_mode = str(adjustment_mode or "raw").strip().lower() or "raw"
    raw_close = _coerce_optional_float(close_value)
    adjusted_close_value = _coerce_optional_float(adjusted_close)

    if normalized_mode != "adjusted" or raw_close in (None, 0) or adjusted_close_value in (None, 0):
        return (
            float(open_value),
            float(high_value),
            float(low_value),
            float(close_value),
            None,
            False,
        )

    factor = adjusted_close_value / raw_close
    if not math.isfinite(factor) or factor <= 0:
        return (
            float(open_value),
            float(high_value),
            float(low_value),
            float(close_value),
            None,
            False,
        )

    return (
        adjusted_close_value if open_value == raw_close else float(open_value) * factor,
        adjusted_close_value if high_value == raw_close else float(high_value) * factor,
        adjusted_close_value if low_value == raw_close else float(low_value) * factor,
        adjusted_close_value,
        factor,
        True,
    )


def _apply_adjustment_mode_to_historical_row(
    row: EquityHistoricalData, adjustment_mode: str
) -> EquityHistoricalData:
    raw_close = row.raw_close if row.raw_close is not None else row.close
    adjusted_open, adjusted_high, adjusted_low, resolved_close, factor, applied = (
        _apply_adjustment_mode_to_ohlc(
            open_value=row.open,
            high_value=row.high,
            low_value=row.low,
            close_value=raw_close,
            adjusted_close=row.adjusted_close,
            adjustment_mode=adjustment_mode if row.price_unit != "index_points" else "raw",
        )
    )
    return row.model_copy(
        update={
            "open": adjusted_open,
            "high": adjusted_high,
            "low": adjusted_low,
            "close": resolved_close,
            "raw_close": raw_close,
            "adjustment_factor": factor,
            "adjustment_mode": str(adjustment_mode or "raw").strip().lower() or "raw",
            "adjustment_applied": applied,
        }
    )


def _to_historical_data(row: StockPrice, *, adjustment_mode: str = "raw") -> Optional[EquityHistoricalData]:
    record = persisted_price_record(row)
    return _to_historical_data_from_payload(
        {**record, "price_source": record.get("price_source") or record.get("source")},
        adjustment_mode=adjustment_mode,
    )


def _to_historical_data_from_mongo(
    row: dict[str, Any], *, adjustment_mode: str = "raw"
) -> Optional[EquityHistoricalData]:
    return _to_historical_data_from_payload(_mongo_historical_payload(row), adjustment_mode=adjustment_mode)


def _mongo_historical_payload(row: dict[str, Any]) -> dict[str, Any]:
    return {
        **row, "time": row.get("tradeDate") or row.get("time") or row.get("date"),
        "price_source": row.get("price_source") or row.get("providerSource") or row.get("source"),
    }


async def _load_historical_from_db(
    db: AsyncSession,
    symbol: str,
    start_date: date,
    end_date: date,
    interval: str,
    adjustment_mode: str = "raw",
) -> List[EquityHistoricalData]:
    interval_value = interval or "1D"
    stmt = (
        select(StockPrice)
        .where(
            StockPrice.symbol == symbol,
            StockPrice.interval == interval_value,
            StockPrice.time >= start_date,
            StockPrice.time <= end_date,
        )
        .order_by(StockPrice.time.asc())
    )

    rows = (await db.execute(stmt)).scalars().all()
    return [item for row in rows if (item := _to_historical_data(row, adjustment_mode=adjustment_mode)) is not None]


async def _load_historical_from_mongo(
    symbol: str,
    start_date: date,
    end_date: date,
    interval: str,
    adjustment_mode: str = "raw",
    include_provenance: bool = False,
) -> list[EquityHistoricalData] | tuple[list[EquityHistoricalData], list[dict[str, Any]]]:
    if (interval or "1D").upper() != "1D":
        return ([], []) if include_provenance else []

    mongo = get_mongo_market_data_service()
    if not mongo.enabled:
        return ([], []) if include_provenance else []

    expected_unit = "index_points" if is_index_symbol(symbol) else "VND"

    def qualifies(doc: dict[str, Any]) -> bool:
        row = _to_historical_data_from_mongo(doc, adjustment_mode=adjustment_mode)
        return row is not None and row.price_unit == expected_unit and _usable_historical_ohlc(row)

    docs = await mongo.get_eod_prices_between(
        symbol,
        start_date=start_date,
        end_date=end_date,
        include_provenance=True,
        include_candidates=include_provenance,
        qualifies=qualifies,
    )
    rows = [
        item
        for doc in docs
        if (item := _to_historical_data_from_mongo(doc, adjustment_mode=adjustment_mode)) is not None
    ]
    rows.sort(key=lambda item: item.time)
    return (rows, docs) if include_provenance else rows


def _time_to_date(value: Any) -> Optional[date]:
    iso_value = _coerce_iso_date(value)
    if not iso_value:
        return None
    try:
        return date.fromisoformat(iso_value)
    except ValueError:
        return None


def _to_historical_data_from_payload(
    doc: dict[str, Any], *, adjustment_mode: str = "raw"
) -> Optional[EquityHistoricalData]:
    try:
        doc = normalize_price_record(doc)
    except (TypeError, ValueError):
        return None
    time_value = _time_to_date(doc.get("time"))
    open_value = _coerce_optional_float(doc.get("open"))
    high_value = _coerce_optional_float(doc.get("high"))
    low_value = _coerce_optional_float(doc.get("low"))
    close_value = _coerce_optional_float(doc.get("close"))
    adj_close_value = _pick_optional_float(doc.get("adjusted_close"), doc.get("adj_close"), doc.get("adjClose"))

    if not time_value or None in {open_value, high_value, low_value, close_value}:
        return None

    adjusted_open, adjusted_high, adjusted_low, adjusted_close_resolved, factor, applied = (
        _apply_adjustment_mode_to_ohlc(
            open_value=open_value,
            high_value=high_value,
            low_value=low_value,
            close_value=close_value,
            adjusted_close=adj_close_value,
            adjustment_mode=adjustment_mode if doc["price_unit"] != "index_points" else "raw",
        )
    )

    row = EquityHistoricalData(
        symbol=str(doc.get("symbol") or "").upper(),
        price_unit=doc["price_unit"],
        price_source=doc.get("price_source"),
        time=time_value,
        open=adjusted_open,
        high=adjusted_high,
        low=adjusted_low,
        close=adjusted_close_resolved,
        volume=doc.get("volume"),
        value=_coerce_optional_float(doc.get("value")),
        raw_close=close_value,
        adjusted_close=adj_close_value,
        adjustment_factor=factor,
        adjustment_mode=str(adjustment_mode or "raw").strip().lower() or "raw",
        adjustment_applied=applied,
    )
    if row.volume is not None and not (row.price_source or "").strip():
        stored_source = doc.get("source")
        if isinstance(stored_source, str):
            row._retained_volume_source = stored_source.strip() or None
    return row


def _parse_share_ratio_parts(ratio_text: str | None) -> tuple[float, float] | None:
    if not ratio_text:
        return None

    raw = str(ratio_text).strip().replace("-", ":").replace("/", ":")
    match = re.match(r"^(\d+(?:\.\d+)?)\s*:\s*(\d+(?:\.\d+)?)$", raw)
    if not match:
        return None

    left = float(match.group(1))
    right = float(match.group(2))
    if not math.isfinite(left) or not math.isfinite(right) or left <= 0 or right < 0:
        return None

    return left, right


def _ratio_factor_for_action(
    *,
    action_category: str | None,
    action_subtype: str | None,
    share_ratio: str | None,
    percent_ratio: float | None = None,
) -> Optional[float]:
    category = str(action_category or "").strip().lower()
    subtype = str(action_subtype or "").strip().lower()
    ratio_parts = _parse_share_ratio_parts(share_ratio)

    if category == "split" and ratio_parts is not None:
        new_shares, old_shares = ratio_parts
        if new_shares > 0 and old_shares >= 0:
            return old_shares / new_shares

    if subtype in {"stock_dividend", "rights_issue"}:
        if ratio_parts is not None:
            existing_shares, new_shares = ratio_parts
            total_shares = existing_shares + new_shares
            if existing_shares > 0 and total_shares > 0:
                return existing_shares / total_shares

        if percent_ratio is not None and math.isfinite(percent_ratio) and percent_ratio > 0:
            pct = percent_ratio / 100 if percent_ratio > 1 else percent_ratio
            if pct > 0:
                return 1 / (1 + pct)

    return None


def _cash_dividend_factor(
    cash_amount_per_share: float | None, reference_close: float | None
) -> Optional[float]:
    if cash_amount_per_share in (None, 0) or reference_close in (None, 0):
        return None

    cash = float(cash_amount_per_share)
    close = float(reference_close)
    if (
        not math.isfinite(cash)
        or not math.isfinite(close)
        or close <= 0
        or cash <= 0
        or cash >= close
    ):
        return None

    return (close - cash) / close


async def _load_corporate_actions_for_adjustment(
    db: AsyncSession,
    symbol: str,
    start_date: date,
    end_date: date,
) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []

    dividend_rows = (
        (
            await db.execute(
                select(Dividend)
                .where(
                    Dividend.symbol == symbol,
                    Dividend.exercise_date >= start_date,
                    Dividend.exercise_date <= end_date,
                )
                .order_by(Dividend.exercise_date.asc())
            )
        )
        .scalars()
        .all()
    )
    for row in dividend_rows:
        effective_date = row.exercise_date or row.record_date or row.payment_date
        if not effective_date:
            continue
        issue_method = str(row.issue_method or "").strip().lower()
        raw_payload = row.raw_data if isinstance(row.raw_data, dict) else {}
        share_ratio = raw_payload.get("ratio") or raw_payload.get("dividend_ratio")
        stock_dividend_ratio = _coerce_optional_float(
            raw_payload.get("stock_dividend") or row.dividend_rate
        )

        if issue_method == "cash" or row.dividend_value not in (None, 0):
            actions.append(
                {
                    "effective_date": effective_date,
                    "action_category": "dividend",
                    "action_subtype": "cash_dividend",
                    "cash_amount_per_share": _coerce_optional_float(row.dividend_value),
                    "share_ratio": None,
                    "percent_ratio": None,
                }
            )
        elif issue_method == "stock" or share_ratio or stock_dividend_ratio not in (None, 0):
            actions.append(
                {
                    "effective_date": effective_date,
                    "action_category": "dividend",
                    "action_subtype": "stock_dividend",
                    "cash_amount_per_share": None,
                    "share_ratio": str(share_ratio) if share_ratio not in (None, "") else None,
                    "percent_ratio": stock_dividend_ratio,
                }
            )

    event_rows = (
        (
            await db.execute(
                select(CompanyEvent)
                .where(CompanyEvent.symbol == symbol)
                .order_by(desc(CompanyEvent.event_date), desc(CompanyEvent.ex_date))
                .limit(400)
            )
        )
        .scalars()
        .all()
    )
    for row in event_rows:
        action_category, action_subtype = _normalize_company_action_category(
            row.event_type,
            None,
            row.description,
        )
        effective_date = row.ex_date or row.event_date or row.record_date or row.payment_date
        if not effective_date or effective_date < start_date or effective_date > end_date:
            continue
        if action_category not in {"dividend", "split", "issuance"}:
            continue

        raw_payload = row.raw_data if isinstance(row.raw_data, dict) else {}
        parsed_cash, parsed_ratio = _parse_company_action_value(
            str(row.value) if row.value is not None else None,
            row.description,
        )
        if "value_per_share" in raw_payload or "exercise_ratio" in raw_payload:
            parsed_cash = None

        actions.append(
            {
                "effective_date": effective_date,
                "action_category": action_category,
                "action_subtype": action_subtype,
                "cash_amount_per_share": parsed_cash,
                "share_ratio": parsed_ratio,
                "percent_ratio": _coerce_optional_float(
                    raw_payload.get("stock_dividend") or raw_payload.get("dividend_ratio")
                ),
            }
        )

    actions.sort(key=lambda item: item["effective_date"])
    deduped: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for action in actions:
        key = (
            action.get("effective_date"),
            action.get("action_category"),
            action.get("action_subtype"),
            action.get("cash_amount_per_share"),
            action.get("share_ratio"),
            action.get("percent_ratio"),
        )
        if key in seen:
            continue
        seen.add(key)
        deduped.append(action)

    return deduped


def _apply_corporate_action_adjustments(
    rows: List[EquityHistoricalData],
    actions: list[dict[str, Any]],
    adjustment_mode: str,
) -> List[EquityHistoricalData]:
    normalized_mode = str(adjustment_mode or "raw").strip().lower() or "raw"
    if normalized_mode != "adjusted" or not rows:
        return [
            row.model_copy(
                update={
                    "adjustment_mode": normalized_mode,
                    "raw_close": row.raw_close if row.raw_close is not None else row.close,
                }
            )
            for row in rows
        ]

    adjusted_rows = [row.model_copy() for row in rows]
    rows_by_date = sorted(adjusted_rows, key=lambda item: item.time)
    actions_sorted = sorted(actions, key=lambda item: item["effective_date"])
    action_index = len(actions_sorted) - 1
    cumulative_factor = 1.0

    for row in reversed(rows_by_date):
        row_date = (
            row.time if isinstance(row.time, date) else date.fromisoformat(str(row.time)[:10])
        )

        while action_index >= 0 and actions_sorted[action_index]["effective_date"] > row_date:
            action = actions_sorted[action_index]
            factor: Optional[float] = None

            if action.get("action_subtype") == "cash_dividend":
                reference_close = None
                for candidate in reversed(rows_by_date):
                    if candidate.time >= action["effective_date"]:
                        continue
                    candidate_close = _coerce_optional_float(
                        candidate.raw_close if candidate.raw_close is not None else candidate.close
                    )
                    if candidate_close is not None and math.isfinite(candidate_close) and candidate_close > 0:
                        reference_close = candidate_close
                        break
                factor = _cash_dividend_factor(action.get("cash_amount_per_share"), reference_close)
            else:
                factor = _ratio_factor_for_action(
                    action_category=action.get("action_category"),
                    action_subtype=action.get("action_subtype"),
                    share_ratio=action.get("share_ratio"),
                    percent_ratio=action.get("percent_ratio"),
                )

            if factor is not None and math.isfinite(factor) and factor > 0:
                cumulative_factor *= factor

            action_index -= 1

        raw_close = row.raw_close if row.raw_close is not None else row.close
        if row.adjustment_applied or cumulative_factor == 1:
            row.adjustment_mode = normalized_mode
            row.raw_close = raw_close
            continue

        row.open = float(row.open) * cumulative_factor
        row.high = float(row.high) * cumulative_factor
        row.low = float(row.low) * cumulative_factor
        row.close = float(raw_close) * cumulative_factor
        row.adjusted_close = row.close
        row.adjustment_factor = cumulative_factor
        row.adjustment_mode = normalized_mode
        row.adjustment_applied = True
        row.raw_close = raw_close

    return adjusted_rows


def _has_common_source_adjustment(
    rows: list[EquityHistoricalData], actions: list[dict[str, Any]],
) -> bool:
    source = rows[0].price_source
    return (
        bool(source)
        and all(row.adjustment_applied and row.price_source == source for row in rows)
        # Without an explicit common adjustment basis across a retained action,
        # per-row factors (including identity factors) cannot verify continuity.
        and not any(rows[0].time < item["effective_date"] <= rows[-1].time for item in actions)
    )


def _historical_adjustment_meta(
    rows: list[EquityHistoricalData], adjustment_mode: str, **extra: Any
) -> MetaData:
    normalized_mode = str(adjustment_mode or "raw").strip().lower() or "raw"
    requested_count = sum(row.price_unit != "index_points" for row in rows) if normalized_mode == "adjusted" else 0
    applied_count = (
        sum(1 for row in rows if row.adjustment_applied)
        if normalized_mode == "adjusted"
        else 0
    )
    coverage_pct = (
        round((applied_count / requested_count) * 100, 2) if requested_count else None
    )
    raw_count = requested_count - applied_count
    return MetaData(
        count=len(rows),
        adjustment_mode=normalized_mode,
        adjustment_requested_count=requested_count,
        adjustment_applied_count=applied_count,
        adjustment_coverage_pct=coverage_pct,
        adjustment_warning=(
            f"Adjusted mode contains {raw_count} raw row(s) "
            f"({applied_count}/{requested_count} adjusted)."
            if raw_count
            else None
        ),
        **extra,
    )


_HISTORICAL_SOURCE_RANK = {
    "mongo": 0,
    "cache": 1,
    "recent_cache": 2,
    "provider": 3,
    "db": 4,
}


def _usable_historical_ohlc(row: EquityHistoricalData) -> bool:
    return (
        all(math.isfinite(value) and value > 0 for value in (row.open, row.high, row.low, row.close))
        and row.low <= min(row.open, row.close)
        and row.high >= max(row.open, row.close)
    )


def _historical_volume_basis(row: EquityHistoricalData) -> tuple[Any, ...]:
    # An unused adjusted_close does not change the effective raw bar.
    raw_close = row.raw_close
    if raw_close is None and not row.adjustment_applied:
        raw_close = row.close
    return (
        row.symbol, row.time, row.price_unit,
        row.open, row.high, row.low, row.close,
        row.adjustment_mode, row.adjustment_applied, row.adjustment_factor, raw_close,
    )


def _preserve_same_bar_volume(
    winner: EquityHistoricalData, alternatives: list[tuple[str, EquityHistoricalData]],
) -> EquityHistoricalData:
    """Enrich a price winner using already-admitted rows and their actual reader names."""
    if winner.volume is not None or not winner.symbol.strip():
        return winner
    expected_unit = "index_points" if is_index_symbol(winner.symbol) else "VND"
    if winner.price_unit != expected_unit or not all(
        math.isfinite(price) for price in (winner.open, winner.high, winner.low, winner.close)
    ):
        return winner
    if winner.adjustment_applied and (winner.raw_close is None or winner.adjustment_factor is None):
        return winner

    basis = _historical_volume_basis(winner)
    best: tuple[int, str, str, int] | None = None
    for reader, donor in alternatives:
        if donor.volume is None or _historical_volume_basis(donor) != basis:
            continue
        resolution_source = (donor.volume_resolution_source or "").strip() or reader
        source = (
            (donor.volume_source or "").strip()
            or (donor.price_source or "").strip()
            or donor._retained_volume_source
            or resolution_source
        )
        # Resolve same-reader disagreements without depending on input order.
        rank = (
            _HISTORICAL_SOURCE_RANK.get(resolution_source, len(_HISTORICAL_SOURCE_RANK)),
            resolution_source,
            source,
            donor.volume,
        )
        if best is None or rank < best:
            best = rank
    if best is None:
        return winner

    _, resolution_source, source, volume = best
    return winner.model_copy(
        update={
            "volume": volume,
            "volume_source": source,
            "volume_resolution_source": resolution_source,
        }
    )


def _merge_historical_rows(
    source_rows: list[tuple[str, list[EquityHistoricalData]]],
    *,
    preserve_volume: bool = False,
) -> tuple[list[EquityHistoricalData], dict[str, int]]:
    selected: dict[date, tuple[tuple[Any, ...], str, EquityHistoricalData]] = {}
    # Coverage probes only need the price winners; collect donors for the final response.
    volume_donors: dict[date, list[tuple[str, EquityHistoricalData]]] = {}
    for source_name, rows in source_rows:
        source_rank = _HISTORICAL_SOURCE_RANK.get(source_name, len(_HISTORICAL_SOURCE_RANK))
        for row in rows:
            expected_unit = "index_points" if is_index_symbol(row.symbol) else "VND"
            if row.price_unit != expected_unit or not _usable_historical_ohlc(row):
                continue
            row_key = json.dumps(row.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
            candidate = (source_rank, row_key)
            existing = selected.get(row.time)
            if existing is None or candidate < existing[0]:
                selected[row.time] = (candidate, source_name, row)
                if existing is None:
                    continue
                _, donor_reader, donor = existing
            else:
                donor_reader, donor = source_name, row
            if preserve_volume and donor.volume is not None:
                volume_donors.setdefault(row.time, []).append((donor_reader, donor))
    source_counts: dict[str, int] = {}
    merged: list[EquityHistoricalData] = []
    for _, source_name, row in sorted(selected.values(), key=lambda item: item[2].time):
        source_counts[source_name] = source_counts.get(source_name, 0) + 1
        if row.volume is None and (alternatives := volume_donors.get(row.time)):
            row = _preserve_same_bar_volume(row, alternatives)
        merged.append(row)
    return merged, source_counts


def _historical_unit_exclusions(
    symbol: str,
    source_rows: list[tuple[str, list[EquityHistoricalData]]],
) -> list[EquityHistoricalData]:
    expected_unit = "index_points" if is_index_symbol(symbol) else "VND"
    # The recent Redis window is populated from StockPrice. Keep distinct
    # versions and independent provider/Mongo observations, not identical copies.
    sql_rejections = {
        (row.symbol, row.time): row
        for source, rows in source_rows if source in {"cache", "db"}
        for row in rows if row.price_unit != expected_unit
    }
    return [
        row for source, rows in source_rows for row in rows
        if row.price_unit != expected_unit
        and (source != "recent_cache" or row != sql_rejections.get((row.symbol, row.time)))
    ]


def _historical_session_coverage(
    rows: list[EquityHistoricalData], start_date: date, end_date: date, interval: str,
    warnings: list[str],
) -> dict[str, Any]:
    coverage: dict[str, Any] = dict.fromkeys((
        "calendar_verified", "expected_session_dates", "missing_session_count",
        "missing_leading_sessions", "missing_interior_sessions", "missing_trailing_sessions",
    ))
    coverage["completeness_status"] = "unknown"
    if interval.upper() != "1D" or start_date > end_date:
        return coverage

    holidays = OFFICIAL_MARKET_HOLIDAYS | {date.fromisoformat(value) for value in settings.market_holiday_dates}
    expected = [
        day for offset in range((end_date - start_date).days + 1)
        if is_market_business_day(day := start_date + timedelta(days=offset), holidays)
    ]
    returned = {row.time for row in rows}
    missing = [day for day in expected if day not in returned]
    covered = [day for day in expected if day in returned]
    leading = sum(day < covered[0] for day in missing) if covered else None
    trailing = sum(day > covered[-1] for day in missing) if covered else None
    interior = len(missing) - leading - trailing if leading is not None and trailing is not None else None
    verified = all(market_calendar_metadata(date(year, 1, 1))["verified"]
                   for year in range(start_date.year, end_date.year + 1))

    if missing:
        if interior:
            warnings.append("internal business-day gaps detected" + ("" if verified else "; exchange-calendar certainty is limited"))
        elif covered:
            warnings.append("requested-range boundary gaps detected" + ("" if verified else "; exchange-calendar certainty is limited"))
        else:
            warnings.append("No daily observations cover the requested session range")
    if not verified:
        warnings.append("business-day completeness excludes unconfigured exchange holidays")

    coverage.update(calendar_verified=verified, completeness_status="partial" if missing else "complete")
    if verified:
        coverage.update(
            expected_session_dates=expected, missing_session_count=len(missing),
            missing_leading_sessions=leading, missing_interior_sessions=interior,
            missing_trailing_sessions=trailing,
        )
    return coverage


def _historical_rows_cover_request(
    rows: list[EquityHistoricalData], start_date: date, end_date: date, interval: str
) -> bool:
    if (interval or "1D").upper() != "1D":
        return bool(rows)
    holidays = OFFICIAL_MARKET_HOLIDAYS | {date.fromisoformat(value) for value in settings.market_holiday_dates}
    returned_dates = {row.time for row in rows}
    return all(
        cursor in returned_dates
        for cursor in (start_date + timedelta(days=offset) for offset in range((end_date - start_date).days + 1))
        if is_market_business_day(cursor, holidays)
    )


def _historical_resolution_meta(
    rows: list[EquityHistoricalData],
    adjustment_mode: str,
    *,
    start_date: date,
    end_date: date,
    interval: str,
    source_counts: dict[str, int],
    mongo_docs: list[dict[str, Any]],
    warnings: list[str],
    excluded_candidate_dates: list[date] | None = None,
    source_adjusted: bool = False,
) -> HistoricalMetaData:
    normalized_interval = (interval or "1D").upper()
    freshness = rows[-1].time.isoformat() if rows else None
    primary_source = min(
        source_counts,
        key=lambda name: _HISTORICAL_SOURCE_RANK.get(name, 99),
        default=None,
    )
    coverage = _historical_session_coverage(rows, start_date, end_date, normalized_interval, warnings)
    excluded_candidates = [day for day in excluded_candidate_dates or () if start_date <= day <= end_date]
    if isinstance(mongo_docs, MongoReadRows):
        for doc in mongo_docs.metadata["candidates"]:
            payload = _mongo_historical_payload(doc)
            day = _time_to_date(payload["time"])
            if day is None or not start_date <= day <= end_date:
                continue
            # Unit admission is independent of whether this candidate has an OHLCV payload.
            evidence = {key: payload[key] for key in ("symbol", "price_unit", "priceUnit", "price_source", "asset_type") if key in payload}
            unit = normalize_price_record(evidence)["price_unit"]
            expected_unit = "index_points" if is_index_symbol(evidence.get("symbol", "")) else "VND"
            if unit != expected_unit:
                excluded_candidates.append(day)
    excluded_dates = set(excluded_candidates)
    returned_dates = {row.time for row in rows}
    sessions = coverage["expected_session_dates"]
    unresolved_dates = sorted((excluded_dates & set(sessions)) - returned_dates) if sessions is not None else None
    if excluded_candidates:
        warnings.append(
            f"Excluded {len(excluded_candidates)} row(s) with incompatible or unconfirmed price units; "
            "legacy provenance may be insufficient."
        )
    if unresolved_dates:
        warnings.append(f"{len(unresolved_dates)} date(s) have no admitted replacement after price-unit exclusion")
    selected_units = {row.price_unit for row in rows}
    unit_status = (
        "unconfirmed" if not selected_units and excluded_candidates
        else "not_applicable" if not selected_units or selected_units == {"index_points"}
        else "confirmed_vnd" if selected_units == {"VND"}
        else "mixed" if len(selected_units) > 1
        else "unconfirmed"
    )
    # Unscaled VND does not prove that a source series is unadjusted. A partial
    # adjustment or the read-side action reconstruction is not a certified basis.
    if not rows or selected_units == {"index_points"}:
        session_basis = "not_applicable"
    elif source_adjusted:
        session_basis = "adjusted"
    elif any(row.adjustment_applied for row in rows) and not all(row.adjustment_applied for row in rows):
        session_basis = "mixed"
        warnings.append("session price basis mixed: adjusted and unverified prices cannot form one series")
    else:
        session_basis = "unverified"
        warnings.append(
            "session price basis unverified: retained OHLC does not have a common source-adjusted basis"
        )
    metadata = _historical_adjustment_meta(
        rows,
        adjustment_mode,
        requested_start_date=start_date.isoformat(),
        requested_end_date=end_date.isoformat(),
        returned_start_date=rows[0].time.isoformat() if rows else None,
        returned_end_date=freshness,
        logical_day_count=len(rows),
        source_mode=("empty" if not source_counts else "merged" if len(source_counts) > 1 else primary_source),
        source_counts=source_counts,
        fallback_used=any(source not in {"mongo", "cache"} for source in source_counts),
        freshness_as_of=freshness,
        unit_status=unit_status,
        session_basis=session_basis,
        warnings=warnings,
    )
    return HistoricalMetaData(
        **metadata.model_dump(), **coverage,
        excluded_row_count=len(excluded_candidates),
        excluded_dates=sorted(excluded_dates),
        replaced_excluded_dates=sorted(excluded_dates & returned_dates),
        unresolved_excluded_dates=unresolved_dates,
        unresolved_session_count=len(unresolved_dates) if unresolved_dates is not None else None,
    )


async def _load_rolling_price_window(
    db: AsyncSession,
    symbol: str,
    *,
    trading_days: int = 252,
) -> List[EquityHistoricalData]:
    end_date = date.today()
    start_date = end_date - timedelta(days=max(380, trading_days + 30))

    rows = await _load_historical_from_db(db, symbol, start_date, end_date, "1D")
    rows = [row for row in rows if row.price_unit == "VND"]

    if len(rows) > trading_days:
        rows = rows[-trading_days:]

    return rows


async def _compute_rolling_high_low(
    db: AsyncSession,
    symbol: str,
    *,
    trading_days: int = 252,
) -> tuple[Optional[float], Optional[float]]:
    mongo_service = get_mongo_market_data_service()
    mongo_rows = await mongo_service.get_eod_prices(
        symbol,
        lookback_days=max(380, trading_days + 30),
        limit=max(trading_days + 30, 320),
    ) if mongo_service.enabled else []
    if mongo_rows:
        recent_rows = [normalize_price_record(row, symbol=symbol) for row in mongo_rows[-trading_days:]]
        recent_rows = [row for row in recent_rows if row["price_unit"] == "VND"]
        mongo_highs = [_coerce_optional_float(row.get("high")) for row in recent_rows]
        mongo_lows = [_coerce_optional_float(row.get("low")) for row in recent_rows]
        highs = [value for value in mongo_highs if value is not None]
        lows = [value for value in mongo_lows if value is not None]
        if highs or lows:
            return (max(highs) if highs else None, min(lows) if lows else None)

    rows = await _load_rolling_price_window(db, symbol, trading_days=trading_days)
    highs = [row.high for row in rows if row.high is not None]
    lows = [row.low for row in rows if row.low is not None]
    return (max(highs) if highs else None, min(lows) if lows else None)


async def _load_historical_from_recent_cache(
    symbol: str,
    start_date: date,
    end_date: date,
    interval: str,
    adjustment_mode: str = "raw",
) -> List[EquityHistoricalData]:
    if (interval or "1D").upper() != "1D":
        return []
    if (end_date - start_date).days > 90:
        return []

    cache_key = build_cache_key("vnibb", "price", "recent", symbol.upper())
    try:
        cached_rows = await redis_client.get_json(cache_key)
    except Exception:
        return []

    if not isinstance(cached_rows, list) or not cached_rows:
        return []

    rows: List[EquityHistoricalData] = []
    for row in cached_rows:
        if not isinstance(row, dict):
            continue
        item = _to_historical_data_from_payload(
            {
                "symbol": symbol.upper(),
                "interval": "1D",
                **row,
                "price_source": row.get("price_source") or (row["source"] if isinstance(row.get("source"), str) else None),
            },
            adjustment_mode=adjustment_mode,
        )
        if item is None:
            continue
        if start_date <= item.time <= end_date:
            rows.append(item)

    rows.sort(key=lambda item: item.time)
    return rows


async def _load_quote_from_price_cache(symbol: str) -> Optional[StockQuoteData]:
    latest_key = build_cache_key("vnibb", "price", "latest", symbol.upper())
    recent_key = build_cache_key("vnibb", "price", "recent", symbol.upper())

    try:
        latest_payload = await redis_client.get_json(latest_key)
        recent_rows = await redis_client.get_json(recent_key)
    except Exception:
        return None

    if not isinstance(latest_payload, dict):
        return None
    latest_payload = normalize_price_record(latest_payload, symbol=symbol)
    if latest_payload["price_unit"] == "unknown":
        return None

    latest_close = _coerce_optional_float(latest_payload.get("close"))
    if latest_close is None:
        return None

    normalized_recent = (
        [normalize_price_record(row, symbol=symbol) for row in recent_rows if isinstance(row, dict)]
        if isinstance(recent_rows, list)
        else []
    )
    normalized_recent.sort(key=lambda row: str(row.get("time") or ""))

    prev_close: Optional[float] = None
    latest_date = _time_to_date(latest_payload.get("time"))
    for row in reversed(normalized_recent):
        row_date = _time_to_date(row.get("time"))
        if row["price_unit"] != latest_payload["price_unit"] or not latest_date or not row_date or row_date >= latest_date:
            continue
        prev_close = _coerce_optional_float(row.get("close"))
        if prev_close is not None:
            break

    change = latest_close - prev_close if prev_close is not None else None
    change_pct = (
        ((change / prev_close) * 100)
        if change is not None and prev_close not in (None, 0)
        else None
    )

    updated_at = _coerce_meta_datetime(
        latest_payload.get("updated_at")
        or latest_payload.get("time")
        or latest_payload.get("$updatedAt")
    )

    return StockQuoteData(
        symbol=symbol.upper(),
        price_unit=latest_payload["price_unit"],
        price=latest_close,
        open=_coerce_optional_float(latest_payload.get("open")),
        high=_coerce_optional_float(latest_payload.get("high")),
        low=_coerce_optional_float(latest_payload.get("low")),
        prev_close=prev_close,
        change=change,
        change_pct=round(change_pct, 2) if change_pct is not None else None,
        volume=_coerce_optional_int(latest_payload.get("volume")),
        updated_at=updated_at,
        as_of=_coerce_meta_datetime(latest_payload.get("time") or latest_payload.get("tradeDate") or latest_payload.get("date")),
        upstream_source=_pick_optional_text(latest_payload.get("source"), latest_payload.get("price_source")),
    )




def _serialize_analysis_section(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, list):
        return [_serialize_analysis_section(item) for item in value]
    if isinstance(value, dict):
        return {key: _serialize_analysis_section(item) for key, item in value.items()}
    return value


# Eleven sequential sections share one SQL session. Reserve time for cancellation
# and response serialization before the client's existing 20-second deadline.
FUNDAMENTAL_SECTION_TIMEOUT_SECONDS = 1.25


async def _safe_fundamental_section(
    section_errors: dict[str, str],
    section: str,
    loader: Callable[[], Awaitable[Any]],
    default: Any,
) -> Any:
    deadline = asyncio.timeout(FUNDAMENTAL_SECTION_TIMEOUT_SECONDS)
    try:
        async with deadline:
            response = await loader()
        if getattr(response, "error", None):
            section_errors[section] = str(response.error)
        return _serialize_analysis_section(getattr(response, "data", response))
    except TimeoutError as exc:
        logger.warning("Fundamental analysis section timed out (section=%s): %s", section, exc)
        section_errors[section] = (
            "Section deadline exceeded" if deadline.expired() else "Dependency timed out"
        )
        return default
    except BaseException as exc:
        if _is_control_flow_exception(exc):
            raise
        logger.warning("Fundamental analysis section failed (section=%s): %s", section, exc)
        section_errors[section] = "Section unavailable"
        return default


async def _load_latest_fundamental_snapshot(symbol: str) -> dict[str, Any] | None:
    service = get_mongo_market_data_service()
    if not service.enabled:
        return None
    snapshots = await service.get_latest_fundamental_snapshots([symbol.upper()])
    # A retained document written under a superseded formula still holds
    # missing-capex-as-zero and nonnull-count numbers. Admission nulls those
    # fields here so no cached pre-v4 value is republished as current.
    return admit_fundamental_snapshot(snapshots.get(symbol.upper()))


def _build_fundamental_valuation_section(snapshot: dict[str, Any] | None) -> dict[str, Any] | None:
    if not snapshot or fundamental_valuation_unavailable_reason(snapshot):
        return None
    return {
        "intrinsic_value": snapshot.get("intrinsicValue"),
        "margin_of_safety": snapshot.get("marginOfSafety"),
        "valuation_method": snapshot.get("valuationMethod"),
        "valuation_verdict": snapshot.get("valuationVerdict"),
        "price": snapshot.get("price"),
        "market_cap": snapshot.get("marketCap"),
        "pe": snapshot.get("pe"),
        "pb": snapshot.get("pb"),
        "ps": snapshot.get("ps"),
        "ev_ebitda": snapshot.get("evEbitda"),
        "as_of": snapshot.get("snapshotDate"),
        "inputs": {"modelConfidence": "unassessed", **(snapshot.get("inputs") or {})},
        "source": snapshot.get("source") or "vnibb-fundamental-engine",
        "note": "Model-derived reference estimate, not investment advice.",
    }


_RETAINED_FCF_REASONS = {
    "positive": "Positive FCF",
    "zero": "FCF is zero",
    "negative": "Negative FCF",
    "not_positive": "FCF not positive",
    "unavailable": "FCF unavailable",
}
_RETAINED_DCF_BASE_REASON = "Retained DCF base coverage could not be confirmed as complete."


def _retained_analysis_block(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _retained_fiscal_year(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and 1900 <= value <= 2200 else None


def _retained_years(value: Any) -> list[int] | None:
    if isinstance(value, list) and all(_retained_fiscal_year(year) is not None for year in value):
        return value
    return None


def _retained_text(value: Any) -> str | None:
    return _pick_optional_text(value) if isinstance(value, str) else None


def _retained_financial_date(value: Any) -> str | None:
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str) and re.match(r"^\d{4}-\d{2}-\d{2}(?:$|[T ])", value):
        observation = _coerce_meta_datetime(value)
        if observation is not None:
            return value
    return None


def _retained_computed_at(value: Any) -> str | None:
    if isinstance(value, datetime):
        # PyMongo normally decodes BSON UTC timestamps as naive datetimes.
        return (value if value.tzinfo is not None else value.replace(tzinfo=UTC)).isoformat()
    if isinstance(value, str) and re.match(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}", value):
        computed = _coerce_meta_datetime(value)
        if computed is not None and computed.tzinfo is not None:
            return value
    return None


def _retained_cashflow_statements(inputs: dict[str, Any]) -> dict[int, list[dict[str, Any]]]:
    statements = _retained_analysis_block(inputs.get("unitLineage")).get("statements")
    by_year: dict[int, list[dict[str, Any]]] = {}
    if not isinstance(statements, list):
        return by_year
    for statement in statements:
        row = _retained_analysis_block(statement)
        source = _retained_analysis_block(row.get("source"))
        year = _retained_fiscal_year(row.get("period"))
        if (
            year is not None
            and source.get("dataset") == DATASET_CASH_FLOW
            and source.get("variant") == DATASET_CASH_FLOW + VARIANT_YEAR_SUFFIX
        ):
            by_year.setdefault(year, []).append(row)
    return by_year


def _retained_fcf_conflicts(statements: list[dict[str, Any]]) -> list[str]:
    def normalized(field: str) -> str:
        return field.strip().lower().replace(" ", "_")

    fields: set[str] = set()
    for statement in statements:
        conflicts = statement.get("conflictingFields")
        if isinstance(conflicts, list):
            fields.update(normalized(field) for field in conflicts if isinstance(field, str))
    return [
        component for component in ("operating_cash_flow", "capex")
        if any(normalized(alias) in fields for alias in _statement_admission.FIELD_ALIASES[component])
    ]


def _retained_fcf_amount(coverage: dict[str, Any], fiscal_year: int | None) -> float | None:
    # Ordinary v4 records persist only a positivity test. The DCF base is a
    # multi-year mean, not evidence of the latest year's signed FCF.
    amount = _retained_analysis_block(coverage.get("latestFcf"))
    value = amount.get("value")
    if (
        fiscal_year is not None
        and amount.get("status") == "admitted"
        and amount.get("unit") == "VND"
        and _retained_fiscal_year(amount.get("fiscalYear")) == fiscal_year
        and isinstance(value, (int, float))
        and not isinstance(value, bool)
        and (isinstance(value, int) or math.isfinite(value))
    ):
        return value
    return None


def _retained_fcf_observation(
    snapshot: dict[str, Any], coverage: dict[str, Any], fiscal_year: int | None, conflicts: list[str],
) -> dict[str, Any]:
    rejection = _retained_text(coverage.get("positiveReason"))
    excluded = coverage.get("excluded")
    latest_exclusion = next((
        row for row in excluded
        if isinstance(row, dict) and _retained_fiscal_year(row.get("year")) == fiscal_year
    ), None) if fiscal_year is not None and isinstance(excluded, list) else None
    latest_incomplete = bool(conflicts) or latest_exclusion is not None or fiscal_year in (
        _retained_years(coverage.get("incompleteWindowYears")) or []
    ) or (rejection or "").startswith("latest_year_incomplete:")
    if latest_exclusion is not None and not rejection:
        incomplete = latest_exclusion.get("incomplete")
        parts = [
            f"{part['component']}={part['reason']}"
            for part in incomplete
            if isinstance(part, dict) and _retained_text(part.get("component")) and _retained_text(part.get("reason"))
        ] if isinstance(incomplete, list) else []
        if parts:
            rejection = "latest_year_incomplete:" + ",".join(parts)
    if conflicts and not rejection:
        # Older v4 records could persist the conflict alongside a positivity claim.
        rejection = "latest_year_incomplete:" + ",".join(f"{field}=conflicting_observations" for field in conflicts)
    if rejection or latest_incomplete:
        return {
            "unavailable_reason": rejection or "The latest annual operating cash flow and capex were not both admitted.",
            "input_coverage": "incomplete" if latest_incomplete else None,
        }
    if fiscal_year is None:
        return {"unavailable_reason": "No fiscal year was recorded for the retained FCF test."}

    amount = _retained_fcf_amount(coverage, fiscal_year)
    positive = coverage.get("positive")
    stored_positive = snapshot.get("fcfPositive")
    if any(flag is not None and type(flag) is not bool for flag in (positive, stored_positive)):
        return {"unavailable_reason": "Invalid retained FCF positivity test."}
    flags = {flag for flag in (positive, stored_positive) if flag is not None}
    if len(flags) > 1 or (amount is not None and flags and (amount > 0) not in flags):
        return {"unavailable_reason": "Retained FCF evidence disagrees about positivity."}
    if amount is not None:
        return {
            "status": "positive" if amount > 0 else "negative" if amount < 0 else "zero",
            "evidence": "signed_amount", "amount": amount, "unit": "VND",
            "positive": amount > 0, "input_coverage": "complete",
        }
    if isinstance(positive, bool):
        # The engine only records this test after admitting both latest-year inputs.
        return {
            "status": "positive" if positive else "not_positive",
            "evidence": "positivity_only", "positive": positive, "input_coverage": "complete",
        }
    return {"unavailable_reason": "No admitted FCF amount or positivity test was recorded."}


def _build_retained_fcf(snapshot: dict[str, Any] | None, snapshot_error: str | None) -> dict[str, Any]:
    fcf: dict[str, Any] = dict.fromkeys((
        "amount", "unit", "positive", "evidence", "fiscal_year", "source", "source_financial_date",
        "basis", "input_coverage", "dcf_base_admitted_years", "dcf_base_required_rows", "unavailable_reason",
    ))
    fcf["status"] = "unavailable"
    if not snapshot:
        fcf["unavailable_reason"] = (
            f"Retained fundamental snapshot unavailable: {snapshot_error}." if snapshot_error
            else "No retained fundamental snapshot was available."
        )
    elif (
        type(schema_version := snapshot.get("schemaVersion")) is not int
        or schema_version != FUNDAMENTAL_SCHEMA_VERSION
    ):
        found = schema_version if type(schema_version) is int else "unknown"
        fcf["unavailable_reason"] = (
            f"Retained FCF schema {found} is unsupported (expected {FUNDAMENTAL_SCHEMA_VERSION}); "
            "recompute before publishing."
        )
    elif _retained_financial_date(snapshot.get("snapshotDate")) is None:
        fcf["unavailable_reason"] = "Retained FCF withheld: the snapshot date was not recorded or is invalid."
    else:
        inputs = _retained_analysis_block(snapshot.get("inputs"))
        coverage = _retained_analysis_block(_retained_analysis_block(inputs.get("derivedCoverage")).get("fcf"))
        withheld = inputs.get("derivedWithheldFields")
        if not coverage or (isinstance(withheld, list) and "fcfPositive" in withheld):
            fcf["unavailable_reason"] = "Retained snapshot lacks admitted FCF coverage."
        else:
            fiscal_year = _retained_fiscal_year(coverage.get("latestYear"))
            statements = _retained_cashflow_statements(inputs)
            latest = statements.get(fiscal_year, []) if fiscal_year is not None else []
            source = _retained_analysis_block(latest[0].get("source")) if len(latest) == 1 else {}
            conflicts = {year: _retained_fcf_conflicts(rows) for year, rows in statements.items()}
            latest_conflicts = conflicts.get(fiscal_year, []) if fiscal_year is not None else []
            observation = _retained_fcf_observation(snapshot, coverage, fiscal_year, latest_conflicts)
            # Before this marker existed, the engine could bridge rejected years with older rows.
            incomplete_years = _retained_years(coverage.get("incompleteWindowYears"))
            base_years = _retained_years(coverage.get("baseYears")) if incomplete_years is not None else None
            if base_years is not None:
                base_years = [
                    year for year in base_years
                    if year not in incomplete_years and not conflicts.get(year)
                    and not (year == fiscal_year and observation.get("input_coverage") == "incomplete")
                ]
            required = coverage.get("baseRows")
            fcf.update(
                fiscal_year=fiscal_year,
                source=_retained_text(source.get("source")) or _retained_text(source.get("provider")),
                # Receipt timestamps in unitLineage are not a financial source date.
                source_financial_date=_retained_financial_date(source.get("sourceDate")),
                basis="Annual operating cash flow − |capex|" if fiscal_year is not None else None,
                dcf_base_admitted_years=base_years,
                dcf_base_required_rows=required if type(required) is int and required > 0 else None,
                **observation,
            )
    fcf["reason"] = _RETAINED_FCF_REASONS[fcf["status"]]
    return fcf


def _project_snapshot_fcf(snapshot: dict[str, Any] | None, fcf: dict[str, Any]) -> dict[str, Any] | None:
    """Keep FCF and dependent DCF claims consistent in every response copy."""
    if not snapshot:
        return snapshot
    projected = {**snapshot, "fcfPositive": fcf["positive"]}
    inputs = _retained_analysis_block(snapshot.get("inputs"))
    coverage = _retained_analysis_block(inputs.get("derivedCoverage"))
    stored_fcf = _retained_analysis_block(coverage.get("fcf"))
    admitted_years = fcf["dcf_base_admitted_years"]
    base_amount = inputs.get("baseFcf")
    base_complete = (
        admitted_years is not None
        and len(set(admitted_years)) == len(admitted_years) == fcf["dcf_base_required_rows"]
        and fcf["fiscal_year"] in admitted_years
        and admitted_years == stored_fcf.get("baseYears")
        and stored_fcf.get("status") == "complete"
        and stored_fcf.get("incompleteWindowYears") == []
    )
    rejected_dcf = snapshot.get("valuationMethod") == "dcf" and (
        not base_complete or type(base_amount) not in (int, float) or not 0 < base_amount < math.inf
        or stored_fcf.get("baseFcf") != base_amount or isinstance(stored_fcf.get("baseFcf"), bool)
    )
    projected_inputs = dict(inputs)
    if (not base_complete or rejected_dcf) and "baseFcf" in inputs:
        projected_inputs["baseFcf"] = None
    if stored_fcf:
        published_fcf = {**stored_fcf, "positive": fcf["positive"], "positiveReason": fcf["unavailable_reason"]}
        if "latestFcf" in stored_fcf and fcf["evidence"] != "signed_amount":
            published_fcf["latestFcf"] = None
        if not base_complete or rejected_dcf:
            published_fcf["baseFcf"] = None
        if admitted_years != stored_fcf.get("baseYears") or (stored_fcf.get("status") == "complete" and not base_complete):
            published_fcf.update(
                status="partial" if admitted_years is not None else None,
                baseYears=admitted_years,
                reason=_RETAINED_DCF_BASE_REASON,
            )
        projected_inputs["derivedCoverage"] = {**coverage, "fcf": published_fcf}
    if rejected_dcf:
        projected.update(intrinsicValue=None, marginOfSafety=None, valuationMethod=None, valuationVerdict=None)
        if isinstance(computed := snapshot.get("computedFields"), list):
            projected["computedFields"] = [
                field for field in computed
                if field not in ("intrinsic_value", "margin_of_safety", "valuation_method", "valuation_verdict")
            ]
        projected_inputs["derivedUnavailableReason"] = _RETAINED_DCF_BASE_REASON
    if projected_inputs != inputs:
        projected["inputs"] = projected_inputs
    return projected


def _retained_cagr_window(snapshot: dict[str, Any], key: str, value: Any) -> list[int] | None:
    inputs = _retained_analysis_block(snapshot.get("inputs"))
    coverage = _retained_analysis_block(inputs.get("derivedCoverage"))
    cagr = _retained_analysis_block(_retained_analysis_block(coverage.get("cagr")).get(key))
    if value is None or cagr.get("published") != value or cagr.get("status") != "complete":
        return None
    if "windowStartYear" in cagr or "windowEndYear" in cagr:
        window = _retained_years([cagr.get("windowStartYear"), cagr.get("windowEndYear")])
    else:
        window = _retained_years([cagr.get("startYear"), cagr.get("endYear")])
    if window and cagr.get("windowComplete") is not False and window[1] - window[0] == CAGR_REQUIRED_SPAN_YEARS:
        return window
    return None


def _build_competitive_advantage_section(
    snapshot: dict[str, Any] | None, snapshot_error: str | None,
) -> dict[str, Any]:
    fcf = _build_retained_fcf(snapshot, snapshot_error)
    if not snapshot:
        return {"lineage": None, "fcf": fcf, "quality_metrics": {"fcf_positive": None}}
    moat = snapshot.get("moat")
    moat_score = snapshot.get("moatScore")
    moat_factors = _retained_analysis_block(snapshot.get("moatFactors"))
    reasons: list[str] = []
    roe = snapshot.get("roe")
    net_margin = snapshot.get("netMargin")
    revenue_cagr = snapshot.get("revenueCagr5y")
    profit_cagr = snapshot.get("profitCagr5y")
    dividend_years = snapshot.get("dividendYears")
    for label, value, suffix in (
        ("ROE", roe, "%"),
        ("Net margin", net_margin, "%"),
        ("5Y revenue CAGR", revenue_cagr, "%"),
        ("5Y profit CAGR", profit_cagr, "%"),
    ):
        if isinstance(value, (int, float)):
            reasons.append(f"{label} {float(value):.1f}{suffix}")
    if fcf["status"] != "unavailable":
        reasons.append(fcf["reason"])
    if isinstance(dividend_years, (int, float)):
        reasons.append(f"Dividend streak {int(dividend_years)}y")
    if isinstance(moat_score, (int, float)):
        reasons.append(f"Moat score {float(moat_score):.0f}/100")
    for label, key, suffix in (
        ("Gross margin stability", "gross_margin_stability", "/100"),
        ("Interest coverage", "interest_coverage", "x"),
        ("ROIC spread", "roic_spread", "pp"),
        ("Sector rank score", "sector_rank_score", "/100"),
    ):
        value = moat_factors.get(key)
        if isinstance(value, (int, float)):
            reasons.append(f"{label} {float(value):.1f}{suffix}")
    return {
        "moat": moat,
        "moat_score": moat_score,
        "moat_factors": moat_factors,
        "quality_metrics": {
            "roe": roe,
            "roa": snapshot.get("roa"),
            "net_margin": net_margin,
            "debt_to_equity": snapshot.get("debtToEquity"),
            "revenue_cagr_5y": revenue_cagr,
            "profit_cagr_5y": profit_cagr,
            "fcf_positive": fcf["positive"],
            "dividend_years": dividend_years,
        },
        "reasons": reasons,
        "fcf": fcf,
        "lineage": {
            "snapshot_date": _retained_financial_date(snapshot.get("snapshotDate")),
            "snapshot_computed_at": _retained_computed_at(snapshot.get("observedAt")),
            "snapshot_source": _retained_text(snapshot.get("source")),
            "schema_version": snapshot["schemaVersion"] if type(snapshot.get("schemaVersion")) is int else None,
            "moat_factor_years": _retained_years(moat_factors.get("periods_used")),
            "revenue_cagr_window": _retained_cagr_window(snapshot, "revenue", revenue_cagr),
            "profit_cagr_window": _retained_cagr_window(snapshot, "profit", profit_cagr),
        },
        "as_of": snapshot.get("snapshotDate"),
        "note": "Moat is a rules-based VNIBB quality label derived from historical profitability and margin behavior.",
    }


def _coerce_optional_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _coerce_optional_int(value: Any) -> Optional[int]:
    if value is None:
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _pick_optional_int(*values: Any) -> Optional[int]:
    for value in values:
        parsed = _coerce_optional_int(value)
        if parsed is not None and parsed >= 0:
            return parsed
    return None


def _pick_optional_float(*values: Any) -> Optional[float]:
    for value in values:
        parsed = _coerce_optional_float(value)
        if parsed is not None:
            return parsed
    return None


def _pick_optional_text(*values: Any) -> Optional[str]:
    for value in values:
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return None


# #207: a legal form answers "what kind of entity", never "what industry".
# `LEGAL_FORM_PREFIXES` matches a whole normalized value ("JSC", "CTCP");
# `LEGAL_FORM_CORES` matches a token prefix ("Công ty TNHH ABC"), so
# "JSC financial services" and "Phân tích cổ phần" stay classifications.
LEGAL_FORM_PREFIXES = (
    "cong_ty_co_phan",
    "co_phan",
    "cong_ty_cp",
    "ctcp",
    "tong_cong_ty_co_phan",
    "cong_ty_trach_nhiem_huu_han",
    "cong_ty_tnhh",
    "tnhh",
    "cong_ty_hop_danh",
    "doanh_nghiep_tu_nhan",
    "cong_ty_lien_doanh",
    "joint_stock_company",
    "jsc",
    "llc",
    "limited_liability_company",
    "corporation",
    "joint_stock_corporation",
)


LEGAL_FORM_CORES = (
    ("cong", "ty"),
    ("cong", "ty", "co", "phan"),
    ("cong", "ty", "cp"),
    ("cong", "ty", "tnhh"),
    ("cong", "ty", "trach", "nhiem", "huu", "han"),
    ("cong", "ty", "hop", "danh"),
    ("doanh", "nghiep", "tu", "nhan"),
    ("joint", "stock", "company"),
    ("joint", "stock", "corporation"),
    ("limited", "liability", "company"),
)


def _is_legal_form_label(value: Any) -> bool:
    """A legal form, not a classification that merely mentions one (#207).

    Matches a whole normalized value or one that starts with a legal-form core
    ("Công ty TNHH ABC", "CTCP FPT", "JSC company"). "JSC financial services"
    and "Phân tích cổ phần" stay classifications.
    """
    key = _normalize_financial_metric_key(value)
    if key in LEGAL_FORM_PREFIXES:
        return True
    tokens = tuple(key.split("_"))
    return any(tokens[: len(core)] == core for core in LEGAL_FORM_CORES)


def _pick_taxonomy_text(*values: Any) -> str | None:
    """First value that is a classification rather than a legal form (#207)."""
    return _pick_optional_text(*(v for v in values if not _is_legal_form_label(v)))


def _pick_sector_text(industry: Any, *values: Any) -> str | None:
    """First sourced sector-level candidate; empty when none is sourced (#207).

    Only values that came from a sector-level field qualify. A stored or provider
    sector equal to the industry is the exact legacy `sector = industry` signature,
    so it is not a broader classification and is dropped. Nothing is inferred from
    a keyword/manual-symbol grouping: that is a market grouping, not a taxonomy
    level with a traceable source.

    ponytail: an equal `icb_name2`/`icb_name3` pair is indistinguishable from the
    legacy copy without per-field provenance; upgrade when the provider records it.
    """
    industry_text = str(industry or "").strip().casefold()
    return _pick_taxonomy_text(
        *(
            value
            for value in values
            if not (industry_text and str(value or "").strip().casefold() == industry_text)
        )
    )


def _normalize_share_count(value: Any) -> Optional[float]:
    numeric = _coerce_optional_float(value)
    return numeric if numeric is not None and math.isfinite(numeric) and numeric > 0 else None


def _pick_optional_share_count(*values: Any) -> Optional[float]:
    for value in values:
        normalized = _normalize_share_count(value)
        if normalized is not None:
            return normalized
    return None






def _serialize_meta_datetime(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time()).isoformat()

    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"

    for parser in (
        lambda raw: datetime.fromisoformat(raw),
        lambda raw: datetime.strptime(raw, "%Y-%m-%d %H:%M:%S"),
        lambda raw: datetime.strptime(raw, "%Y-%m-%d"),
    ):
        try:
            return parser(text).isoformat()
        except ValueError:
            continue

    return None


def _coerce_meta_datetime(value: Any) -> Optional[datetime]:
    serialized = _serialize_meta_datetime(value)
    if not serialized:
        return None
    try:
        return datetime.fromisoformat(serialized)
    except ValueError:
        return None


def _provider_timeout_budget(reserve_seconds: int = 5) -> float:
    vnstock_timeout = max(1, int(getattr(settings, "vnstock_timeout", 30) or 30))
    request_timeout = int(getattr(settings, "api_request_timeout_seconds", 0) or 0)
    if request_timeout <= 0:
        return float(vnstock_timeout)

    reserve = reserve_seconds if request_timeout > reserve_seconds + 1 else 1
    return float(max(1, min(vnstock_timeout, request_timeout - reserve)))


def _snapshot_observation_date(snapshot_row: ScreenerSnapshot) -> date:
    return getattr(snapshot_row, "trade_date", None) or snapshot_row.snapshot_date



def _build_quote_from_screener_snapshot(
    snapshot_row: ScreenerSnapshot,
    latest_row: Optional[StockPrice] = None,
    previous_row: Optional[StockPrice] = None,
    *, observation_clock: bool = False,
) -> Optional[StockQuoteData]:
    if snapshot_row.price is None:
        return None
    snapshot = screener_price_record(snapshot_row)
    if snapshot["price_unit"] == "unknown":
        return None
    price = snapshot["price"]
    latest = persisted_price_record(latest_row) if latest_row else {}
    previous = persisted_price_record(previous_row) if previous_row else {}

    snapshot_metrics = (
        snapshot_row.extended_metrics if isinstance(snapshot_row.extended_metrics, dict) else {}
    )
    observation_date = _snapshot_observation_date(snapshot_row)
    trade_date = getattr(snapshot_row, "trade_date", None)
    snapshot_change_pct = _pick_optional_float(
        snapshot_metrics.get("change_1d"),
        snapshot_metrics.get("price_change_1d_pct"),
        snapshot_metrics.get("change_pct"),
    )

    snapshot_prev_close = None
    snapshot_change = None
    if snapshot_change_pct not in (None, -100):
        snapshot_prev_close = price / (1 + (snapshot_change_pct / 100))
        snapshot_change = price - snapshot_prev_close

    snapshot_updated_at = (
        _coerce_meta_datetime(snapshot_metrics.get("updated_at"))
        or getattr(snapshot_row, "created_at", None)
        or datetime.combine(snapshot_row.snapshot_date, datetime.min.time())
    )
    if observation_clock:
        snapshot_updated_at = datetime.combine(
            observation_date, datetime.min.time(), tzinfo=ZoneInfo("Asia/Ho_Chi_Minh")
        )
    latest_row_is_current = bool(
        latest_row and latest.get("price_unit") == snapshot["price_unit"]
        and latest_row.time is not None and latest_row.time == observation_date
    )

    prior_session = observation_date - timedelta(days=1)
    while prior_session.weekday() >= 5:
        prior_session -= timedelta(days=1)
    settled_prev_close = next(
        (
            record.get("close")
            for row, record in ((latest_row, latest), (previous_row, previous))
            if row is not None
            and row.time == prior_session
            and record.get("price_unit") == snapshot["price_unit"]
        ),
        None,
    )
    prev_close = settled_prev_close if settled_prev_close is not None else snapshot_prev_close
    if prev_close is not None:
        snapshot_change = price - prev_close
        snapshot_change_pct = (snapshot_change / prev_close) * 100 if prev_close else None

    # OHLC belongs only to the snapshot's observed trading session.
    return StockQuoteData(
        symbol=str(snapshot_row.symbol or "").upper(),
        price=price,
        price_unit=snapshot["price_unit"],
        open=(
            latest.get("open")
            if latest_row_is_current
            else None
        ),
        high=(
            latest.get("high")
            if latest_row_is_current
            else None
        ),
        low=(
            latest.get("low") if latest_row_is_current else None
        ),
        prev_close=prev_close,
        change=snapshot_change,
        change_pct=round(snapshot_change_pct, 2) if snapshot_change_pct is not None else None,
        volume=int(snapshot_row.volume) if snapshot_row.volume is not None else None,
        updated_at=snapshot_updated_at,
        as_of=datetime.combine(trade_date, datetime.min.time(), tzinfo=ZoneInfo("Asia/Ho_Chi_Minh"))
        if trade_date else None,
        upstream_source=_pick_optional_text(snapshot.get("source"), snapshot.get("price_source")),
    )


async def _load_latest_screener_snapshot_quote(
    db: AsyncSession,
    symbol: str,
) -> Optional[StockQuoteData]:
    snapshot_stmt = (
        select(ScreenerSnapshot)
        .where(ScreenerSnapshot.symbol == symbol)
        .order_by(
            func.coalesce(ScreenerSnapshot.trade_date, ScreenerSnapshot.snapshot_date).desc(),
            ScreenerSnapshot.snapshot_date.desc(), ScreenerSnapshot.created_at.desc(),
        )
        .limit(1)
    )
    snapshot_row = (await db.execute(snapshot_stmt)).scalar_one_or_none()
    if not snapshot_row:
        return None

    # Fetch the two most recent settled rows so we have both the latest OHLC and the
    # prior close for a non-null PREV CLOSE after market hours (RC-3).
    recent_rows = (
        (
            await db.execute(
                select(StockPrice)
                .where(StockPrice.symbol == symbol)
                .order_by(StockPrice.time.desc())
                .limit(2)
            )
        )
        .scalars()
        .all()
    )
    latest_row = recent_rows[0] if recent_rows else None
    previous_row = recent_rows[1] if len(recent_rows) >= 2 else None
    return _build_quote_from_screener_snapshot(snapshot_row, latest_row, previous_row)


def _quote_effective_timestamp(quote: Optional[StockQuoteData]) -> Optional[datetime]:
    if quote is None:
        return None
    return _coerce_meta_datetime(getattr(quote, "updated_at", None))


def _should_prefer_screener_quote(
    primary_quote: Optional[StockQuoteData],
    screener_quote: Optional[StockQuoteData],
) -> bool:
    if screener_quote is None:
        return False
    if primary_quote is None or primary_quote.price is None or primary_quote.price_unit == "unknown":
        return True

    primary_timestamp = _quote_effective_timestamp(primary_quote)
    screener_timestamp = _quote_effective_timestamp(screener_quote)
    if screener_timestamp is None:
        return False
    if primary_timestamp is None:
        return True

    if primary_timestamp.date() < screener_timestamp.date():
        return True

    if (
        getattr(primary_quote, "change_pct", None) is None
        and getattr(screener_quote, "change_pct", None) is not None
    ):
        return True

    if (
        getattr(primary_quote, "prev_close", None) is None
        and getattr(screener_quote, "prev_close", None) is not None
    ):
        return True

    return screener_timestamp > primary_timestamp


async def _load_shareholders_fallback(
    db: AsyncSession,
    symbol: str,
    limit: int = 20,
) -> List[ShareholderData]:
    rows = (
        (
            await db.execute(
                select(Shareholder)
                .where(Shareholder.symbol == symbol)
                .order_by(
                    Shareholder.as_of_date.desc(),
                    Shareholder.updated_at.desc(),
                    Shareholder.ownership_pct.desc(),
                    Shareholder.shares_held.desc(),
                    Shareholder.name.asc(),
                )
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )

    return [
        ShareholderData(
            symbol=row.symbol,
            shareholder_name=row.name,
            shares_owned=row.shares_held,
            ownership_pct=None,
            ownership_unit=None,
            ownership_unit_status="unverified",
            ownership_source="sql",
            raw_data={"ownership_pct": row.ownership_pct},
            shareholder_type=row.shareholder_type,
        )
        for row in rows
    ]


def _normalize_ratio_period(
    period_value: Any,
    *,
    fiscal_year: Any = None,
    fiscal_quarter: Any = None,
    period_type: Any = None,
) -> Optional[str]:
    text = str(period_value or "").strip().upper()
    year = _coerce_optional_float(fiscal_year)
    quarter = _coerce_optional_float(fiscal_quarter)
    year_int = int(year) if year is not None else None
    quarter_int = int(quarter) if quarter is not None else None
    normalized_period_type = str(period_type or "").strip().lower()
    prefers_quarter = normalized_period_type == "quarter" or quarter_int is not None

    if year_int is not None and not (1900 <= year_int <= 2100):
        year_int = None
    if quarter_int is not None and not (1 <= quarter_int <= 4):
        quarter_int = None

    if text:
        if re.match(r"^\d{4}$", text):
            year_from_text = int(text)
            if prefers_quarter and quarter_int is not None:
                return f"Q{quarter_int}-{year_from_text}"
            return text
        q_year = re.match(r"^Q([1-4])-(20\d{2})$", text)
        if q_year:
            return text
        year_q = re.match(r"^(20\d{2})-Q([1-4])$", text)
        if year_q:
            return f"Q{year_q.group(2)}-{year_q.group(1)}"

        year_match = re.search(r"(20\d{2})", text)
        quarter_match = re.search(r"Q([1-4])", text)
        if year_match and quarter_match:
            return f"Q{quarter_match.group(1)}-{year_match.group(1)}"

        alt_quarter = re.match(r"^([1-4])[\/_-](20\d{2})$", text)
        if alt_quarter:
            return f"Q{alt_quarter.group(1)}-{alt_quarter.group(2)}"

        if text.isdigit():
            numeric = int(text)
            if 1900 <= numeric <= 2100:
                if prefers_quarter and quarter_int is not None:
                    return f"Q{quarter_int}-{numeric}"
                return str(numeric)
            if 1 <= numeric <= 4 and year_int is not None:
                return f"Q{numeric}-{year_int}"

    if year_int is None:
        return None

    if prefers_quarter and quarter_int is not None:
        return f"Q{quarter_int}-{year_int}"

    return str(year_int)


def _ratio_period_sort_key(period_value: Any) -> int:
    period_text = str(period_value or "").upper()
    year_match = re.search(r"(20\d{2})", period_text)
    year = int(year_match.group(1)) if year_match else 0
    quarter_match = re.search(r"Q([1-4])", period_text)
    quarter = int(quarter_match.group(1)) if quarter_match else 0
    return year * 10 + quarter


def _dedupe_ratio_rows(rows: List[FinancialRatioData]) -> List[FinancialRatioData]:
    seen: dict[str, FinancialRatioData] = {}
    for row in rows:
        period_text = str(row.period or "").strip()
        if not period_text or period_text in seen:
            continue
        seen[period_text] = row

    return sorted(
        seen.values(),
        key=lambda item: _ratio_period_sort_key(item.period),
    )


def _filter_ratio_rows_for_period(
    rows: List[FinancialRatioData],
    requested_period: str,
) -> List[FinancialRatioData]:
    period_upper = str(requested_period or "year").strip().upper()
    if period_upper in {"YEAR", "FY"}:
        return [row for row in rows if "Q" not in str(row.period or "").upper()]

    if period_upper in {"QUARTER", "Q"}:
        return [row for row in rows if "Q" in str(row.period or "").upper()]

    if period_upper in {"Q1", "Q2", "Q3", "Q4"}:
        return [row for row in rows if period_upper in str(row.period or "").upper()]

    if period_upper == "TTM":
        # Only rows the source itself reports as TTM. The removed helper summed EPS/DPS
        # over four quarters and inherited stale values for every other ratio, which
        # fabricated a period no provider supplied (issues #101/#106).
        return [row for row in rows if "TTM" in str(row.period or "").upper()]

    return rows


def _ratio_metric_count(item: FinancialRatioData) -> int:
    return sum(
        1
        for value in item.model_dump(mode="json", exclude={"symbol", "period"}).values()
        if value is not None
    )


def _merge_ratio_rows(
    preferred: FinancialRatioData,
    fallback: FinancialRatioData,
) -> FinancialRatioData:
    from vnibb.core.ratio_units import ADMITTED_RATIO_FIELDS

    payload = fallback.model_dump(mode="json")
    preferred_payload = preferred.model_dump(mode="json")
    for key, value in preferred_payload.items():
        if key not in {"ratio_units", "provider_evidence"} and value is not None:
            payload[key] = value
    units = {**fallback.ratio_units, **preferred.ratio_units}
    for metric in ADMITTED_RATIO_FIELDS:
        if metric in preferred.ratio_units:
            payload[metric] = preferred_payload[metric]
        elif preferred_payload[metric] is not None:
            units[metric] = "unknown"
    payload["ratio_units"] = units
    payload["provider_evidence"] = fallback.provider_evidence + preferred.provider_evidence
    return FinancialRatioData.model_validate(payload)


def _merge_ratio_row_collections(
    preferred_rows: List[FinancialRatioData],
    fallback_rows: List[FinancialRatioData],
) -> List[FinancialRatioData]:
    merged: dict[str, FinancialRatioData] = {}

    for row in fallback_rows:
        period_value = (
            _normalize_ratio_period(
                row.period,
                fiscal_year=getattr(row, "fiscal_year", None),
                fiscal_quarter=getattr(row, "fiscal_quarter", None),
                period_type=getattr(row, "period_type", None),
            )
            or str(row.period or "").strip()
        )
        if not period_value:
            continue
        merged[period_value] = row.model_copy(update={"period": period_value})

    for row in preferred_rows:
        period_value = (
            _normalize_ratio_period(
                row.period,
                fiscal_year=getattr(row, "fiscal_year", None),
                fiscal_quarter=getattr(row, "fiscal_quarter", None),
                period_type=getattr(row, "period_type", None),
            )
            or str(row.period or "").strip()
        )
        if not period_value:
            continue
        normalized_row = row.model_copy(update={"period": period_value})
        existing = merged.get(period_value)
        merged[period_value] = (
            _merge_ratio_rows(normalized_row, existing) if existing is not None else normalized_row
        )

    return sorted(merged.values(), key=lambda item: _ratio_period_sort_key(item.period))


def _coerce_iso_date(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()

    raw = str(value).strip()
    if not raw:
        return None

    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue

    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        return None


async def _resolve_profile_market_cap(
    db: AsyncSession,
    symbol: str,
    profile_record: Optional[dict[str, Any]] = None,
    profile_source: str = "postgres:company_profile",
    incoming_record: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    profile_record = profile_record or {}
    share_evidence = resolve_screener_shares(profile_record, source=profile_source)
    shares_record = profile_record if share_evidence["status"] != "conflict" else {}
    today = datetime.now(ZoneInfo("Asia/Ho_Chi_Minh")).date()
    price_row = (
        await db.execute(
            select(StockPrice)
            .where(
                StockPrice.symbol == symbol, StockPrice.interval == "1D",
                StockPrice.time <= today,
            )
            .order_by(StockPrice.time.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    price_record = persisted_price_record(price_row) if price_row is not None else {}
    if price_record and not price_record.get("price_source"):
        price_record["price_source"] = price_record.get("source")
    snapshot = (
        await db.execute(
            select(ScreenerSnapshot)
            .where(
                ScreenerSnapshot.symbol == symbol, ScreenerSnapshot.snapshot_date <= today,
                (ScreenerSnapshot.trade_date.is_(None) | (ScreenerSnapshot.trade_date <= today)),
            )
            .order_by(ScreenerSnapshot.snapshot_date.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    profile_cap = resolve_market_cap(
        profile_record, source=profile_source,
        price_record=price_record, shares_record=shares_record,
    )
    if incoming_record is not None:
        incoming_shares = resolve_screener_shares(incoming_record, source="vnstock:profile")
        incoming_cap = resolve_market_cap(
            incoming_record, source="vnstock:profile", price_record=price_record,
            shares_record=incoming_record if incoming_shares["status"] != "conflict" else {},
        )
        profile_cap = reconcile_market_caps(profile_cap, incoming_cap)
    return reconcile_market_caps(
        profile_cap,
        resolve_market_cap(snapshot, source="postgres:screener_snapshot")
        if snapshot is not None else resolve_market_cap({}, source="postgres:screener_snapshot"),
    )


async def _get_outstanding_shares(db: AsyncSession, symbol: str) -> Optional[float]:
    company_row = (
        await db.execute(
            select(Company.outstanding_shares, Company.listed_shares, Company.raw_data).where(
                Company.symbol == symbol
            )
        )
    ).first()
    if not company_row:
        return None

    raw_payload = company_row[2] if isinstance(company_row[2], dict) else {}
    return _pick_optional_share_count(
        company_row[0],
        raw_payload.get("outstanding_shares"),
        raw_payload.get("issue_share"),
        raw_payload.get("financial_ratio_issue_share"),
    )


async def _get_latest_price(db: AsyncSession, symbol: str) -> Optional[float]:
    latest_row = (
        await db.execute(
            select(StockPrice)
            .where(StockPrice.symbol == symbol)
            .order_by(StockPrice.time.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    latest = persisted_price_record(latest_row) if latest_row else {}
    if latest.get("price_unit") == "VND" and latest.get("close") not in (None, 0):
        return float(latest["close"])
    snapshot_row = (
        await db.execute(
            select(ScreenerSnapshot)
            .where(ScreenerSnapshot.symbol == symbol, ScreenerSnapshot.price.is_not(None))
            .order_by(ScreenerSnapshot.snapshot_date.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    snapshot = screener_price_record(snapshot_row) if snapshot_row else {}
    return _coerce_optional_float(snapshot.get("price")) if snapshot.get("price_unit") == "VND" else None


async def _get_latest_financial_row(
    db: AsyncSession,
    symbol: str,
    model: Any,
    period: str,
) -> Any | None:
    result = await db.execute(
        select(model)
        .where(model.symbol == symbol, model.period_type == period)
        .order_by(desc(model.fiscal_year), desc(model.fiscal_quarter))
        .limit(1)
    )
    return result.scalar_one_or_none()


async def _get_latest_statement_period_key(
    db: AsyncSession,
    symbol: str,
    period: str,
) -> int:
    latest_key = 0
    for model in (IncomeStatement, BalanceSheet, CashFlow):
        row = await _get_latest_financial_row(db, symbol, model, period)
        if not row:
            continue
        year = int(getattr(row, "fiscal_year", 0) or 0)
        quarter = int(getattr(row, "fiscal_quarter", 0) or 0)
        latest_key = max(latest_key, year * 10 + quarter)
    return latest_key


def _latest_ratio_period_key(rows: list[FinancialRatioData]) -> int:
    latest_key = 0
    for row in rows:
        latest_key = max(latest_key, _ratio_period_sort_key(str(row.period or "")))
    return latest_key


def _to_ratio_data(row: FinancialRatio) -> FinancialRatioData:
    period_value = (
        _normalize_ratio_period(
            row.period,
            fiscal_year=row.fiscal_year,
            fiscal_quarter=row.fiscal_quarter,
            period_type=getattr(row, "period_type", None),
        )
        or ""
    )

    raw_payload = getattr(row, "raw_data", None)
    raw_data = raw_payload if isinstance(raw_payload, dict) else {}
    ratio_units = dict(raw_data.get("ratio_units") or {})

    ev_sales = _coerce_optional_float(getattr(row, "ev_sales", None))
    if ev_sales is None:
        ev_sales = _coerce_optional_float(raw_data.get("ev_sales"))
    if ev_sales is None:
        ev_sales = _coerce_optional_float(raw_data.get("evToSales"))
    if ev_sales is None:
        ev_sales = _coerce_optional_float(raw_data.get("evSales"))
    if ev_sales is None:
        ev_sales = _coerce_optional_float(raw_data.get("enterpriseValueToSales"))

    gross_margin_value = _pick_optional_float(row.gross_margin, raw_data.get("gross_margin"))

    result = FinancialRatioData(
        symbol=row.symbol,
        period=period_value,
        pe=_pick_optional_float(row.pe_ratio, raw_data.get("pe"), raw_data.get("priceToEarning")),
        pb=_pick_optional_float(row.pb_ratio, raw_data.get("pb"), raw_data.get("priceToBook")),
        ps=_pick_optional_float(row.ps_ratio, raw_data.get("ps"), raw_data.get("priceToSales")),
        ev_ebitda=_pick_optional_float(row.ev_ebitda, raw_data.get("ev_ebitda")),
        ev_sales=ev_sales,
        ebitda=_pick_optional_float(raw_data.get("ebitda"), raw_data.get("ebitdaTtm")),
        roe=_pick_optional_float(row.roe, raw_data.get("roe")),
        roa=_pick_optional_float(row.roa, raw_data.get("roa")),
        roic=_pick_optional_float(getattr(row, "roic", None), raw_data.get("roic")),
        eps=_pick_optional_float(row.eps, raw_data.get("eps"), raw_data.get("earningPerShare")),
        bvps=_pick_optional_float(
            row.bvps, raw_data.get("bvps"), raw_data.get("bookValuePerShare")
        ),
        debt_equity=_pick_optional_float(
            row.debt_to_equity,
            raw_data.get("debt_equity"),
            raw_data.get("de"),
        ),
        debt_assets=_pick_optional_float(row.debt_to_assets, raw_data.get("debt_assets")),
        current_ratio=_pick_optional_float(row.current_ratio, raw_data.get("current_ratio")),
        quick_ratio=_pick_optional_float(row.quick_ratio, raw_data.get("quick_ratio")),
        cash_ratio=_pick_optional_float(row.cash_ratio, raw_data.get("cash_ratio")),
        gross_margin=gross_margin_value,
        net_margin=_pick_optional_float(row.net_margin, raw_data.get("net_margin")),
        operating_margin=_pick_optional_float(
            row.operating_margin,
            raw_data.get("operating_margin"),
            raw_data.get("operatingMargin"),
        ),
        interest_coverage=_pick_optional_float(
            row.interest_coverage,
            raw_data.get("interest_coverage"),
        ),
        debt_service_coverage=_pick_optional_float(raw_data.get("debt_service_coverage")),
        ocf_debt=_pick_optional_float(raw_data.get("ocf_debt"), raw_data.get("ocf_to_debt")),
        fcf_yield=_pick_optional_float(raw_data.get("fcf_yield")),
        ocf_sales=_pick_optional_float(raw_data.get("ocf_sales")),
        revenue_growth=_pick_optional_float(
            row.revenue_growth,
            raw_data.get("revenue_growth"),
            raw_data.get("revenueGrowth"),
        ),
        earnings_growth=_pick_optional_float(
            row.earnings_growth,
            raw_data.get("earnings_growth"),
            raw_data.get("earningsGrowth"),
        ),
        dps=_pick_optional_float(
            getattr(row, "dps", None),
            raw_data.get("dps"),
            raw_data.get("dividends_per_share"),
            raw_data.get("dividendPerShare"),
        ),
        asset_turnover=getattr(
            row, "asset_turnover", _coerce_optional_float(raw_data.get("asset_turnover"))
        ),
        inventory_turnover=getattr(
            row,
            "inventory_turnover",
            _coerce_optional_float(raw_data.get("inventory_turnover")),
        ),
        receivables_turnover=getattr(
            row,
            "receivables_turnover",
            _coerce_optional_float(raw_data.get("receivables_turnover")),
        ),
        equity_multiplier=getattr(
            row,
            "equity_multiplier",
            _coerce_optional_float(raw_data.get("equity_multiplier")),
        ),
        dividend_yield=_pick_optional_float(getattr(row, "dividend_yield", None), raw_data.get("dividend_yield")),
        payout_ratio=getattr(
            row,
            "payout_ratio",
            _coerce_optional_float(raw_data.get("payout_ratio")),
        ),
        peg_ratio=getattr(row, "peg_ratio", _coerce_optional_float(raw_data.get("peg_ratio"))),
    )
    result.ratio_units = ratio_units
    result.provider_evidence = raw_data.get("provider_evidence") or []
    # One admission site for both percent and fraction fields; see
    # `admit_ratio_units` for why repeated passes cannot double-convert.
    return admit_ratio_units(result)


def _ratio_has_metric_value(item: FinancialRatioData) -> bool:
    metric_values = (
        item.pe,
        item.pb,
        item.ps,
        item.ev_ebitda,
        item.ev_sales,
        item.ebitda,
        item.roe,
        item.roa,
        item.roic,
        item.eps,
        item.bvps,
        item.debt_equity,
        item.debt_assets,
        item.equity_multiplier,
        item.current_ratio,
        item.quick_ratio,
        item.cash_ratio,
        item.asset_turnover,
        item.inventory_turnover,
        item.receivables_turnover,
        item.gross_margin,
        item.net_margin,
        item.operating_margin,
        item.interest_coverage,
        item.debt_service_coverage,
        item.ocf_debt,
        item.fcf_yield,
        item.ocf_sales,
        item.dividend_yield,
        item.payout_ratio,
        item.peg_ratio,
    )
    return any(value is not None for value in metric_values)


def _extract_year_quarter(period_value: str) -> tuple[Optional[int], Optional[int]]:
    period_text = (
        str(normalize_statement_period(period_value) or period_value or "").strip().upper()
    )
    if not period_text:
        return None, None

    year_match = re.search(r"(20\d{2})", period_text)
    year = int(year_match.group(1)) if year_match else None

    quarter_match = re.search(r"Q([1-4])", period_text)
    quarter = int(quarter_match.group(1)) if quarter_match else None
    if quarter is None:
        alt_quarter_match = re.match(r"([1-4])[/_-](20\d{2})", period_text)
        if alt_quarter_match:
            quarter = int(alt_quarter_match.group(1))
            year = int(alt_quarter_match.group(2))

    return year, quarter





async def _enrich_income_eps_from_ratios(
    symbol: str,
    period: str,
    rows: List[FinancialStatementData],
    db: AsyncSession,
) -> List[FinancialStatementData]:
    if not rows:
        return rows

    if not any(row.eps is None for row in rows):
        return rows

    period_upper = (period or "").upper()
    if period_upper not in {"YEAR", "FY", "QUARTER", "Q", "Q1", "Q2", "Q3", "Q4"}:
        return rows
    normalized_period = "year" if period_upper in {"YEAR", "FY"} else "quarter"

    from vnibb.services.vietcap_financials import decode_vietcap_financial_record

    db_rows = []

    try:
        stmt = (
            select(FinancialRatio)
            .where(
                FinancialRatio.symbol == symbol,
                FinancialRatio.period_type == normalized_period,
            )
            .order_by(desc(FinancialRatio.fiscal_year), desc(FinancialRatio.fiscal_quarter))
        )
        db_rows = (await db.execute(stmt)).scalars().all()
    except Exception as db_error:
        logger.warning("EPS enrichment ratio DB lookup failed for %s: %s", symbol, db_error)

    for ratio in db_rows:
        raw = ratio.raw_data if isinstance(ratio.raw_data, dict) else {}
        if ratio.source != "vietcap" or raw.get("source") != "vietcap" or raw.get("dataset") != "finance.ratio" or raw.get("symbol") != symbol:
            continue
        decoded = decode_vietcap_financial_record(raw)
        basis = decoded["fiscalBasis"]
        value = decoded["values"].get("eps")
        if (value is None or ratio.eps != value or basis.get("reason")
                or basis.get("periodType") != normalized_period
                or ratio.fiscal_year != basis.get("year")
                or ratio.fiscal_quarter != basis.get("quarter")
                or normalize_statement_period(ratio.period) != basis.get("period")):
            continue
        for row in rows:
            if (row.eps is not None or row.unavailable_reason
                    or row.unit_metadata.get("eps", {}).get("unavailable_reason")
                    or row.symbol.upper() != symbol or row.statement_type != "income"
                    or normalize_statement_period(row.period) != basis.get("period")
                    or row.fiscal_year not in (None, basis.get("year"))
                    or row.fiscal_quarter not in (None, basis.get("quarter"))
                    or str(row.consolidation_basis).lower() != basis.get("consolidation")
                    or (normalized_period == "quarter" and
                        (row.flow_basis not in {"single_quarter", "cumulative_ytd"}
                         or row.flow_basis != basis.get("quarterBasis")))):
                continue
            evidence = {**decoded["fieldEvidence"]["eps"], "source": ratio.source,
                        "dataset": raw["dataset"], "recordKey": raw.get("recordKey")}
            candidate = row.model_copy(deep=True)
            candidate.eps = value
            candidate.unit_metadata["eps"] = evidence
            candidate = admit_statement_rows([candidate], period)[0]
            if candidate.eps is not None:
                row.eps = candidate.eps
                row.unit_metadata["eps"] = candidate.unit_metadata["eps"]
    return rows


def _build_placeholder_ratio_rows_from_support(
    symbol: str,
    *support_groups: List[FinancialStatementData],
) -> List[FinancialRatioData]:
    periods = {
        _normalize_ratio_period(statement_row.period)
        for support_group in support_groups
        for statement_row in support_group
    }
    return [
        FinancialRatioData(symbol=symbol, period=period_value)
        for period_value in sorted(filter(None, periods), key=_ratio_period_sort_key)
    ]


async def _load_ratio_statement_support(
    *,
    db: AsyncSession,
    symbol: str,
    period: str,
    limit: int,
) -> dict[str, List[FinancialStatementData]]:
    support: dict[str, List[FinancialStatementData]] = {
        StatementType.INCOME.value: [],
        StatementType.BALANCE.value: [],
        StatementType.CASHFLOW.value: [],
    }

    for statement_type in (
        StatementType.INCOME.value,
        StatementType.BALANCE.value,
        StatementType.CASHFLOW.value,
    ):
        provider_rows: List[FinancialStatementData] = []
        try:
            provider_rows = await get_financials_with_ttm(
                symbol=symbol,
                statement_type=statement_type,
                period=period,
                limit=limit,
            )
        except Exception as exc:
            logger.warning(
                "Ratio support statement fetch failed for %s (%s/%s): %s",
                symbol,
                statement_type,
                period,
                exc,
            )

        fallback_rows = await _load_financial_statement_fallback(
            db=db,
            symbol=symbol,
            statement_type=statement_type,
            period=period,
            limit=limit,
        )
        merged_rows = (
            _merge_financial_statement_rows(provider_rows, fallback_rows)
            if provider_rows
            else fallback_rows
        )
        merged_rows = _enrich_financial_statement_rows(merged_rows)
        if statement_type == StatementType.INCOME.value:
            merged_rows = await _cross_fill_income_statement_rows(
                db=db,
                symbol=symbol,
                period=period,
                limit=limit,
                rows=merged_rows,
            )
        support[statement_type] = merged_rows

    return support


async def _enrich_missing_ratio_metrics(
    symbol: str,
    period: str,
    rows: List[FinancialRatioData],
    db: AsyncSession,
    income_support_rows: List[FinancialStatementData] | None = None,
    balance_support_rows: List[FinancialStatementData] | None = None,
    cashflow_support_rows: List[FinancialStatementData] | None = None,
) -> List[FinancialRatioData]:
    if not rows:
        return rows

    normalized_period = "year" if period in {"year", "FY"} else "quarter"
    is_bank_like = await _is_bank_like_symbol(db, symbol)

    support_groups = []
    for statement_type, supplied in (
        ("income", income_support_rows), ("balance", balance_support_rows), ("cashflow", cashflow_support_rows),
    ):
        retained = await _load_financial_statement_fallback(
            db=db, symbol=symbol, statement_type=statement_type, period=normalized_period, limit=80,
        )
        if supplied:
            primary_sources = {_financial_statement_identity(item): item.source for item in supplied}
            retained = [item for item in retained if _financial_statement_identity(item) not in primary_sources
                        or primary_sources[_financial_statement_identity(item)] == item.source]
        candidates = admit_statement_rows(_merge_financial_statement_rows(supplied, retained) if supplied else retained, normalized_period)
        admitted = []
        rejected = []
        for statement in candidates:
            year, quarter = _extract_year_quarter(statement.period)
            fiscal_conflict = (statement.fiscal_year not in (None, year)
                               or statement.fiscal_quarter not in (None, quarter)
                               or (normalized_period == "quarter") != (quarter is not None))
            if (fiscal_conflict or statement.symbol != symbol or statement.unavailable_reason or statement.value_unit != "VND"
                or statement.currency != "VND" or not statement.source or statement.consolidation_basis is None
                or (statement_type != "balance" and statement.flow_basis != ("single_quarter" if normalized_period == "quarter" else "annual"))):
                rejected.append({"period": statement.period, "source": statement.source,
                                 "unavailable_reason": statement.unavailable_reason or "unverified_statement_basis"})
                continue
            statement = statement.model_copy(deep=True)
            for metric in FinancialStatementData.model_fields:
                if _field_metric_rejected(statement, metric):
                    setattr(statement, metric, None)
                    for alias in _FINANCIAL_METRIC_ALIASES.get(metric, ()):
                        setattr(statement, alias, None)
            admitted.append(statement)
        support_groups.append(admitted)
        if rejected:
            for ratio in rows:
                ratio.provider_evidence.extend(item for item in rejected if _extract_year_quarter(item["period"]) == _extract_year_quarter(ratio.period or ""))
        for ratio in rows:
            if any(getattr(ratio, metric) is None for metric in ("pe", "pb", "ps", "ev_sales", "eps", "bvps", "dps", "dividend_yield")):
                reason = {"period": ratio.period, "unavailable_reason": "missing_period_matched_valuation_basis"}
                if reason not in ratio.provider_evidence:
                    ratio.provider_evidence.append(reason)
    income_support_rows, balance_support_rows, cashflow_support_rows = support_groups
    compatible_basis = {}
    conflicted_periods = set()
    for group in support_groups:
        for statement in group:
            key = _extract_year_quarter(statement.period)
            basis = (statement.source, statement.consolidation_basis)
            if key in compatible_basis and compatible_basis[key] != basis:
                conflicted_periods.add(key)
            compatible_basis[key] = basis
    for group in support_groups:
        group[:] = [statement for statement in group if _extract_year_quarter(statement.period) not in conflicted_periods]
    for ratio in rows:
        if _extract_year_quarter(ratio.period or "") in conflicted_periods:
            ratio.provider_evidence.append({"period": ratio.period, "unavailable_reason": "incompatible_statement_basis"})

    existing_periods = {
        str(item.period or "").upper() for item in rows if str(item.period or "").strip()
    }

    def _serialize_ratio_period(year: int | None, quarter: int | None) -> str | None:
        if year is None:
            return None
        normalized_year = int(year)
        normalized_quarter = int(quarter or 0)
        if normalized_period == "quarter":
            if normalized_quarter not in {1, 2, 3, 4}:
                return None
            return f"{normalized_year}-Q{normalized_quarter}"
        return str(normalized_year)

    def _support_period(statement_row: FinancialStatementData) -> str | None:
        year, quarter = _extract_year_quarter(statement_row.period or "")
        return _serialize_ratio_period(year, quarter)

    derived_periods = set()
    derived_periods.update(
        filter(
            None, (_support_period(statement_row) for statement_row in income_support_rows or [])
        )
    )
    derived_periods.update(
        filter(
            None, (_support_period(statement_row) for statement_row in balance_support_rows or [])
        )
    )
    derived_periods.update(
        filter(
            None, (_support_period(statement_row) for statement_row in cashflow_support_rows or [])
        )
    )

    missing_periods = [
        period_value
        for period_value in derived_periods
        if period_value and period_value.upper() not in existing_periods
    ]
    if missing_periods:
        rows.extend(
            FinancialRatioData(symbol=symbol, period=period_value)
            for period_value in sorted(missing_periods, key=_ratio_period_sort_key)
        )
        existing_periods.update(period_value.upper() for period_value in missing_periods)

    def _merge_metric_maps(
        base: dict[str, float | None],
        supplement: dict[str, float | None],
    ) -> dict[str, float | None]:
        merged_metrics = dict(base)
        for metric_key, metric_value in supplement.items():
            if merged_metrics.get(metric_key) is None and metric_value is not None:
                merged_metrics[metric_key] = metric_value
        return merged_metrics

    def admitted_raw_metric(statement: FinancialStatementData, metric: str, *aliases: str, unit: str = "VND") -> float | None:
        from vnibb.services.financial_service import _monetary_evidence_admitted
        if not _monetary_evidence_admitted(statement.unit_metadata.get(metric), unit):
            return None
        return _lookup_financial_metric(statement.raw_data or {}, metric, *aliases)

    income_lookup: dict[tuple[int, int], dict[str, float | None]] = {}
    for statement_row in income_support_rows or []:
        year, quarter = _extract_year_quarter(statement_row.period or "")
        serialized_period = _serialize_ratio_period(year, quarter)
        if serialized_period is None or year is None:
            continue
        key = (int(year), int(quarter or 0))
        support_metrics = {
            "revenue": _coerce_optional_float(statement_row.revenue),
            "operating_income": _coerce_optional_float(statement_row.operating_income),
            "net_income": _coerce_optional_float(statement_row.net_income),
            "cost_of_revenue": _coerce_optional_float(statement_row.cost_of_revenue),
            "gross_profit": _coerce_optional_float(statement_row.gross_profit),
            "eps": _coerce_optional_float(statement_row.eps),
            "interest_expense": admitted_interest_expense(statement_row),
            "ebitda": _coerce_optional_float(statement_row.ebitda),
            "tax_expense": _coerce_optional_float(statement_row.tax_expense),
            "raw_data": statement_row.raw_data or {},
            "net_interest_income": admitted_raw_metric(statement_row, "net_interest_income"),
            "provision_for_credit_losses": admitted_raw_metric(statement_row, "provision_for_credit_losses", "credit_loss_provision"),
        }
        income_lookup[key] = (
            _merge_metric_maps(income_lookup[key], support_metrics)
            if key in income_lookup
            else support_metrics
        )

    prev_income_values: dict[tuple[int, int], tuple[float | None, float | None, float | None]] = {}
    for key in list(income_lookup.keys()):
        year, quarter = key
        prev_key = (year - 1, quarter if normalized_period == "quarter" else 0)
        prev = income_lookup.get(prev_key)
        if compatible_basis.get((year, quarter or None)) != compatible_basis.get((year - 1, quarter or None)):
            prev = None
        prev_income_values[key] = (
            None if prev is None else _coerce_optional_float(prev.get("revenue")),
            None if prev is None else _coerce_optional_float(prev.get("net_income")),
            None if prev is None else _coerce_optional_float(prev.get("eps")),
        )

    balance_lookup: dict[tuple[int, int], dict[str, float | None]] = {}
    for statement_row in balance_support_rows or []:
        year, quarter = _extract_year_quarter(statement_row.period or "")
        serialized_period = _serialize_ratio_period(year, quarter)
        if serialized_period is None or year is None:
            continue
        key = (int(year), int(quarter or 0))
        support_metrics = {
            "total_assets": _coerce_optional_float(statement_row.total_assets),
            "current_assets": _coerce_optional_float(statement_row.current_assets),
            "cash_and_equivalents": _pick_optional_float(
                _coerce_optional_float(statement_row.cash_and_equivalents),
                _coerce_optional_float(statement_row.cash),
            ),
            "total_liabilities": _coerce_optional_float(statement_row.total_liabilities),
            "current_liabilities": _coerce_optional_float(statement_row.current_liabilities),
            "total_equity": _pick_optional_float(
                _coerce_optional_float(statement_row.total_equity),
                _coerce_optional_float(statement_row.equity),
            ),
            "book_value_per_share": admitted_raw_metric(statement_row, "book_value_per_share", unit="VND/share"),
            "inventory": _coerce_optional_float(statement_row.inventory),
            "accounts_receivable": _coerce_optional_float(statement_row.accounts_receivable),
            "customer_deposits": _coerce_optional_float(statement_row.customer_deposits),
            "current_account_deposits": admitted_raw_metric(statement_row, "current_account_deposits", "current_accounts", "demand_deposits", "non_term_deposits", "casa"),
            "gross_loans": admitted_raw_metric(statement_row, "gross_loans", "loans_and_advances_to_customers"),
            "loan_loss_reserve": admitted_raw_metric(statement_row, "loan_loss_reserve", "provision_for_loan_losses"),
            "placements_with_banks": admitted_raw_metric(statement_row, "placements_with_banks", "placements_at_other_credit_institutions"),
            "investment_securities_total": admitted_raw_metric(statement_row, "investment_securities_total", "investment_securities"),
            "short_term_debt": _coerce_optional_float(statement_row.short_term_debt),
            "long_term_debt": _coerce_optional_float(statement_row.long_term_debt),
        }
        balance_lookup[key] = (
            _merge_metric_maps(balance_lookup[key], support_metrics)
            if key in balance_lookup
            else support_metrics
        )

    prev_balance_values: dict[tuple[int, int], dict[str, float | None]] = {}
    for key in list(balance_lookup.keys()):
        year, quarter = key
        prev_key = (year - 1, quarter if normalized_period == "quarter" else 0)
        prev_balance_values[key] = balance_lookup.get(prev_key) or {}
        if compatible_basis.get((year, quarter or None)) != compatible_basis.get((year - 1, quarter or None)):
            prev_balance_values[key] = {}

    cashflow_lookup: dict[tuple[int, int], dict[str, float | None]] = {}
    for statement_row in cashflow_support_rows or []:
        year, quarter = _extract_year_quarter(statement_row.period or "")
        serialized_period = _serialize_ratio_period(year, quarter)
        if serialized_period is None or year is None:
            continue
        key = (int(year), int(quarter or 0))
        support_metrics = {
            "operating_cash_flow": _coerce_optional_float(statement_row.operating_cash_flow),
            "free_cash_flow": _coerce_optional_float(statement_row.free_cash_flow),
            "capital_expenditure": _pick_optional_float(
                _coerce_optional_float(statement_row.capital_expenditure),
                _coerce_optional_float(statement_row.capex),
            ),
            "dividends_paid": _coerce_optional_float(statement_row.dividends_paid),
            "debt_repayment": _coerce_optional_float(statement_row.debt_repayment),
            "depreciation": _coerce_optional_float(statement_row.depreciation),
        }
        cashflow_lookup[key] = (
            _merge_metric_maps(cashflow_lookup[key], support_metrics)
            if key in cashflow_lookup
            else support_metrics
        )

    for item in rows:
        year, quarter = _extract_year_quarter(item.period or "")
        if year is None:
            continue
        key = (year, quarter or 0)
        income = income_lookup.get(key)
        balance = balance_lookup.get(key)
        cashflow = cashflow_lookup.get(key)

        balance_prev = prev_balance_values.get(key) or {}

        revenue = None if income is None else _coerce_optional_float(income.get("revenue"))
        operating_income = (
            None if income is None else _coerce_optional_float(income.get("operating_income"))
        )
        net_income = None if income is None else _coerce_optional_float(income.get("net_income"))
        cost_of_revenue = (
            None if income is None else _coerce_optional_float(income.get("cost_of_revenue"))
        )
        interest_expense = (
            None if income is None else _coerce_optional_float(income.get("interest_expense"))
        )
        item.interest_coverage = (
            operating_income / abs(interest_expense)
            if operating_income is not None and interest_expense not in (None, 0) else None
        )
        net_interest_income = (
            None if income is None else _coerce_optional_float(income.get("net_interest_income"))
        )
        provision_for_credit_losses = (
            None
            if income is None
            else _coerce_optional_float(income.get("provision_for_credit_losses"))
        )
        ebitda_reported = None if income is None else _coerce_optional_float(income.get("ebitda"))
        tax_expense = None if income is None else _coerce_optional_float(income.get("tax_expense"))

        total_assets = (
            None if balance is None else _coerce_optional_float(balance.get("total_assets"))
        )
        current_assets = (
            None if balance is None else _coerce_optional_float(balance.get("current_assets"))
        )
        cash_and_equivalents = (
            None if balance is None else _coerce_optional_float(balance.get("cash_and_equivalents"))
        )
        total_liabilities = (
            None if balance is None else _coerce_optional_float(balance.get("total_liabilities"))
        )
        current_liabilities = (
            None if balance is None else _coerce_optional_float(balance.get("current_liabilities"))
        )
        total_equity = (
            None if balance is None else _coerce_optional_float(balance.get("total_equity"))
        )
        book_value_per_share = (
            None if balance is None else _coerce_optional_float(balance.get("book_value_per_share"))
        )
        inventory = None if balance is None else _coerce_optional_float(balance.get("inventory"))
        receivables = (
            None if balance is None else _coerce_optional_float(balance.get("accounts_receivable"))
        )
        customer_deposits = (
            None if balance is None else _coerce_optional_float(balance.get("customer_deposits"))
        )
        current_account_deposits = (
            None
            if balance is None
            else _coerce_optional_float(balance.get("current_account_deposits"))
        )
        gross_loans = (
            None if balance is None else _coerce_optional_float(balance.get("gross_loans"))
        )
        loan_loss_reserve = (
            None if balance is None else _coerce_optional_float(balance.get("loan_loss_reserve"))
        )
        placements_with_banks = (
            None
            if balance is None
            else _coerce_optional_float(balance.get("placements_with_banks"))
        )
        investment_securities_total = (
            None
            if balance is None
            else _coerce_optional_float(balance.get("investment_securities_total"))
        )
        short_term_debt = (
            None if balance is None else _coerce_optional_float(balance.get("short_term_debt"))
        )
        long_term_debt = (
            None if balance is None else _coerce_optional_float(balance.get("long_term_debt"))
        )
        inventory_prev = (
            None if balance_prev is None else _coerce_optional_float(balance_prev.get("inventory"))
        )
        receivables_prev = (
            None
            if balance_prev is None
            else _coerce_optional_float(balance_prev.get("accounts_receivable"))
        )
        customer_deposits_prev = _coerce_optional_float(
            (prev_balance_values.get(key) or {}).get("customer_deposits")
        )
        current_account_deposits_prev = _coerce_optional_float(
            (prev_balance_values.get(key) or {}).get("current_account_deposits")
        )
        gross_loans_prev = _coerce_optional_float(
            (prev_balance_values.get(key) or {}).get("gross_loans")
        )
        placements_prev = _coerce_optional_float(
            (prev_balance_values.get(key) or {}).get("placements_with_banks")
        )
        investments_prev = _coerce_optional_float(
            (prev_balance_values.get(key) or {}).get("investment_securities_total")
        )

        operating_cash_flow = (
            None
            if cashflow is None
            else _coerce_optional_float(cashflow.get("operating_cash_flow"))
        )
        free_cash_flow = (
            None if cashflow is None else _coerce_optional_float(cashflow.get("free_cash_flow"))
        )
        capital_expenditure = (
            None
            if cashflow is None
            else _coerce_optional_float(cashflow.get("capital_expenditure"))
        )
        dividends_paid = (
            None if cashflow is None else _coerce_optional_float(cashflow.get("dividends_paid"))
        )
        debt_repayment = (
            None if cashflow is None else _coerce_optional_float(cashflow.get("debt_repayment"))
        )
        depreciation_cashflow = (
            None if cashflow is None else _coerce_optional_float(cashflow.get("depreciation"))
        )
        depreciation = depreciation_cashflow

        if (
            free_cash_flow is None
            and operating_cash_flow is not None
            and capital_expenditure is not None
        ):
            free_cash_flow = operating_cash_flow + capital_expenditure

        turnover_base = cost_of_revenue if cost_of_revenue not in (None, 0) else revenue

        if item.roe is None and net_income is not None and total_equity not in (None, 0):
            item.roe = (net_income / total_equity) * 100
            item.ratio_units["roe"] = "percent"
        if item.roa is None and net_income is not None and total_assets not in (None, 0):
            item.roa = (net_income / total_assets) * 100
            item.ratio_units["roa"] = "percent"
        if (
            not is_bank_like
            and item.roic is None
            and net_income is not None
            and total_equity not in (None, 0)
        ):
            invested_capital = total_equity + (long_term_debt or 0.0)
            if invested_capital not in (None, 0):
                item.roic = (net_income / invested_capital) * 100
                item.ratio_units["roic"] = "percent"
        if (
            item.current_ratio is None
            and current_assets not in (None, 0)
            and current_liabilities not in (None, 0)
        ):
            item.current_ratio = current_assets / current_liabilities
        if item.quick_ratio is None and current_liabilities not in (None, 0):
            quick_assets = current_assets
            if quick_assets is not None and inventory is not None:
                quick_assets = quick_assets - inventory
            if quick_assets not in (None, 0):
                item.quick_ratio = quick_assets / current_liabilities
        if (
            item.cash_ratio is None
            and cash_and_equivalents not in (None, 0)
            and current_liabilities not in (None, 0)
        ):
            item.cash_ratio = cash_and_equivalents / current_liabilities
        # Historical share counts and price adjustment bases are not retained here;
        # only source-reported valuations/per-share values can be served safely.
        if (
            item.operating_margin is None
            and revenue not in (None, 0)
            and operating_income is not None
        ):
            item.operating_margin = (operating_income / revenue) * 100
            item.ratio_units["operating_margin"] = "percent"
        if (
            item.gross_margin is None
            and revenue not in (None, 0)
            and not is_bank_like
        ):
            # Only reported gross profit is safe without an evidenced cost sign convention.
            # Banks/securities firms don't report gross_profit so we skip
            # them via the is_bank_like guard.
            gross_profit_value = (
                None if income is None else _coerce_optional_float(income.get("gross_profit"))
            )
            if gross_profit_value is not None:
                item.gross_margin = (gross_profit_value / revenue) * 100
                item.ratio_units["gross_margin"] = "percent"
        if (
            item.net_margin is None
            and revenue not in (None, 0)
            and net_income is not None
        ):
            item.net_margin = (net_income / revenue) * 100
            item.ratio_units["net_margin"] = "percent"
        if (
            item.asset_turnover is None
            and revenue not in (None, 0)
            and total_assets not in (None, 0)
        ):
            item.asset_turnover = revenue / total_assets
        if (
            item.inventory_turnover is None
            and turnover_base not in (None, 0)
            and inventory not in (None, 0)
        ):
            avg_inventory = (inventory + (inventory_prev or inventory)) / 2
            if avg_inventory not in (None, 0):
                item.inventory_turnover = turnover_base / avg_inventory
        if (
            item.receivables_turnover is None
            and revenue not in (None, 0)
            and receivables not in (None, 0)
        ):
            avg_receivables = (receivables + (receivables_prev or receivables)) / 2
            if avg_receivables not in (None, 0):
                item.receivables_turnover = revenue / avg_receivables
        if (
            item.debt_assets is None
            and total_liabilities not in (None, 0)
            and total_assets not in (None, 0)
        ):
            item.debt_assets = (total_liabilities / total_assets) * 100
            item.ratio_units["debt_assets"] = "percent"
        if (
            item.debt_equity is None
            and total_equity not in (None, 0)
        ):
            # Debt/Equity needs reported debt, not an inferred liability proxy.
            short_term_debt_value = (
                None if balance is None else _coerce_optional_float(balance.get("short_term_debt"))
            )
            long_term_debt_value = (
                None if balance is None else _coerce_optional_float(balance.get("long_term_debt"))
            )
            if short_term_debt_value is not None and long_term_debt_value is not None and not is_bank_like:
                item.debt_equity = (short_term_debt_value + long_term_debt_value) / total_equity
        if (
            item.equity_multiplier is None
            and total_assets not in (None, 0)
            and total_equity not in (None, 0)
        ):
            item.equity_multiplier = total_assets / total_equity
        if is_bank_like and total_assets not in (None, 0) and total_equity not in (None, 0):
            item.equity_to_assets = (total_equity / total_assets) * 100

        earning_assets = None
        if is_bank_like:
            current_earning_assets = sum(
                value or 0.0
                for value in (gross_loans, placements_with_banks, investment_securities_total)
                if value is not None
            )
            prev_earning_assets_raw = [gross_loans_prev, placements_prev, investments_prev]
            prev_earning_assets = sum(
                value or 0.0 for value in prev_earning_assets_raw if value is not None
            )
            if current_earning_assets > 0 and prev_earning_assets > 0:
                earning_assets = (current_earning_assets + prev_earning_assets) / 2
            elif current_earning_assets > 0:
                earning_assets = current_earning_assets

        if is_bank_like and gross_loans not in (None, 0) and customer_deposits not in (None, 0):
            item.loan_to_deposit = gross_loans / customer_deposits
        if (
            is_bank_like
            and current_account_deposits not in (None, 0)
            and customer_deposits not in (None, 0)
        ):
            item.casa_ratio = (current_account_deposits / customer_deposits) * 100
        if (
            is_bank_like
            and customer_deposits not in (None, 0)
            and customer_deposits_prev not in (None, 0)
        ):
            item.deposit_growth = (
                (customer_deposits - customer_deposits_prev) / customer_deposits_prev
            ) * 100
        if is_bank_like and revenue not in (None, 0) and earning_assets not in (None, 0):
            item.asset_yield = (revenue / earning_assets) * 100
        if (
            is_bank_like
            and net_interest_income not in (None, 0)
            and earning_assets not in (None, 0)
        ):
            item.nim = (net_interest_income / earning_assets) * 100
        average_gross_loans = None
        if gross_loans not in (None, 0) and gross_loans_prev not in (None, 0):
            average_gross_loans = (gross_loans + gross_loans_prev) / 2
        elif gross_loans not in (None, 0):
            average_gross_loans = gross_loans
        if (
            is_bank_like
            and provision_for_credit_losses not in (None, 0)
            and average_gross_loans not in (None, 0)
        ):
            item.credit_cost = (abs(provision_for_credit_losses) / average_gross_loans) * 100
        if is_bank_like and loan_loss_reserve not in (None, 0) and gross_loans not in (None, 0):
            item.provision_coverage = (abs(loan_loss_reserve) / gross_loans) * 100

        prev_revenue, prev_net_income, _prev_eps = prev_income_values.get(key, (None, None, None))
        # Treat nonfinite reported growth as unavailable so admitted statements can fill it.
        if item.revenue_growth is not None and not math.isfinite(item.revenue_growth):
            item.revenue_growth = None
        if item.earnings_growth is not None and not math.isfinite(item.earnings_growth):
            item.earnings_growth = None
        # Reported values win: statements only fill a growth the ratio source did not report.
        if item.revenue_growth is None and revenue is not None and prev_revenue is not None:
            item.revenue_growth = _growth_rate(revenue, prev_revenue)
            item.ratio_units["revenue_growth"] = "percent"
        if item.earnings_growth is None and net_income is not None and prev_net_income is not None:
            item.earnings_growth = _growth_rate(net_income, prev_net_income)
            item.ratio_units["earnings_growth"] = "percent"

        if item.ebitda is None:
            ebitda_value = ebitda_reported
            if ebitda_value is None and operating_income is not None and depreciation is not None:
                ebitda_value = operating_income + abs(depreciation)
            if ebitda_value is None and net_income is not None and interest_expense is not None:
                addbacks = 0.0
                has_addback = False
                if tax_expense is not None:
                    addbacks += abs(tax_expense)
                    has_addback = True
                if interest_expense is not None:
                    addbacks += abs(interest_expense)
                    has_addback = True
                if depreciation is not None:
                    addbacks += abs(depreciation)
                    has_addback = True
                if has_addback:
                    ebitda_value = net_income + addbacks
            if ebitda_value is not None:
                item.ebitda = ebitda_value

        if item.debt_service_coverage is None and operating_income is not None and interest_expense is not None:
            debt_service = 0.0
            if interest_expense is not None:
                debt_service += abs(interest_expense)
            if debt_repayment is not None:
                debt_service += abs(debt_repayment)
            if debt_service > 0:
                item.debt_service_coverage = operating_income / debt_service
        if interest_expense is None:
            item.debt_service_coverage = None

        if (
            item.ocf_debt is None
            and operating_cash_flow is not None
            and total_liabilities not in (None, 0)
        ):
            item.ocf_debt = operating_cash_flow / total_liabilities

        if item.ocf_sales is None and operating_cash_flow is not None and revenue not in (None, 0):
            item.ocf_sales = operating_cash_flow / revenue
            item.ratio_units["ocf_sales"] = "fraction"


        if item.ratio_units.get("payout_ratio") != "percent":
            item.payout_ratio = None
        if item.payout_ratio is None and dividends_paid is not None and net_income not in (None, 0) and net_income > 0:
            item.payout_ratio = (abs(dividends_paid) / net_income) * 100
            item.ratio_units["payout_ratio"] = "percent"

        if item.peg_ratio is None:
            pe_value = _coerce_optional_float(item.pe)
            growth_value = _coerce_optional_float(item.earnings_growth)
            if pe_value is not None and growth_value is not None and growth_value > 0:
                item.peg_ratio = pe_value / growth_value

        if is_bank_like:
            _apply_bank_ratio_normalization(item)

    return rows


@router.get("/historical", response_model=HistoricalResponse[list[EquityHistoricalData]])
@cached(key_prefix="historical_v9_session_admission")
async def get_historical_prices(
    symbol: str = Query(..., min_length=1, max_length=10),
    start_date: date = Query(default_factory=lambda: date.today() - timedelta(days=365)),
    end_date: date = Query(default_factory=date.today),
    interval: str = Query(default="1D", pattern=r"^(1m|5m|15m|30m|1H|1D|1W|1M)$"),
    source: str = Query(default="VCI", pattern=r"^VCI$", description="Data source: VCI"),
    adjustment_mode: str = Query(default="raw", pattern=r"^(raw|adjusted)$"),
    db: AsyncSession = Depends(get_db),
):
    symbol_upper = symbol.upper()
    release_read = (
        isinstance(db, AsyncSession) and not db.in_transaction()
        and not (db.new or db.dirty or db.deleted)
    )
    cache_manager = CacheManager(db=db)
    corporate_actions = (
        await _load_corporate_actions_for_adjustment(
            db,
            symbol_upper,
            start_date,
            end_date,
        )
        if adjustment_mode == "adjusted" and not is_index_symbol(symbol_upper)
        else []
    )

    mongo_data, mongo_docs = await _load_historical_from_mongo(
        symbol=symbol_upper,
        start_date=start_date,
        end_date=end_date,
        interval=interval,
        adjustment_mode=adjustment_mode,
        include_provenance=True,
    )
    source_rows: list[tuple[str, list[EquityHistoricalData]]] = [("mongo", mongo_data)]
    warnings: list[str] = []

    cache_result = await cache_manager.get_historical_prices(
        symbol=symbol_upper,
        start_date=start_date,
        end_date=end_date,
        interval=interval,
        allow_stale=True,
    )
    cache_data = (
        [item for row in cache_result.data if (item := _to_historical_data(row, adjustment_mode=adjustment_mode)) is not None]
        if cache_result.hit and cache_result.data
        else []
    )
    source_rows.append(("cache", cache_data))
    merged, _ = _merge_historical_rows(source_rows)

    if not _historical_rows_cover_request(merged, start_date, end_date, interval):
        recent_cache_data = await _load_historical_from_recent_cache(
            symbol=symbol_upper,
            start_date=start_date,
            end_date=end_date,
            interval=interval,
            adjustment_mode=adjustment_mode,
        )
        source_rows.append(("recent_cache", recent_cache_data))
        merged, _ = _merge_historical_rows(source_rows)

    if not cache_result.hit and not _historical_rows_cover_request(merged, start_date, end_date, interval):
        fallback_data = await _load_historical_from_db(
            db=db,
            symbol=symbol_upper,
            start_date=start_date,
            end_date=end_date,
            interval=interval,
            adjustment_mode=adjustment_mode,
        )
        source_rows.append(("db", fallback_data))
        merged, _ = _merge_historical_rows(source_rows)

    if release_read and db.in_transaction():
        await db.rollback()
    provider_error: Exception | None = None
    provider_excluded_dates: list[date] | None = None
    if not _historical_rows_cover_request(merged, start_date, end_date, interval):
        try:
            params = EquityHistoricalQueryParams(
                symbol=symbol,
                start_date=start_date,
                end_date=end_date,
                interval=interval,
                source=source,
            )
            provider_data = await asyncio.wait_for(
                VnstockEquityHistoricalFetcher.fetch(params),
                timeout=min(10, _provider_timeout_budget()),
            )
            if isinstance(provider_data, HistoricalProviderRows):
                provider_excluded_dates = provider_data.unit_excluded_dates
            source_rows.append(
                (
                    "provider",
                    [
                        _apply_adjustment_mode_to_historical_row(item, adjustment_mode)
                        for item in provider_data
                        if item.symbol.upper() == symbol_upper and start_date <= item.time <= end_date
                    ],
                )
            )
        except Exception as exc:
            provider_error = exc
            warnings.append(
                "provider credentials unavailable; trust stored rows only"
                if isinstance(exc, ProviderCredentialRefusedError)
                else "provider resolution failed; retained trusted partial rows"
            )
            logger.warning(
                "Historical endpoint provider failed (symbol=%s interval=%s): %s",
                symbol_upper,
                interval,
                exc,
            )
    merged, source_counts = _merge_historical_rows(source_rows, preserve_volume=True)
    # Prefer candidate-level evidence over the rows that survived conversion.
    exclusion_sources = [
        (name, rows) for name, rows in source_rows
        if not (name == "mongo" and isinstance(mongo_docs, MongoReadRows))
        and not (name == "provider" and provider_excluded_dates is not None)
    ]
    excluded_dates = [row.time for row in _historical_unit_exclusions(symbol_upper, exclusion_sources)]
    excluded_dates.extend(provider_excluded_dates or ())
    if merged:
        source_adjusted = _has_common_source_adjustment(merged, corporate_actions)
        merged = _apply_corporate_action_adjustments(merged, corporate_actions, adjustment_mode)
        return HistoricalResponse[list[EquityHistoricalData]](
            data=merged,
            meta=_historical_resolution_meta(
                merged,
                adjustment_mode,
                start_date=start_date,
                end_date=end_date,
                interval=interval,
                source_counts=source_counts,
                mongo_docs=mongo_docs,
                warnings=warnings,
                excluded_candidate_dates=excluded_dates,
                source_adjusted=source_adjusted,
            ),
        )

    if isinstance(provider_error, ProviderCredentialRefusedError):
        warnings.append(
            "provider credentials unavailable; reinforcement not scheduled until the runtime credential policy allows acquisition"
        )
    else:
        await _schedule_critical_reinforcement(
            symbol=symbol_upper,
            endpoint="equity.historical",
            domains=["prices"],
        )

    empty_meta = _historical_resolution_meta(
        [],
        adjustment_mode,
        start_date=start_date,
        end_date=end_date,
        interval=interval,
        source_counts={},
        mongo_docs=mongo_docs,
        warnings=warnings,
        excluded_candidate_dates=excluded_dates,
    )
    return HistoricalResponse[list[EquityHistoricalData]](
        data=[],
        meta=empty_meta,
        error=f"Data unavailable: {provider_error}" if provider_error else None,
    )



async def _load_quote_from_mongo(symbol_upper: str) -> StockQuoteData | None:
    try:
        mongo = get_mongo_market_data_service()
        if not mongo.enabled:
            return None
        docs = await mongo.get_latest_eod_prices(symbol_upper, limit=2)
    except Exception as error:
        logger.warning("Quote Mongo fallback failed for %s: %s", symbol_upper, error)
        return None
    if not docs:
        return None
    latest = normalize_price_record(docs[-1], symbol=symbol_upper)
    if latest["price_unit"] == "unknown":
        return None
    previous = normalize_price_record(docs[-2], symbol=symbol_upper) if len(docs) > 1 else None
    if previous and previous["price_unit"] != latest["price_unit"]:
        previous = None
    close = _coerce_optional_float(latest.get("close"))
    if close is None:
        return None
    prev_close = _coerce_optional_float(previous.get("close")) if previous else None
    change = close - prev_close if prev_close is not None else None
    return StockQuoteData(
        symbol=symbol_upper, price_unit=latest["price_unit"], price=close,
        open=_coerce_optional_float(latest.get("open")),
        high=_coerce_optional_float(latest.get("high")),
        low=_coerce_optional_float(latest.get("low")), prev_close=prev_close, change=change,
        change_pct=round(change / prev_close * 100, 2) if change is not None and prev_close else None,
        volume=_coerce_optional_int(latest.get("volume")),
        updated_at=_coerce_meta_datetime(latest.get("tradeDate")),
        as_of=_coerce_meta_datetime(latest.get("tradeDate") or latest.get("time") or latest.get("date")),
        upstream_source=_pick_optional_text(latest.get("source"), latest.get("price_source")),
    )


async def _load_quote_from_database(
    db: AsyncSession, symbol_upper: str, *, observation_clock: bool = False
) -> StockQuoteData | None:
    price_rows = (await db.execute(
        select(StockPrice).where(StockPrice.symbol == symbol_upper)
        .order_by(StockPrice.time.desc()).limit(2)
    )).scalars().all()
    snapshot = (await db.execute(
        select(ScreenerSnapshot).where(ScreenerSnapshot.symbol == symbol_upper)
        .order_by(
            func.coalesce(ScreenerSnapshot.trade_date, ScreenerSnapshot.snapshot_date).desc(),
            ScreenerSnapshot.snapshot_date.desc(), ScreenerSnapshot.created_at.desc(),
        ).limit(1)
    )).scalar_one_or_none()
    latest_row = price_rows[0] if price_rows else None
    previous_row = price_rows[1] if len(price_rows) > 1 else None
    latest = persisted_price_record(latest_row) if latest_row else {}
    previous = persisted_price_record(previous_row) if previous_row else {}
    close = latest.get("close") if latest.get("price_unit") in {"VND", "index_points"} else None
    prev_close = previous.get("close") if close is not None and previous.get("price_unit") == latest.get("price_unit") else None
    observation_date = _snapshot_observation_date(snapshot) if snapshot is not None else None
    if (snapshot is not None and snapshot.price is not None and observation_date is not None
            and (latest_row is None or latest_row.time is None or observation_date > latest_row.time)):
        quote = _build_quote_from_screener_snapshot(
            snapshot, latest_row, previous_row, observation_clock=observation_clock
        )
        if quote is not None:
            return quote
    if latest_row is not None and close is not None:
        change = close - prev_close if prev_close is not None else None
        return StockQuoteData(
            symbol=symbol_upper, price_unit=latest["price_unit"], price=close,
            open=latest.get("open"), high=latest.get("high"), low=latest.get("low"),
            prev_close=prev_close, change=change,
            change_pct=round(change / prev_close * 100, 2) if change is not None and prev_close else None,
            volume=int(latest_row.volume) if latest_row.volume is not None else None,
            updated_at=datetime.combine(
                latest_row.time, datetime.min.time(),
                tzinfo=ZoneInfo("Asia/Ho_Chi_Minh") if observation_clock else None,
            ) if latest_row.time else None,
            as_of=datetime.combine(latest_row.time, datetime.min.time(), tzinfo=ZoneInfo("Asia/Ho_Chi_Minh"))
            if latest_row.time else None,
            upstream_source=_pick_optional_text(latest.get("source"), latest.get("price_source")),
        )
    return (_build_quote_from_screener_snapshot(snapshot, observation_clock=observation_clock)
            if snapshot is not None and snapshot.price is not None else None)


async def _load_stored_quote(symbol: str) -> tuple[StockQuoteData | None, str | None]:
    symbol = symbol.strip().upper()
    if is_index_symbol(symbol):
        return None, None
    cached_quote = await _load_quote_from_price_cache(symbol)
    if cached_quote is not None and cached_quote.price_unit == "VND":
        return cached_quote, "redis:price_snapshot"
    try:
        async with async_session_factory() as db:
            try:
                quote = await _load_quote_from_database(db, symbol, observation_clock=True)
            except Exception:
                await db.rollback()
                raise
        if quote is not None and quote.price_unit == "VND":
            return quote, "postgres:stored_quote"
    except Exception as error:
        logger.warning("Stored quote SQL read failed for %s: %s", symbol, error)
    quote = await _load_quote_from_mongo(symbol)
    if quote is not None and quote.price_unit == "VND":
        return quote, "mongo:market_prices_eod"
    return None, None


@router.get("/{symbol}/quote", response_model=StandardResponse[Optional[StockQuoteData]])
async def get_quote(
    symbol: str,
    source: str = Query(default="VCI", pattern=r"^VCI$", description="Data source: VCI"),
    refresh: bool = Query(default=False),
):
    symbol_upper = symbol.strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{3}", symbol_upper):
        logger.warning("Rejected invalid quote symbol: %r", symbol)
        return StandardResponse(
            data=None,
            meta=MetaData(count=0),
            error="Invalid symbol format. Expected a 3-character ticker.",
        )
    return await _load_quote_response(symbol_upper, source, refresh)


def _quote_response_meta(quote: StockQuoteData, source: str) -> MetaData:
    observed = quote.as_of
    market_timezone = ZoneInfo("Asia/Ho_Chi_Minh")
    if observed is not None and observed.tzinfo is None:
        observed = observed.replace(tzinfo=market_timezone)
    age = (datetime.now(observed.tzinfo) - observed).total_seconds() if observed else None
    # Stored daily bars can be represented as midnight tokens. That clock carries no trade time.
    date_only = observed is not None and observed.astimezone(market_timezone).time() == time.min
    return MetaData(
        count=1, source=source, upstream_source=quote.upstream_source,
        as_of=observed.isoformat() if observed else None,
        stale=date_only or not 0 <= age < 60 if age is not None else None,
    )


@cached(ttl=30, key_prefix="quote_v3_delivery")
async def _load_quote_response(symbol_upper: str, source: str, refresh: bool):
    async def _get_db_quote() -> StockQuoteData | None:
        try:
            async with async_session_factory() as db:
                return await _load_quote_from_database(db, symbol_upper)
        except Exception as error:
            logger.warning("Quote DB fallback failed for %s: %s", symbol_upper, error)
            return None

    screener_snapshot_quote: Optional[StockQuoteData] = None

    async def _get_screener_snapshot_quote() -> Optional[StockQuoteData]:
        nonlocal screener_snapshot_quote
        if screener_snapshot_quote is None:
            async with async_session_factory() as db:
                screener_snapshot_quote = await _load_latest_screener_snapshot_quote(db, symbol_upper)
        return screener_snapshot_quote

    if not refresh:
        cached_price_quote = await _load_quote_from_price_cache(symbol_upper)
        if cached_price_quote:
            return StandardResponse(data=cached_price_quote, meta=_quote_response_meta(cached_price_quote, "redis:price_snapshot"))

        cached_quote = await _get_db_quote()
        if cached_quote:
            return StandardResponse(data=cached_quote, meta=_quote_response_meta(cached_quote, "postgres:stored_quote"))

        # Canonical Mongo EOD as a fallback when Postgres has no rows for this
        # symbol (e.g. outside the curated/active universe). Settled bars only,
        # so it sits below the Postgres/intraday path but above live vnstock,
        # which can time out and blank the quote widgets.
        mongo_quote = await _load_quote_from_mongo(symbol_upper)
        if mongo_quote:
            return StandardResponse(data=mongo_quote, meta=_quote_response_meta(mongo_quote, "mongo:market_prices_eod"))

    try:
        data, _ = await asyncio.wait_for(
            VnstockStockQuoteFetcher.fetch(symbol=symbol_upper, source=source),
            timeout=10,
        )
        if data.price is None or data.price_unit == "unknown":
            raise ValueError("Quote price or unit unavailable from provider")
        delivery_source = "vnstock:quote.history"
        screener_quote = await _get_screener_snapshot_quote()
        if _should_prefer_screener_quote(data, screener_quote):
            data = screener_quote
            delivery_source = "postgres:stored_quote"
        return StandardResponse(data=data, meta=_quote_response_meta(data, delivery_source))
    except Exception:
        logger.warning("Live quote failed for %s", symbol_upper, exc_info=True)
        fallback = await _get_db_quote()
        if fallback:
            return StandardResponse(
                data=fallback,
                meta=_quote_response_meta(fallback, "postgres:stored_quote"),
                error="Live quote unavailable; showing stored price.",
            )

        mongo_fallback = await _load_quote_from_mongo(symbol_upper)
        if mongo_fallback:
            return StandardResponse(
                data=mongo_fallback,
                meta=_quote_response_meta(mongo_fallback, "mongo:market_prices_eod"),
                error="Live quote unavailable; showing stored price.",
            )

        return StandardResponse(
            data=None,
            meta=MetaData(count=0),
            error="Quote unavailable.",
        )


@router.get("/{symbol}/profile", response_model=StandardResponse[Optional[EquityProfileData]])
async def get_profile(
    symbol: str = Path(..., min_length=1, max_length=10, pattern=r"^[A-Za-z0-9._-]+$"),
    refresh: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
):
    symbol_upper = symbol.upper()
    cache_manager = CacheManager(db=db)
    try:
        if not refresh:
            cache_result = await cache_manager.get_profile_data(symbol_upper)
            if cache_result.hit:
                company = cache_result.data
                raw_profile = company.raw_data if isinstance(company.raw_data, dict) else {}
                stock_row = (
                    await db.execute(
                        select(
                            Stock.exchange, Stock.listing_date, Stock.industry, Stock.sector
                        ).where(Stock.symbol == symbol_upper)
                    )
                ).first()

                exchange = company.exchange or (stock_row[0] if stock_row else None)
                industry = _pick_taxonomy_text(
                    company.industry,
                    raw_profile.get("industry"),
                    raw_profile.get("icb_name3"),
                    raw_profile.get("icb_name4"),
                    stock_row[2] if stock_row else None,
                )
                # #207: sector and industry are different taxonomy levels, so the
                # chain stops at sourced sector evidence and stays unavailable
                # otherwise instead of restating the industry string.
                sector = _pick_sector_text(
                    industry,
                    company.sector,
                    raw_profile.get("sector"),
                    raw_profile.get("icb_name2"),
                    stock_row[3] if stock_row else None,
                )
                listing_date = (
                    _coerce_iso_date(company.listing_date)
                    or _coerce_iso_date(raw_profile.get("listing_date"))
                    or _coerce_iso_date(raw_profile.get("listed_date"))
                    or _coerce_iso_date(raw_profile.get("ipo_date"))
                    or _coerce_iso_date(stock_row[1] if stock_row else None)
                )

                established_date = (
                    _coerce_iso_date(company.established_date)
                    or _coerce_iso_date(raw_profile.get("established_date"))
                    or _coerce_iso_date(raw_profile.get("founded_date"))
                    or _coerce_iso_date(raw_profile.get("founded"))
                )

                outstanding_shares = _pick_optional_share_count(
                    company.outstanding_shares,
                    raw_profile.get("outstanding_shares"),
                    raw_profile.get("issue_share"),
                    raw_profile.get("financial_ratio_issue_share"),
                    await _get_outstanding_shares(db, symbol_upper),
                )
                recorded_shares = [raw_profile[key] for key in (
                    "outstanding_shares", "shares_outstanding", "sharesOutstanding"
                ) if raw_profile.get(key) is not None]
                share_evidence = resolve_screener_shares(raw_profile, source="postgres:company_profile")
                share_metadata_matches = bool(recorded_shares) and all(
                    _coerce_optional_float(value) == outstanding_shares for value in recorded_shares
                ) and share_evidence["status"] == "available"
                if not share_metadata_matches and share_evidence["status"] == "available":
                    share_evidence = {**share_evidence, "status": "unavailable", "value": None,
                                      "unit": None, "as_of": None, "source": None, "share_basis": None}
                listed_shares = _pick_optional_share_count(
                    company.listed_shares,
                    raw_profile.get("listed_shares"),
                    raw_profile.get("listed_volume"),
                )
                market_cap_provenance = await _resolve_profile_market_cap(
                    db=db,
                    symbol=symbol_upper,
                    profile_record={
                        **raw_profile,
                        "outstanding_shares": raw_profile.get("outstanding_shares", company.outstanding_shares),
                    },
                )

                website = company.website
                if not website:
                    website = raw_profile.get("website") or raw_profile.get("web_site")

                description = company.business_description or raw_profile.get("company_profile")
                if not description:
                    description = raw_profile.get("description")

                address = company.address or raw_profile.get("address")
                phone = company.phone or raw_profile.get("phone") or raw_profile.get("telephone")
                email = company.email or raw_profile.get("email")
                no_employees = _pick_optional_int(
                    raw_profile.get("no_employees"),
                    raw_profile.get("employees"),
                    raw_profile.get("employee_count"),
                    raw_profile.get("number_of_employees"),
                    raw_profile.get("noEmployees"),
                )

                if cache_result.is_stale:
                    await _schedule_refresh(
                        f"profile:{symbol_upper}",
                        lambda: _refresh_profile_cache(symbol_upper),
                    )
                return StandardResponse(
                    data=EquityProfileData(
                        symbol=company.symbol,
                        company_name=company.company_name,
                        short_name=company.short_name,
                        exchange=exchange,
                        industry=industry,
                        sector=sector,
                        established_date=established_date,
                        listing_date=listing_date,
                        website=website,
                        description=description,
                        outstanding_shares=outstanding_shares,
                        listed_shares=listed_shares,
                        shares_unit=raw_profile.get("shares_unit") if share_metadata_matches else None,
                        shares_as_of=raw_profile.get("shares_as_of") if share_metadata_matches else None,
                        shares_source=raw_profile.get("shares_source") if share_metadata_matches else None,
                        share_basis=raw_profile.get("share_basis") if share_metadata_matches else None,
                        shares_outstanding_provenance=share_evidence,
                        market_cap=market_cap_provenance["value"],
                        market_cap_provenance=market_cap_provenance,
                        no_employees=no_employees,
                        address=address,
                        phone=phone,
                        email=email,
                    ),
                    meta=MetaData(
                        count=1,
                        last_data_date=await _get_profile_last_data_date(db, symbol_upper),
                    ),
                )

        fallback_profile: Optional[EquityProfileData] = None
        if not refresh:
            stock_result = await db.execute(select(Stock).where(Stock.symbol == symbol_upper))
            stock = stock_result.scalar_one_or_none()
            if stock:
                market_cap_provenance = await _resolve_profile_market_cap(
                    db=db, symbol=symbol_upper,
                )
                fallback_profile = EquityProfileData(
                    symbol=stock.symbol,
                    company_name=stock.company_name,
                    short_name=stock.short_name,
                    exchange=stock.exchange,
                    industry=_pick_taxonomy_text(stock.industry),
                    sector=_pick_sector_text(
                        _pick_taxonomy_text(stock.industry),
                        _pick_taxonomy_text(stock.sector),
                    ),
                    listing_date=_coerce_iso_date(stock.listing_date),
                    market_cap=market_cap_provenance["value"],
                    market_cap_provenance=market_cap_provenance,
                )

        if fallback_profile and not refresh:
            await _schedule_refresh(
                f"profile:{symbol_upper}",
                lambda: _refresh_profile_cache(symbol_upper),
            )
            return StandardResponse(
                data=fallback_profile,
                meta=MetaData(
                    count=1,
                    last_data_date=await _get_profile_last_data_date(db, symbol_upper),
                ),
            )

        params = EquityProfileQueryParams(symbol=symbol)
        data = await asyncio.wait_for(
            VnstockEquityProfileFetcher.fetch(params),
            timeout=10,
        )
        profile_data = data[0] if data else None
        if profile_data:
            cap_source_record = profile_data.model_dump(mode="json")
            raw_profile = {}
            if hasattr(profile_data, "model_extra") and isinstance(profile_data.model_extra, dict):
                raw_profile = profile_data.model_extra

            stock_row = (
                await db.execute(
                    select(Stock.exchange, Stock.listing_date, Stock.industry, Stock.sector).where(
                        Stock.symbol == symbol_upper
                    )
                )
            ).first()
            if not profile_data.exchange and stock_row and stock_row[0]:
                profile_data.exchange = stock_row[0]

            if not profile_data.listing_date and stock_row:
                profile_data.listing_date = _coerce_iso_date(stock_row[1])

            if not profile_data.listing_date:
                profile_data.listing_date = (
                    _coerce_iso_date(raw_profile.get("listing_date"))
                    or _coerce_iso_date(raw_profile.get("listed_date"))
                    or _coerce_iso_date(raw_profile.get("ipo_date"))
                )

            if profile_data.established_date:
                profile_data.established_date = _coerce_iso_date(profile_data.established_date)
            else:
                profile_data.established_date = (
                    _coerce_iso_date(raw_profile.get("established_date"))
                    or _coerce_iso_date(raw_profile.get("founded_date"))
                    or _coerce_iso_date(raw_profile.get("founded"))
                )

            if not profile_data.website:
                profile_data.website = raw_profile.get("website") or raw_profile.get("web_site")

            if not profile_data.description:
                profile_data.description = raw_profile.get("company_profile") or raw_profile.get(
                    "description"
                )

            if not profile_data.address:
                profile_data.address = raw_profile.get("address")
            if not profile_data.phone:
                profile_data.phone = raw_profile.get("phone") or raw_profile.get("telephone")
            if not profile_data.email:
                profile_data.email = raw_profile.get("email")
            if not profile_data.no_employees:
                profile_data.no_employees = _pick_optional_int(
                    raw_profile.get("no_employees"),
                    raw_profile.get("employees"),
                    raw_profile.get("employee_count"),
                    raw_profile.get("number_of_employees"),
                    raw_profile.get("noEmployees"),
                )

            profile_data.industry = _pick_taxonomy_text(
                profile_data.industry,
                raw_profile.get("industry"),
                raw_profile.get("icb_name3"),
                raw_profile.get("icb_name4"),
                stock_row[2] if stock_row else None,
            )
            profile_data.sector = _pick_sector_text(
                profile_data.industry,
                profile_data.sector,
                raw_profile.get("sector"),
                raw_profile.get("icb_name2"),
                stock_row[3] if stock_row else None,
            )

            profile_data.outstanding_shares = _pick_optional_share_count(
                profile_data.outstanding_shares,
                raw_profile.get("outstanding_shares"),
                raw_profile.get("issue_share"),
                raw_profile.get("financial_ratio_issue_share"),
                await _get_outstanding_shares(db, symbol_upper),
            )
            if cap_source_record.get("outstanding_shares") is None:
                profile_data.shares_unit = None
                profile_data.shares_as_of = None
                profile_data.shares_source = None
                profile_data.share_basis = None
            profile_data.listed_shares = _pick_optional_share_count(
                profile_data.listed_shares,
                raw_profile.get("listed_shares"),
                raw_profile.get("listed_volume"),
            )

            if (cap_source_record.get("shares_outstanding_provenance") or {}).get("status") == "conflict":
                profile_data.outstanding_shares = None
                profile_data.shares_unit = None
                profile_data.shares_as_of = None
                profile_data.shares_source = None
                profile_data.share_basis = None

            store_record = profile_data.model_dump(mode="json")
            for key in ("outstanding_shares", "shares_outstanding", "sharesOutstanding",
                        "shares_unit", "shares_as_of", "shares_source", "share_basis",
                        "outstanding_shares_unit", "outstanding_shares_as_of",
                        "outstanding_shares_source", "market_cap", "marketCap",
                        "market_cap_provenance"):
                store_record.pop(key, None)
                if key in cap_source_record:
                    store_record[key] = cap_source_record[key]
            stored = await cache_manager.store_profile_data(symbol_upper, store_record)
            if not stored:
                logger.warning("Profile cache write failed (symbol=%s)", symbol_upper)
            stored_row = (await db.execute(
                select(Company.outstanding_shares, Company.raw_data).where(Company.symbol == symbol_upper)
            )).first()
            stored_raw = stored_row[1] if stored_row and isinstance(stored_row[1], dict) else {}
            if stored and stored_row:
                stored_evidence = resolve_screener_shares(stored_raw, source="postgres:company_profile")
                profile_data.shares_outstanding_provenance = stored_evidence
                if stored_evidence["status"] == "conflict":
                    profile_data.outstanding_shares = None
                    profile_data.shares_unit = profile_data.shares_as_of = None
                    profile_data.shares_source = profile_data.share_basis = None
                elif stored_evidence["status"] == "available" and stored_row[0] == stored_evidence["value"]:
                    profile_data.outstanding_shares = stored_row[0]
                    profile_data.shares_unit = stored_evidence["unit"]
                    profile_data.shares_as_of = stored_evidence["as_of"]
                    profile_data.shares_source = stored_evidence["source"]
                    profile_data.share_basis = stored_evidence["share_basis"]
            market_cap_provenance = await _resolve_profile_market_cap(
                db=db, symbol=symbol_upper, profile_record=stored_raw,
                incoming_record=None if stored else cap_source_record,
            )
            profile_data.market_cap = market_cap_provenance["value"]
            profile_data.market_cap_provenance = market_cap_provenance
            return StandardResponse(
                data=profile_data,
                meta=MetaData(
                    count=1,
                    last_data_date=await _get_profile_last_data_date(db, symbol_upper),
                    cache_write_status="stored" if stored else "failed",
                    warnings=[] if stored else ["profile_cache_write_failed"],
                ),
            )

        # Return None data instead of 404
        return StandardResponse(data=None, error="Profile not found")
    except BaseException as e:
        if _is_control_flow_exception(e):
            raise
        logger.warning("Profile endpoint failed open for %s: %s", symbol_upper, e)

        error = "deadline exceeded" if isinstance(e, TimeoutError) else str(e) or type(e).__name__
        return StandardResponse(data=None, error=f"Profile unavailable: {error}")


@router.get("/{symbol}/fundamental-analysis", response_model=StandardResponse[dict[str, Any]])
async def get_fundamental_analysis(
    symbol: str = Path(..., min_length=1, max_length=10, pattern=r"^[A-Za-z0-9._-]+$"),
    db: AsyncSession = Depends(get_db),
):
    symbol_upper = symbol.upper()
    section_errors: dict[str, str] = {}

    database_available = True

    async def load_section(section, loader, default, **kwargs):
        nonlocal database_available
        uses_database = "db" in kwargs and db is not None
        if uses_database and not database_available:
            section_errors[section] = "Database session unavailable"
            return default
        # Cached endpoint wrappers shield background loads from cancellation.
        # The aggregate must own each load before reusing its SQL session.
        section_loader = getattr(loader, "__wrapped__", loader)
        result = await _safe_fundamental_section(
            section_errors, section, lambda: section_loader(**kwargs), default,
        )
        if uses_database and section_errors.get(section) == "Section deadline exceeded":
            try:
                async with asyncio.timeout(0.25):
                    await db.rollback()
            except Exception:
                database_available = False
                # Invalidation clears the failed transaction before disposing its
                # connection, so get_db's final commit cannot reuse it.
                try:
                    async with asyncio.timeout(0.25):
                        await db.invalidate()
                except Exception as exc:
                    logger.warning("Fundamental analysis session invalidation failed: %s", exc)
        return result

    async with asyncio.TaskGroup() as independent:
        officers_task = independent.create_task(load_section("officers", get_officers, [], symbol=symbol_upper))
        subsidiaries_task = independent.create_task(load_section("subsidiaries", get_subsidiaries, [], symbol=symbol_upper))
        news_task = independent.create_task(load_section("news", get_company_news, [], symbol=symbol_upper, limit=10))
        snapshot_task = independent.create_task(load_section(
            "fundamental_snapshot", _load_latest_fundamental_snapshot, None, symbol=symbol_upper,
        ))
        profile = await load_section(
            "profile", get_profile, None, symbol=symbol_upper, refresh=False, db=db,
        )
        ratios = await load_section(
            "ratios", get_financial_ratios, [], symbol=symbol_upper, period="year", db=db,
        )
        financials = {
            statement_type: await load_section(
                f"financials.{statement_type}", get_financials, [],
                symbol=symbol_upper, statement_type=statement_type, period="year", limit=5, db=db,
            )
            for statement_type in ("income", "balance", "cashflow")
        }
        shareholders = await load_section(
            "shareholders", get_shareholders, [], symbol=symbol_upper, db=db,
        )
        events = await load_section(
            "events", get_company_events, [], symbol=symbol_upper, limit=10, db=db,
        )
    officers = officers_task.result()
    subsidiaries = subsidiaries_task.result()
    news = news_task.result()
    fundamental_snapshot = snapshot_task.result()
    competitive_advantage = _build_competitive_advantage_section(
        fundamental_snapshot, section_errors.get("fundamental_snapshot"),
    )
    fundamental_snapshot = _project_snapshot_fcf(fundamental_snapshot, competitive_advantage["fcf"])
    valuation_reason = fundamental_valuation_unavailable_reason(fundamental_snapshot)
    if valuation_reason:
        section_errors["valuation"] = valuation_reason
    valuation = _build_fundamental_valuation_section(fundamental_snapshot)

    latest_ratio = ratios[-1] if isinstance(ratios, list) and ratios else None
    latest_financials = {
        key: rows[-1] if isinstance(rows, list) and rows else None
        for key, rows in financials.items()
    }
    payload = {
        "symbol": symbol_upper,
        "profile": profile,
        "valuation": valuation,
        "competitive_advantage": competitive_advantage,
        "fundamental_snapshot": fundamental_snapshot,
        "latest_fundamental_snapshot": {
            "ratio": latest_ratio,
            "financials": latest_financials,
            "derived": fundamental_snapshot if not valuation_reason else None,
        },
        "financials": financials,
        "ratios": ratios,
        "shareholders": shareholders,
        "officers": officers,
        "subsidiaries": subsidiaries,
        "news": news,
        "events": events,
        "section_errors": section_errors,
    }
    return StandardResponse(
        data=payload,
        meta=MetaData(
            count=1, symbol=symbol_upper,
            events=_company_events_meta(symbol_upper, len(events)).model_dump(exclude_none=True),
        ),
        error="Partial data unavailable" if section_errors else None,
    )


@router.get("/{symbol}/financials", response_model=StandardResponse[List[FinancialStatementData]])
@cached(ttl=86400, key_prefix="financials_v5_monetary_admitted", exclude_args=[4])
async def get_financials(
    symbol: str,
    statement_type: Literal["income", "balance", "cashflow"] = Query("income"),
    period: Literal["year", "quarter", "FY", "Q1", "Q2", "Q3", "Q4", "TTM"] = Query("year"),
    limit: int = Query(20, ge=1, le=80),
    db: AsyncSession = Depends(get_db),
):
    symbol = symbol.upper().strip()
    statement_model = {
        "income": IncomeStatement,
        "balance": BalanceSheet,
        "cashflow": CashFlow,
    }.get(statement_type)
    last_data_date = (
        await _get_model_last_updated(db, statement_model, symbol)
        if statement_model is not None
        else None
    )
    primary_error: Exception | None = None
    mongo_data: list[FinancialStatementData] = []
    try:
        mongo_data = admit_statement_rows(await _load_mongo_financial_statement_rows(
            symbol=symbol, statement_type=statement_type, period=period, limit=limit,
        ), period)
    except Exception as exc:
        primary_error = exc
        logger.warning("IQ statement read failed for %s: %s", symbol, exc)
    try:
        if not mongo_data or not all(row.source == "vietcap" for row in mongo_data):
            service = get_mongo_market_data_service()
            client = VietcapClient()
            records: list[dict[str, Any]] = []
            try:
                company = await asyncio.to_thread(client.get_company_details, symbol)
                if not (company or {}).get("comTypeCode"):
                    raise ValueError(f"IQ company type unavailable for {symbol}")
                records = await asyncio.to_thread(
                    sync_symbol_financials,
                    service._get_database() if service.enabled else None,
                    client, symbol, com_type=(company or {}).get("comTypeCode"),
                    dry_run=not service.enabled,
                )
                if not records:
                    raise ValueError(f"IQ financial records unavailable for {symbol}")
            except FinancialAcquisitionPartial as exc:
                records = exc.records
                logger.warning("IQ statement acquisition partially failed for %s: %s", symbol, exc)
                primary_error = exc
            except Exception as exc:
                logger.warning("IQ statement acquisition failed for %s: %s", symbol, exc)
                primary_error = exc
            if records:
                try:
                    await persist_vietcap_financials(records, cache_manager=CacheManager(db))
                except Exception as exc:
                    logger.warning("IQ statement persistence failed for %s: %s", symbol, exc)
                    primary_error = exc
                acquired = await _load_mongo_financial_statement_rows(
                    symbol=symbol, statement_type=statement_type, period=period, limit=limit,
                    records=records,
                )
                mongo_data = _merge_financial_statement_rows(acquired, mongo_data)
        if mongo_data and all(row.source == "vietcap" for row in mongo_data):
            if str(period).upper() in {"YEAR", "FY"} and db is not None:
                try:
                    retained = await _load_financial_statement_fallback(
                        db=db, symbol=symbol, statement_type=statement_type, period=period, limit=limit, source="VCI",
                    )
                except Exception as exc:
                    logger.warning("IQ statement comparison failed for %s: %s", symbol, exc)
                    primary_error = exc
                    mongo_data = [row.model_copy(update={"unavailable_reason": "financial_source_comparison_unavailable"}) for row in mongo_data]
                else:
                    mongo_data = _select_retained_financial_rows(mongo_data, retained, limit)
            return StandardResponse(
                data=admit_statement_rows(mongo_data, period), meta=MetaData(count=len(mongo_data), last_data_date=last_data_date),
                error="IQ financial source unavailable" if primary_error else None,
            )
    except Exception as exc:
        primary_error = exc
        logger.warning("IQ statement acquisition failed for %s: %s", symbol, exc)
    try:
        data = await get_financials_with_ttm(
            symbol=symbol,
            statement_type=statement_type,
            period=period,
            limit=limit,
        )
        data = admit_statement_rows(data, period)
        fallback_data = await _load_financial_statement_fallback(
            db=db, symbol=symbol, statement_type=statement_type, period=period, limit=limit,
        )
        fy_legacy_primary = str(period).upper() in {"FY", "YEAR"} and bool(fallback_data)
        if fy_legacy_primary:
            # #104: the legacy annual row is primary and the provider row fills gaps.
            data = _merge_financial_statement_rows(fallback_data, data)
        if data:
            fill_source = mongo_data if fy_legacy_primary else _merge_financial_statement_rows(mongo_data, fallback_data)
            data = _merge_financial_statement_rows(data, fill_source)
            data = _enrich_financial_statement_rows(data)
            if statement_type == StatementType.INCOME.value:
                data = await _cross_fill_income_statement_rows(
                    db=db,
                    symbol=symbol,
                    period=period,
                    limit=limit,
                    rows=data,
                )
            return StandardResponse(
                data=admit_statement_rows(data, period),
                meta=MetaData(count=len(data), last_data_date=last_data_date),
                error="IQ financial source unavailable" if primary_error else None,
            )

        fallback_data = _merge_financial_statement_rows(mongo_data, fallback_data)
        if fallback_data:
            fallback_data = _enrich_financial_statement_rows(fallback_data)
            if statement_type == StatementType.INCOME.value:
                fallback_data = await _cross_fill_income_statement_rows(
                    db=db,
                    symbol=symbol,
                    period=period,
                    limit=limit,
                    rows=fallback_data,
                )
            return StandardResponse(
                data=admit_statement_rows(fallback_data, period),
                meta=MetaData(count=len(fallback_data), last_data_date=last_data_date),
                error="IQ financial source unavailable" if primary_error else None,
            )

        return StandardResponse(
            data=[], meta=MetaData(count=0, last_data_date=last_data_date),
            error="IQ financial source unavailable" if primary_error else None,
        )
    except BaseException as e:
        if _is_control_flow_exception(e):
            raise
        logger.warning(f"Live API failed for financials {symbol}, trying database fallback: {e}")
        try:
            fallback_data = await _load_financial_statement_fallback(
                db=db,
                symbol=symbol,
                statement_type=statement_type,
                period=period,
                limit=limit,
            )
            fallback_data = _merge_financial_statement_rows(mongo_data, fallback_data)
            if fallback_data:
                fallback_data = _enrich_financial_statement_rows(fallback_data)
                if statement_type == StatementType.INCOME.value:
                    fallback_data = await _cross_fill_income_statement_rows(
                        db=db,
                        symbol=symbol,
                        period=period,
                        limit=limit,
                        rows=fallback_data,
                    )
                return StandardResponse(
                    data=admit_statement_rows(fallback_data, period),
                    meta=MetaData(count=len(fallback_data), last_data_date=last_data_date),
                    error="IQ financial source unavailable; VCI supplement unavailable" if primary_error else "VCI supplement unavailable",
                )
        except Exception as fallback_error:
            logger.warning(f"DB fallback failed for financials {symbol}: {fallback_error}")

        return StandardResponse(
            data=mongo_data, meta=MetaData(count=len(mongo_data), last_data_date=last_data_date),
            error="IQ financial source unavailable; VCI supplement unavailable" if primary_error else "Data unavailable",
        )


@router.get("/{symbol}/peers")
@cached(ttl=900, key_prefix="equity_peers_v2_certified")
async def get_equity_peers(
    symbol: str,
    limit: int = Query(default=10, ge=1, le=20),
):
    peers = await comparison_service.get_peers(symbol=symbol.upper(), limit=limit)
    payload = peers.model_dump(mode="json") if hasattr(peers, "model_dump") else dict(peers)
    return payload


@router.get(
    "/{symbol}/correlation-matrix", response_model=StandardResponse[CorrelationMatrixPayload]
)
@cached(ttl=900, key_prefix="correlation_matrix")
async def get_correlation_matrix(
    symbol: str,
    days: int = Query(default=60, ge=20, le=252),
    top_n: int = Query(default=10, ge=5, le=20),
    db: AsyncSession = Depends(get_db),
):
    symbol_upper = symbol.upper().strip()
    peers = await comparison_service.get_peers(symbol=symbol_upper, limit=max(1, top_n - 1))
    peer_symbols = [
        str(item.symbol).upper() for item in peers.peers if getattr(item, "symbol", None)
    ]
    universe_symbols = [symbol_upper, *peer_symbols]
    universe_symbols = list(dict.fromkeys(universe_symbols))[:top_n]

    end_date = date.today()
    start_date = end_date - timedelta(days=max(days * 2, days + 30))

    prices_result = await db.execute(
        select(StockPrice)
        .where(
            StockPrice.symbol.in_(universe_symbols),
            StockPrice.interval == "1D",
            StockPrice.time >= start_date,
            StockPrice.time <= end_date,
        )
        .order_by(StockPrice.symbol, StockPrice.time)
    )
    rows = [persisted_price_record(row) for row in prices_result.scalars().all()]
    rows = [
        (row["symbol"], row["time"], row["close"] if row["price_unit"] == "VND" else None)
        for row in rows
    ]
    if not rows:
        return StandardResponse(
            data=CorrelationMatrixPayload(
                symbol=symbol_upper,
                sector=peers.industry,
                days=days,
                symbols=universe_symbols,
                matrix=[],
                returns_count=0,
            ),
            meta=MetaData(count=0, symbol=symbol_upper),
        )

    frame = pd.DataFrame(rows, columns=["symbol", "time", "close"])
    frame["time"] = pd.to_datetime(frame["time"], errors="coerce").dt.date
    frame["close"] = pd.to_numeric(frame["close"], errors="coerce")
    frame = frame.dropna(subset=["time"])
    frame.loc[~np.isfinite(frame["close"]), "close"] = np.nan
    if frame.empty:
        return StandardResponse(
            data=CorrelationMatrixPayload(
                symbol=symbol_upper,
                sector=peers.industry,
                days=days,
                symbols=universe_symbols,
                matrix=[],
                returns_count=0,
            ),
            meta=MetaData(count=0, symbol=symbol_upper),
        )

    return_series: Dict[str, pd.Series] = {}
    symbol_last_data_dates: Dict[str, date] = {}
    for ticker, prices in frame.groupby("symbol"):
        observed_prices = prices.groupby("time")["close"].last().sort_index().tail(days + 1)
        if observed_prices.empty:
            continue
        valid_prices = observed_prices.dropna()
        if not valid_prices.empty:
            symbol_last_data_dates[ticker] = valid_prices.index.max()
        observed_returns = (
            observed_prices.pct_change(fill_method=None).replace([np.inf, -np.inf], np.nan).dropna()
        )
        if not observed_returns.empty:
            return_series[ticker] = observed_returns.tail(days)

    min_overlap = max(10, days // 3)
    valid_symbols = [
        ticker
        for ticker in universe_symbols
        if ticker in return_series and len(return_series[ticker]) >= min_overlap
    ]
    if (
        symbol_upper not in valid_symbols
        and symbol_upper in return_series
        and len(return_series[symbol_upper]) >= 5
    ):
        valid_symbols.insert(0, symbol_upper)
    valid_symbols = list(dict.fromkeys(valid_symbols))

    if not valid_symbols:
        return StandardResponse(
            data=CorrelationMatrixPayload(
                symbol=symbol_upper,
                sector=peers.industry,
                days=days,
                symbols=universe_symbols,
                matrix=[],
                returns_count=0,
                symbol_last_data_dates=symbol_last_data_dates,
            ),
            meta=MetaData(count=0, symbol=symbol_upper),
        )

    overlap_counts: Dict[str, int] = {}
    matrix: List[CorrelationMatrixCell] = []
    for row_symbol in valid_symbols:
        for col_symbol in valid_symbols:
            overlapping_returns = pd.concat(
                [return_series[row_symbol], return_series[col_symbol]], axis=1, join="inner"
            ).dropna()
            overlap_count = len(overlapping_returns)
            overlap_counts[f"{row_symbol}:{col_symbol}"] = overlap_count
            value = (
                overlapping_returns.iloc[:, 0].corr(overlapping_returns.iloc[:, 1])
                if overlap_count >= min_overlap
                else np.nan
            )
            matrix.append(
                CorrelationMatrixCell(
                    x=row_symbol,
                    y=col_symbol,
                    value=None if pd.isna(value) else round(float(value), 4),
                )
            )

    anchor_returns = return_series.get(symbol_upper, pd.Series(dtype=float))
    anchor_last_data_date = symbol_last_data_dates.get(symbol_upper)
    return StandardResponse(
        data=CorrelationMatrixPayload(
            symbol=symbol_upper,
            sector=peers.industry,
            days=days,
            symbols=valid_symbols,
            matrix=matrix,
            returns_count=len(anchor_returns),
            as_of_date=anchor_last_data_date,
            symbol_last_data_dates=symbol_last_data_dates,
            overlap_counts=overlap_counts,
        ),
        meta=MetaData(
            count=len(matrix),
            symbol=symbol_upper,
            last_data_date=str(anchor_last_data_date) if anchor_last_data_date else None,
        ),
    )


@router.get("/{symbol}/ttm", response_model=StandardResponse[dict[str, Any]])
@cached(ttl=3600, key_prefix="equity_ttm_v2_interest_admitted")
async def get_ttm_snapshot(
    symbol: str,
):
    income_rows = await get_financials_with_ttm(
        symbol=symbol,
        statement_type=StatementType.INCOME.value,
        period="TTM",
        limit=1,
    )
    balance_rows = await get_financials_with_ttm(
        symbol=symbol,
        statement_type=StatementType.BALANCE.value,
        period="TTM",
        limit=1,
    )
    cashflow_rows = await get_financials_with_ttm(
        symbol=symbol,
        statement_type=StatementType.CASHFLOW.value,
        period="TTM",
        limit=1,
    )
    income_rows = admit_statement_rows(income_rows, "TTM")
    balance_rows = admit_statement_rows(balance_rows, "TTM")
    cashflow_rows = admit_statement_rows(cashflow_rows, "TTM")

    payload = {
        "symbol": symbol.upper(),
        "income": income_rows[0].model_dump(mode="json") if income_rows else None,
        "balance": balance_rows[0].model_dump(mode="json") if balance_rows else None,
        "cash_flow": cashflow_rows[0].model_dump(mode="json") if cashflow_rows else None,
    }
    return StandardResponse(data=payload, meta=MetaData(count=1))


def _growth_rate(current: Optional[float], previous: Optional[float]) -> Optional[float]:
    if current is None or previous in (None, 0):
        return None
    if not math.isfinite(current) or not math.isfinite(previous):
        return None
    return ((current - previous) / abs(previous)) * 100

def _statement_period_kind(row: Any, default: str) -> str:
    """The row's own declared flow basis, so admission rejects a mismatch."""
    flow_basis = _statement_admission.basis_of(row, "flow_basis")
    return {
        "annual": "annual",
        "single_quarter": "single_quarter",
        "cumulative_ytd": "cumulative_ytd",
        "trailing_twelve_months": "ttm",
    }.get(str(flow_basis or "").lower(), default)

def _growth_detail(
    current: Any,
    previous: Any,
    field: str,
    *,
    period_kind: str,
    statement_type: str,
    convention: str = "absolute_prior_denominator",
) -> dict[str, Any]:
    """One growth rate, or the reason it cannot be published (#246).

    Values come from the shared statement admission, so a populated lineage
    dictionary is not itself evidence: currency, scale, consolidation, flow
    basis, issuer source and fiscal step are compared before any arithmetic.
    Reported zero, loss bases and rejected fields stay distinct.
    """
    comparison = _statement_admission.comparison_detail(
        current, previous, field,
        statement_type=statement_type, period_kind=period_kind,
    )
    current_value, previous_value = comparison["current"], comparison["previous"]
    reason = comparison["unavailable_reason"]
    value = None
    transition = None
    if reason is None:
        value = _growth_rate(current_value, previous_value)
        if previous_value == 0:
            reason = "zero_base"
        elif value is None:
            reason = "nonfinite_value"
        if previous_value < 0 < current_value:
            transition = "loss_to_profit"
        elif current_value < 0 < previous_value:
            transition = "profit_to_loss"
    detail: dict[str, Any] = {
        "value": value,
        "current": current_value,
        "previous": previous_value,
        "current_period": getattr(current, "period", None),
        "previous_period": getattr(previous, "period", None),
        "field_unavailable_reason": {
            "current": comparison["current_reason"], "previous": comparison["previous_reason"],
        },
        "transition": transition,
        # Retained for the client comparison label: a loss base is a real rate
        # with a negative denominator, not a comparable growth percentage.
        "negative_base": previous_value is not None and previous_value < 0,
        "unavailable_reason": reason,
        "basis_status": comparison["basis_status"],
        "source": comparison["source"],
        "currency": comparison["currency"],
        "value_unit": comparison["value_unit"],
        "consolidation_basis": comparison["consolidation_basis"],
        "flow_basis": comparison["flow_basis"],
        "growth_convention": convention,
    }
    return detail


@router.get("/{symbol}/growth", response_model=StandardResponse[dict[str, Any]])
@cached(ttl=3600, key_prefix="equity_growth_v2_admitted")
async def get_growth_rates(
    symbol: str,
    db: AsyncSession = Depends(get_db),
):
    symbol_upper = symbol.upper()

    annual_income_stmt = (
        select(IncomeStatement)
        .where(IncomeStatement.symbol == symbol_upper, IncomeStatement.period_type == "year",
               or_(IncomeStatement.source.is_(None), IncomeStatement.source != "issuer_report"))
        .order_by(desc(IncomeStatement.fiscal_year))
        .limit(2)
    )
    annual_balance_stmt = (
        select(BalanceSheet)
        .where(BalanceSheet.symbol == symbol_upper, BalanceSheet.period_type == "year",
               or_(BalanceSheet.source.is_(None), BalanceSheet.source != "issuer_report"))
        .order_by(desc(BalanceSheet.fiscal_year))
        .limit(2)
    )
    quarterly_income_stmt = (
        select(IncomeStatement)
        .where(IncomeStatement.symbol == symbol_upper, IncomeStatement.period_type == "quarter",
               or_(IncomeStatement.source.is_(None), IncomeStatement.source != "issuer_report"))
        .order_by(desc(IncomeStatement.fiscal_year), desc(IncomeStatement.fiscal_quarter))
        .limit(8)
    )

    # Read every persisted row through the shared restoration + admission, so a
    # disagreeing canonical, a rejected field or a conflicting fiscal identity is
    # withheld here exactly as the statement endpoints withhold it (#246).
    annual_income = [
        _statement_admission.admit_persisted_statement(row, "income", "year")
        for row in (await db.execute(annual_income_stmt)).scalars().all()
    ]
    annual_balance = [
        _statement_admission.admit_persisted_statement(row, "balance", "year")
        for row in (await db.execute(annual_balance_stmt)).scalars().all()
    ]
    quarterly_income = [
        _statement_admission.admit_persisted_statement(row, "income", "quarter")
        for row in (await db.execute(quarterly_income_stmt)).scalars().all()
    ]

    current_annual = annual_income[0] if annual_income else None
    previous_annual = annual_income[1] if len(annual_income) > 1 else None
    current_balance = annual_balance[0] if annual_balance else None
    previous_balance = annual_balance[1] if len(annual_balance) > 1 else None

    latest_quarter = quarterly_income[0] if quarterly_income else None
    same_quarter_prev_year = None
    if latest_quarter and latest_quarter.fiscal_quarter:
        comparison_stmt = (
            select(IncomeStatement)
            .where(
                IncomeStatement.symbol == symbol_upper,
                IncomeStatement.period_type == "quarter",
                IncomeStatement.fiscal_year == latest_quarter.fiscal_year - 1,
                IncomeStatement.fiscal_quarter == latest_quarter.fiscal_quarter,
                or_(IncomeStatement.source.is_(None), IncomeStatement.source != "issuer_report"),
            )
            .limit(1)
        )
        previous_quarter_row = (await db.execute(comparison_stmt)).scalar_one_or_none()
        same_quarter_prev_year = (
            _statement_admission.admit_persisted_statement(previous_quarter_row, "income", "quarter")
            if previous_quarter_row is not None else None
        )

    yoy: dict[str, Optional[float]] = {
        "revenue_growth": None,
        "earnings_growth": None,
        "eps_growth": None,
        "ebitda_growth": None,
        "asset_growth": None,
    }
    qoq: dict[str, Optional[float]] = {
        "revenue_growth": None,
        "earnings_growth": None,
        "eps_growth": None,
        "ebitda_growth": None,
    }
    comparisons: dict[str, dict[str, Any]] = {"yoy": {}, "qoq": {}}

    annual_kind = _statement_period_kind(current_annual, "annual")
    for name, field in (
        ("revenue_growth", "revenue"), ("earnings_growth", "net_income"),
        ("eps_growth", "eps"), ("ebitda_growth", "ebitda"),
    ):
        detail = _growth_detail(
            current_annual, previous_annual, field,
            period_kind=annual_kind, statement_type="income",
        )
        yoy[name] = detail["value"]
        comparisons["yoy"][name] = detail

    asset_detail = _growth_detail(
        current_balance, previous_balance, "total_assets",
        period_kind="instant", statement_type="balance",
    )
    yoy["asset_growth"] = asset_detail["value"]
    comparisons["yoy"]["asset_growth"] = asset_detail

    quarter_kind = _statement_period_kind(latest_quarter, "single_quarter")
    for name, field in (
        ("revenue_growth", "revenue"), ("earnings_growth", "net_income"),
        ("eps_growth", "eps"), ("ebitda_growth", "ebitda"),
    ):
        detail = _growth_detail(
            latest_quarter, same_quarter_prev_year, field,
            period_kind=quarter_kind, statement_type="income",
        )
        qoq[name] = detail["value"]
        comparisons["qoq"][name] = detail

    payload = {
        "symbol": symbol_upper,
        "growth_convention": "absolute_prior_denominator",
        "growth_formula": "((current - previous) / abs(previous)) * 100",
        "quarter_comparison": "same_quarter_previous_year",
        "admission_contract": "statement_admission_v1",
        "yoy": yoy,
        "qoq": qoq,
        "comparisons": comparisons,
        "as_of": {
            "annual": getattr(current_annual, "period", None),
            "quarter": getattr(latest_quarter, "period", None),
        },
    }
    return StandardResponse(data=payload, meta=MetaData(count=1))


# Re-adding missing endpoints for completeness
@router.get("/{symbol}/news", response_model=StandardResponse[List[Any]])
@cached(ttl=1800, key_prefix="company_news_v28")
async def get_company_news(symbol: str, limit: int = Query(20)):
    try:
        data = await get_company_news_rows(symbol, limit=limit)
        return StandardResponse(data=data, meta=MetaData(count=len(data)))
    except Exception as e:
        return StandardResponse(data=[], error=str(e))


def _build_event_row_from_db(item: CompanyEvent) -> dict[str, Any]:
    """Render a CompanyEvent ORM row as the wire payload returned by the
    upstream provider, so consumers don't need to branch on source."""
    payload = item.raw_data if isinstance(item.raw_data, dict) else {}
    if payload:
        try:
            normalized = VnstockCompanyEventsFetcher.transform_data(
                CompanyEventsQueryParams(symbol=item.symbol), [payload]
            )
            if normalized:
                payload = normalized[0].model_dump()
        except ProviderError:
            pass
    event_date_iso = item.event_date.isoformat() if item.event_date else None
    ex_date_iso = item.ex_date.isoformat() if item.ex_date else None
    record_date_iso = item.record_date.isoformat() if item.record_date else None
    payment_date_iso = item.payment_date.isoformat() if item.payment_date else None
    return {
        "symbol": item.symbol,
        "event_type": item.event_type,
        "event_name": payload.get("event_name") or item.event_type,
        "event_date": event_date_iso,
        "ex_date": ex_date_iso,
        "record_date": record_date_iso,
        "payment_date": payment_date_iso,
        "description": item.description,
        "value": payload.get("value") if payload.get("value") is not None else item.value,
        "action_category": payload.get("action_category"),
        "action_subtype": payload.get("action_subtype"),
        "effective_date": (
            ex_date_iso or event_date_iso or record_date_iso or payment_date_iso
        ),
        "cash_amount_per_share": payload.get("cash_amount_per_share"),
        "share_ratio": payload.get("share_ratio"),
    }


async def _load_company_events_fallback(
    db: AsyncSession, symbol: str, limit: int
) -> List[dict[str, Any]]:
    """Read persisted events, using dividends when no event rows exist."""
    rows: List[dict[str, Any]] = []
    events = (
        (
            await db.execute(
                select(CompanyEvent)
                .where(CompanyEvent.symbol == symbol)
                .order_by(desc(CompanyEvent.event_date), desc(CompanyEvent.ex_date))
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    for item in events:
        rows.append(_build_event_row_from_db(item))

    if not rows:
        dividend_rows = (
            (
                await db.execute(
                    select(Dividend)
                    .where(Dividend.symbol == symbol)
                    .order_by(desc(Dividend.exercise_date), desc(Dividend.cash_year))
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        for item in dividend_rows:
            ex_date_iso = item.exercise_date.isoformat() if item.exercise_date else None
            record_date_iso = item.record_date.isoformat() if item.record_date else None
            payment_date_iso = item.payment_date.isoformat() if item.payment_date else None
            rows.append(
                {
                    "symbol": item.symbol,
                    "event_type": "DIVIDEND",
                    "event_name": item.issue_method or "Dividend",
                    "event_date": None,
                    "ex_date": ex_date_iso,
                    "record_date": record_date_iso,
                    "payment_date": payment_date_iso,
                    "description": (item.raw_data or {}).get("description")
                    if isinstance(item.raw_data, dict)
                    else None,
                    "value": item.dividend_value,
                    "action_category": "dividend",
                    "action_subtype": item.issue_method,
                    "effective_date": ex_date_iso or record_date_iso or payment_date_iso,
                    "cash_amount_per_share": None,
                    "share_ratio": None,
                }
            )

    return rows


def _company_events_meta(symbol: str, count: int) -> MetaData:
    return MetaData(
        count=count,
        dividend_scope=RAW_DIVIDEND_SCOPE,
        dividend_history_endpoint=f"/api/v1/equity/{symbol}/dividends",
    )


@router.get("/{symbol}/events", response_model=StandardResponse[List[Any]])
@cached(ttl=3600, key_prefix="company_events_v30_unreconciled")
async def get_company_events(
    symbol: str,
    limit: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    symbol_upper = symbol.upper()
    release_read = (
        isinstance(db, AsyncSession) and not db.in_transaction()
        and not (db.new or db.dirty or db.deleted)
    )
    try:
        stored_rows = await _load_company_events_fallback(
            db=db, symbol=symbol_upper, limit=limit
        )
    except Exception as exc:
        if not release_read:
            raise
        logger.warning("Stored company events unavailable for %s: %s", symbol_upper, exc)
        stored_rows = []
    finally:
        if release_read and db.in_transaction():
            await db.rollback()
    if stored_rows:
        return StandardResponse(data=stored_rows, meta=_company_events_meta(symbol_upper, len(stored_rows)))

    try:
        data = await asyncio.wait_for(
            VnstockCompanyEventsFetcher.fetch(
                CompanyEventsQueryParams(symbol=symbol_upper, limit=limit)
            ),
            timeout=min(10, _provider_timeout_budget()),
        )
        return StandardResponse(data=data, meta=_company_events_meta(symbol_upper, len(data)))
    except Exception as exc:
        error = "Company events provider deadline exceeded" if isinstance(exc, TimeoutError) else str(exc)
        logger.warning("Company events provider failed (symbol=%s): %s", symbol_upper, error)
        return StandardResponse(data=[], meta=_company_events_meta(symbol_upper, 0), error=error)


@router.get("/{symbol}/calendar", response_model=StandardResponse[dict[str, Any]])
@cached(ttl=settings.news_retention_days * 86400, key_prefix="company_calendar_v27_unreconciled")
async def get_company_calendar(symbol: str, limit: int = Query(20, ge=1, le=100)):
    symbol_upper = symbol.upper()
    try:
        events = await VnstockCompanyEventsFetcher.fetch(
            CompanyEventsQueryParams(symbol=symbol_upper, limit=limit)
        )
        payload = {
            "symbol": symbol_upper,
            "source": "company_events",
            "message": "Upcoming company calendar events",
            "data": events,
        }
        return StandardResponse(data=payload, meta=_company_events_meta(symbol_upper, len(events)))
    except Exception as e:
        payload = {
            "symbol": symbol_upper,
            "source": "unavailable",
            "message": "Company calendar data not yet available.",
            "data": [],
        }
        return StandardResponse(data=payload, meta=_company_events_meta(symbol_upper, 0), error=str(e))


@router.get("/{symbol}/estimates", response_model=StandardResponse[dict[str, Any]])
async def get_analyst_estimates(symbol: str):
    symbol_upper = symbol.upper()
    payload = {
        "symbol": symbol_upper,
        "source": "unavailable",
        "message": "VN market analyst consensus data not yet available.",
        "data": [],
    }
    return StandardResponse(data=payload, meta=MetaData(count=0))


@router.get("/{symbol}/shareholders", response_model=StandardResponse[List[Any]])
async def get_shareholders(symbol: str, db: AsyncSession = Depends(get_db)):
    symbol_upper = symbol.upper()
    try:
        data = await asyncio.wait_for(
            VnstockShareholdersFetcher.fetch(ShareholdersQueryParams(symbol=symbol_upper)),
            timeout=_provider_timeout_budget(),
        )
        if not data:
            fallback_data = await _load_shareholders_fallback(db=db, symbol=symbol_upper)
            if fallback_data:
                return StandardResponse(
                    data=fallback_data,
                    meta=MetaData(count=len(fallback_data)),
                )
            await _schedule_critical_reinforcement(
                symbol=symbol_upper,
                endpoint="equity.shareholders",
                domains=["shareholders"],
            )
        return StandardResponse(data=data, meta=MetaData(count=len(data)))
    except BaseException as e:
        if _is_control_flow_exception(e):
            raise
        logger.warning("Shareholders endpoint failed (symbol=%s): %s", symbol_upper, e)
        fallback_data = await _load_shareholders_fallback(db=db, symbol=symbol_upper)
        if fallback_data:
            return StandardResponse(
                data=fallback_data,
                meta=MetaData(count=len(fallback_data)),
                error=str(e),
            )
        await _schedule_critical_reinforcement(
            symbol=symbol_upper,
            endpoint="equity.shareholders",
            domains=["shareholders"],
        )
        return StandardResponse(data=[], error=str(e))


@router.get("/{symbol}/officers", response_model=StandardResponse[List[Any]])
async def get_officers(symbol: str):
    try:
        data = await VnstockOfficersFetcher.fetch(OfficersQueryParams(symbol=symbol))
        return StandardResponse(data=data, meta=MetaData(count=len(data)))
    except (TimeoutError, ProviderTimeoutError):
        return StandardResponse(data=[], error="Provider request timed out")
    except Exception as exc:
        logger.warning("Officers source failed for %s: %s", symbol.upper(), exc)
        return StandardResponse(data=[], error="Provider unavailable")


def _depth_value(depth_data: Any, key: str) -> Any:
    if isinstance(depth_data, dict):
        if key in depth_data:
            return depth_data.get(key)
        camel_key = re.sub(r"_([a-z])", lambda match: match.group(1).upper(), key)
        return depth_data.get(camel_key)
    return getattr(depth_data, key, None)


def _normalize_orderbook_entries(depth_data: Any) -> List[dict[str, Any]]:
    entries: List[dict[str, Any]] = []

    def _meaningful_price(value: Any) -> bool:
        price = _coerce_optional_float(value)
        return price is not None and math.isfinite(price) and price > 0

    for level in range(1, 4):
        bid_level = _depth_value(depth_data, f"bid_{level}")
        ask_level = _depth_value(depth_data, f"ask_{level}")

        bid_price = _depth_value(bid_level, "price") if bid_level else None
        ask_price = _depth_value(ask_level, "price") if ask_level else None
        bid_vol = _depth_value(bid_level, "volume") if bid_level else None
        ask_vol = _depth_value(ask_level, "volume") if ask_level else None
        # Use a positivity check, not "is not None": a literal 0 is missing.
        price = bid_price if _meaningful_price(bid_price) else ask_price
        if not _meaningful_price(price):
            price = None

        if any(value is not None for value in (price, bid_vol, ask_vol)):
            entries.append(
                {
                    "level": level,
                    "price": _coerce_optional_float(price),
                    "bid_vol": _finite_depth_number(bid_vol),
                    "ask_vol": _finite_depth_number(ask_vol),
                }
            )

    raw_levels = _depth_value(depth_data, "raw_levels") or []
    if entries or not raw_levels:
        return entries

    for row in raw_levels[:10]:
        bid_price = row.get("bidPrice1") or row.get("bid1")
        ask_price = row.get("offerPrice1") or row.get("askPrice1") or row.get("ask1")
        bid_vol = row.get("bidVol1") or row.get("bidVolume1") or row.get("buyVol")
        ask_vol = row.get("offerVol1") or row.get("askVolume1") or row.get("sellVol")
        price = bid_price if _meaningful_price(bid_price) else ask_price
        if not _meaningful_price(price):
            price = None

        if any(value is not None for value in (price, bid_vol, ask_vol)):
            entries.append(
                {
                    "level": len(entries) + 1,
                    "price": _coerce_optional_float(price),
                    "bid_vol": _finite_depth_number(bid_vol),
                    "ask_vol": _finite_depth_number(ask_vol),
                }
            )

    return entries


# QA-v3 T2 / v4 T2: Some HOSE/SSI/KBS provider responses transmit bid/ask prices
# in raw VND (e.g. 25_000) while VNIBB's display convention is "VND thousands"
# (e.g. 25.0). When that happens every level shows up ~1000x the real
# market price.
#
# We canonicalize at the API boundary by absolute scale: any HOSE/HNX/UPCOM
# stock trading in display units lives in the [0.5, 1000] thousand-VND range.
# If we see any level price >= 1000, the entire payload (entries' prices,
# last_price, totals) is in raw VND and we divide every numeric price by
# 1000 together so internal relationships stay intact.
_ORDERBOOK_RAW_VND_THRESHOLD = 1000.0


def _looks_raw_vnd(value: Any) -> bool:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return False
    return f >= _ORDERBOOK_RAW_VND_THRESHOLD


def _scale_price(value: Any, factor: float) -> Any:
    if value is None:
        return None
    try:
        return float(value) * factor
    except (TypeError, ValueError):
        return value


def _normalize_orderbook_units(payload: dict[str, Any]) -> dict[str, Any]:
    """Apply HOSE display-unit normalization (raw VND -> VND thousands)
    when the provider response is in the wrong scale.

    Detection is by absolute scale, not ratio against `last_price` (which
    has historically been unreliable - sometimes also raw VND, sometimes
    display VND). If ANY level price is >= 1000, the whole payload is raw.
    Returns the payload unchanged when no anomaly detected.
    """

    entries = payload.get("entries") or []
    if not entries:
        return payload

    # Decide once for the whole payload.
    raw_signal = any(_looks_raw_vnd(e.get("price")) for e in entries if isinstance(e, dict))
    if not raw_signal:
        # last_price might still be raw; if so, fix only it.
        if _looks_raw_vnd(payload.get("last_price")):
            payload = {**payload, "last_price": _scale_price(payload.get("last_price"), 0.001)}
        if _looks_raw_vnd(payload.get("reference_price")):
            payload = {
                **payload,
                "reference_price": _scale_price(payload.get("reference_price"), 0.001),
            }
        return payload

    factor = 0.001
    new_entries: List[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            new_entries.append(entry)
            continue
        new_entries.append({**entry, "price": _scale_price(entry.get("price"), factor)})

    payload = {
        **payload,
        "entries": new_entries,
        "last_price": _scale_price(payload.get("last_price"), factor),
        "reference_price": _scale_price(payload.get("reference_price"), factor),
        "unit_corrected": True,
    }
    logger.info(
        "Orderbook payload rescaled raw VND -> thousand VND for %s",
        payload.get("symbol"),
    )
    return payload



def _finite_depth_number(value: Any) -> float | None:
    number = _coerce_optional_float(value)
    return number if number is not None and math.isfinite(number) else None

def _orderbook_payload_has_prices(payload: dict[str, Any]) -> bool:
    return any(
        isinstance(entry, dict) and (price := _finite_depth_number(entry.get("price"))) is not None and price > 0
        for entry in payload.get("entries") or []
    )


# Depth acquisition receipts travel with the payload so consumers can tell an
# explicit empty batch from a fetch that never observed anything. Only pass
# them through when the source actually carries them; never infer a store
# outcome that the writer did not record.
_DEPTH_RECEIPT_KEYS = (
    "current_depth",
    "latest_session_status",
    "observed_at",
    "timestamp_meaning",
    "price_unit",
    "volume_unit",
    "sql_depth",
    "mongo_depth",
)


def _is_explicit_empty_depth_batch(payload: dict[str, Any] | None) -> bool:
    if not isinstance(payload, dict):
        return False
    if payload.get("latest_session_status") == "empty":
        return True
    receipt = payload.get("current_depth")
    return isinstance(receipt, dict) and receipt.get("status") == "empty"


def _apply_orderbook_reference_price(
    payload: dict[str, Any],
    reference_price: Any,
) -> dict[str, Any]:
    price = _coerce_optional_float(reference_price)
    if price is None or not math.isfinite(price) or price <= 0:
        return payload

    priced_entries: list[dict[str, Any]] = []
    for entry in payload.get("entries") or []:
        if not isinstance(entry, dict):
            continue
        entry_price = _coerce_optional_float(entry.get("price"))
        priced_entries.append(
            entry
            if entry_price is not None and entry_price > 0
            else {**entry, "price": price, "price_status": "reference"}
        )

    if not priced_entries:
        return payload

    last_price = _coerce_optional_float(payload.get("last_price"))
    if last_price is None or last_price <= 0:
        last_price = price

    return _normalize_orderbook_units(
        {
            **payload,
            "entries": priced_entries,
            "last_price": last_price,
            "reference_price": price,
            "price_source": "latest_price",
        }
    )


def _build_orderbook_payload(
    symbol: str,
    depth_data: Any,
    *,
    snapshot_time: str | None = None,
) -> dict[str, Any]:
    cached_entries = depth_data.get("entries") if isinstance(depth_data, dict) else None
    entries = (
        cached_entries
        if isinstance(cached_entries, list) and cached_entries
        else _normalize_orderbook_entries(depth_data)
    )
    payload = {
        "symbol": symbol.upper(),
        "entries": entries,
        "total_bid_volume": _finite_depth_number(_depth_value(depth_data, "total_bid_volume")),
        "total_ask_volume": _finite_depth_number(_depth_value(depth_data, "total_ask_volume")),
        "last_price": _finite_depth_number(_depth_value(depth_data, "last_price")),
        "last_volume": _finite_depth_number(_depth_value(depth_data, "last_volume")),
        "snapshot_time": snapshot_time,
    }
    for key in _DEPTH_RECEIPT_KEYS:
        if isinstance(depth_data, dict):
            if key in depth_data:
                payload[key] = depth_data[key]
        else:
            value = getattr(depth_data, key, None)
            if value is not None:
                payload[key] = value
    return _normalize_orderbook_units(payload)


def _build_orderbook_payload_from_snapshot(snapshot: OrderbookSnapshot) -> dict[str, Any]:
    payload = _build_orderbook_payload(
        snapshot.symbol,
        snapshot.price_depth or {},
        snapshot_time=snapshot.snapshot_time.isoformat(),
    )
    if payload.get("entries") or _is_explicit_empty_depth_batch(payload):
        return payload

    entries: List[dict[str, Any]] = []
    for level in range(1, 4):
        bid_price = getattr(snapshot, f"bid{level}_price")
        ask_price = getattr(snapshot, f"ask{level}_price")
        bid_volume = getattr(snapshot, f"bid{level}_volume")
        ask_volume = getattr(snapshot, f"ask{level}_volume")
        # Same fallback semantics as _normalize_orderbook_entries: a literal
        # 0 price is "missing", not a real price.
        try:
            has_bid = bid_price is not None and float(bid_price) > 0
        except (TypeError, ValueError):
            has_bid = False
        price = bid_price if has_bid else ask_price
        try:
            if price is not None and float(price) <= 0:
                price = None
        except (TypeError, ValueError):
            price = None
        if any(value is not None for value in (price, bid_volume, ask_volume)):
            entries.append(
                {
                    "level": level,
                    "price": price,
                    "bid_vol": bid_volume,
                    "ask_vol": ask_volume,
                }
            )

    payload["entries"] = entries
    payload["total_bid_volume"] = snapshot.total_bid_volume
    payload["total_ask_volume"] = snapshot.total_ask_volume
    return payload


async def _load_cached_orderbook_payload(symbol: str) -> dict[str, Any] | None:
    cache_key = build_cache_key("vnibb", "orderbook", "latest", symbol.upper())
    try:
        cached = await redis_client.get_json(cache_key)
    except Exception:
        return None

    if not isinstance(cached, dict):
        return None

    payload = _build_orderbook_payload(
        symbol,
        cached,
        snapshot_time=_pick_optional_text(cached.get("snapshot_time"), cached.get("cached_at")),
    )
    if payload.get("entries") and _orderbook_payload_has_prices(payload):
        return payload
    if _is_explicit_empty_depth_batch(payload):
        return payload
    return None


async def _load_orderbook_snapshot_from_db(
    db: AsyncSession,
    symbol: str,
) -> dict[str, Any] | None:
    result = await db.execute(
        select(OrderbookSnapshot)
        .where(OrderbookSnapshot.symbol == symbol.upper())
        .order_by(desc(OrderbookSnapshot.snapshot_time))
        .limit(1)
    )
    snapshot = result.scalar_one_or_none()
    if snapshot is None:
        return None
    return _build_orderbook_payload_from_snapshot(snapshot)


async def _cache_orderbook_payload(symbol: str, payload: dict[str, Any]) -> None:
    snapshot_time = (
        _pick_optional_text(payload.get("snapshot_time")) or datetime.utcnow().isoformat()
    )
    trade_date = str(snapshot_time)[:10]

    latest_key = build_cache_key("vnibb", "orderbook", "latest", symbol.upper())
    daily_key = build_cache_key("vnibb", "orderbook", "daily", symbol.upper(), trade_date)

    try:
        await redis_client.set_json(latest_key, payload, ttl=CACHE_TTL_ORDERBOOK)
        await redis_client.set_json(daily_key, payload, ttl=CACHE_TTL_ORDERBOOK_DAILY)
    except Exception:
        return


async def _get_orderbook_payload(
    symbol: str, db: AsyncSession,
) -> tuple[dict[str, Any], FeedStatus, str | None, Delivery]:
    cached_payload = await _load_cached_orderbook_payload(symbol)
    if cached_payload is not None:
        status = "empty" if _is_explicit_empty_depth_batch(cached_payload) else "available"
        return cached_payload, status, None, "cache"

    payload: dict[str, Any] = {"symbol": symbol, "entries": []}
    try:
        if not settings.orderbook_enabled:
            raise ProviderError("Depth disabled", provider="vnstock", capability="price_depth_unavailable")
        depth = await asyncio.wait_for(
            VnstockPriceDepthFetcher.fetch(symbol=symbol, source=settings.vnstock_source), timeout=30,
        )
        payload = _build_orderbook_payload(symbol, depth, snapshot_time=datetime.now(UTC).isoformat())
    except Exception as exc:
        status, error = provider_feed_failure(exc)
    else:
        if _orderbook_payload_has_prices(payload):
            await _cache_orderbook_payload(symbol, payload)
            return payload, "available", None, "provider"
        status, error = (
            ("empty", None) if _is_explicit_empty_depth_batch(payload)
            or (_depth_value(depth, "raw_levels") == [] and not payload["entries"])
            else ("unusable", FEED_ERROR_COPY["unusable"])
        )

    try:
        snapshot = await _load_orderbook_snapshot_from_db(db, symbol)
        if snapshot is not None and (_orderbook_payload_has_prices(snapshot) or _is_explicit_empty_depth_batch(snapshot)):
            return snapshot, status, error, "retained"
        if status == "unusable" and payload["entries"]:
            reference = _apply_orderbook_reference_price(payload, await _get_latest_price(db, symbol))
            if _orderbook_payload_has_prices(reference):
                return reference, status, error, "reference"
    except Exception as exc:
        logger.warning("Retained depth read failed for %s: %s", symbol, type(exc).__name__)
        await db.rollback()
    return {**payload, "entries": [], "price_source": "unavailable"}, status, error, "provider"


@router.get("/{symbol}/orderbook", response_model=StandardResponse[dict[str, Any]])
async def get_orderbook(symbol: str, db: AsyncSession = Depends(get_db)):
    return await get_price_depth(symbol, db)


@router.get("/{symbol}/price-depth", response_model=StandardResponse[dict[str, Any]])
async def get_price_depth(symbol: str, db: AsyncSession = Depends(get_db)):
    symbol = symbol.strip().upper()
    payload, status, error, delivery = await _get_orderbook_payload(symbol, db)
    now = datetime.now(UTC)
    session = intraday_market_session(now)
    receipt = payload.get("current_depth")
    evidence = receipt if isinstance(receipt, dict) else {}
    source_as_of = None if delivery == "reference" else depth_observation(
        payload.get("observed_at") or evidence.get("observed_at"),
        evidence.get("timestamp_meaning") or payload.get("timestamp_meaning"),
        now=now,
    )
    fallback = delivery in {"retained", "reference"}
    snapshot_at = observation_time(payload.get("snapshot_time"), naive_tz=UTC)
    provider = f"vnstock:{settings.vnstock_source}"
    feed = intraday_feed(
        status,
        requested_source=provider,
        source={"cache": "orderbook_cache", "retained": "postgres:orderbook_snapshots",
                "reference": "retained_close"}.get(delivery, provider),
        source_as_of=source_as_of,
        fetched_at=now,
        snapshot_at=snapshot_at.isoformat() if snapshot_at else None,
        delivery=delivery,
        fallback=fallback,
    )
    return StandardResponse(
        data={**payload, "is_stale": fallback, "market_status": session["state"]},
        meta=MetaData(count=len(payload["entries"]), last_data_date=source_as_of, feed=feed, market_session=session),
        error=error,
    )


async def _qualified_zero_trade_window(db: AsyncSession, symbol: str, now: datetime) -> CoveredTradeWindow | None:
    current_date = now.astimezone(ZoneInfo(settings.vn_timezone)).date()
    if expected_market_session(now=now) != current_date:
        return None
    snapshot = (await db.execute(select(ScreenerSnapshot).where(
        ScreenerSnapshot.symbol == symbol, ScreenerSnapshot.snapshot_date == current_date,
    ))).scalar_one_or_none()
    if snapshot is None or snapshot_session_coverage(snapshot, current_date, now) != "no_trade":
        return None

    # SQL stores ICT wall clocks. Check the whole session independently of the response page.
    start = datetime.combine(current_date, time.min)
    conflict = await db.scalar(select(IntradayTrade.id).where(
        IntradayTrade.symbol == symbol,
        IntradayTrade.trade_time >= start,
        IntradayTrade.trade_time < start + timedelta(days=1),
    ).limit(1))
    if conflict is not None:
        return None

    mongo = get_mongo_market_data_service()
    # The service's disabled/unconfigured state is a standalone SQL deployment.
    # An enabled read failure instead propagates to the caller without admitting zero.
    if mongo.enabled and await mongo.tape_session_has_retained_trades(symbol, current_date, now=now):
        return None
    return {"session_date": current_date.isoformat(), "trade_count": 0, "basis": "vietcap_board"}


async def _load_retained_intraday_trades(db: AsyncSession, symbol: str, limit: int) -> list[IntradayTradeData]:
    records = await db.execute(select(IntradayTrade).where(IntradayTrade.symbol == symbol)
                               .order_by(IntradayTrade.trade_time.desc(), IntradayTrade.id.desc()).limit(limit))
    market_tz = ZoneInfo(settings.vn_timezone)
    return [
        IntradayTradeData(
            symbol=row.symbol, time=row.trade_time.replace(tzinfo=market_tz).isoformat(),
            price=row.price, volume=row.volume, match_type=row.match_type,
        )
        for row in records.scalars() if math.isfinite(row.price) and row.price > 0 and row.volume >= 0
    ]


@router.get("/{symbol}/intraday", response_model=StandardResponse[List[IntradayTradeData]])
async def get_intraday(
    symbol: str,
    limit: int = Query(200, ge=1, le=1000),
    db: AsyncSession = Depends(get_db),
):
    symbol = symbol.strip().upper()
    provider_limit = min(limit, INTRADAY_PROVIDER_LIMIT)
    data = []
    error = None
    status: FeedStatus
    try:
        data = await asyncio.wait_for(
            VnstockIntradayFetcher.fetch(IntradayQueryParams(symbol=symbol, limit=provider_limit)), timeout=30,
        )
        status = "available" if data else "empty"
    except Exception as exc:
        status, error = provider_feed_failure(exc)

    now = datetime.now(UTC)
    covered_window = None
    retained = False
    if not data:
        try:
            data = await _load_retained_intraday_trades(db, symbol, limit)
            if status == "empty":
                covered_window = await _qualified_zero_trade_window(db, symbol, now)
                if covered_window:
                    data = []
        except Exception as exc:
            logger.warning("Retained trade read failed for %s: %s", symbol, type(exc).__name__)
            await db.rollback()
        retained = bool(data)

    as_of = covered_window["session_date"] if covered_window else latest_trade_observation(
        (trade.time for trade in data), now=now,
    )
    provider = f"vnstock:{settings.vnstock_source}"
    return StandardResponse(
        data=data,
        meta=MetaData(
            count=len(data), limit=limit, symbol=symbol, provider_limit=provider_limit, last_data_date=as_of,
            market_session=intraday_market_session(now),
            feed=intraday_feed(
                status, requested_source=provider,
                source="postgres:intraday_trades" if retained else "vietcap:board" if covered_window else provider,
                source_as_of=as_of, fetched_at=now,
                delivery="retained" if retained or covered_window else "provider",
                fallback=retained, covered_window=covered_window,
            ),
        ),
        error=error,
    )


@router.get(
    "/{symbol}/transaction-flow",
    response_model=StandardResponse[TransactionFlowPayload],
)
@cached(ttl=120, key_prefix="transaction_flow_v3")
async def get_transaction_flow(
    symbol: str,
    days: int = Query(30, ge=5, le=90),
    db: AsyncSession = Depends(get_db),
):
    symbol_upper = symbol.upper()

    flow_result = await db.execute(
        select(OrderFlowDaily)
        .where(OrderFlowDaily.symbol == symbol_upper)
        .order_by(desc(OrderFlowDaily.trade_date))
        .limit(days)
    )
    flow_rows = list(reversed(flow_result.scalars().all()))

    if not flow_rows:
        return StandardResponse(
            data=TransactionFlowPayload(
                symbol=symbol_upper,
                days=days,
                scopes=["total", "domestic", "foreign", "proprietary"],
                modes=["value", "volume"],
                note="Observed flow is the acquired sample; session totals and domestic derivation require verified full-session coverage.",
                data=[],
            ),
            meta=MetaData(count=0, symbol=symbol_upper),
        )

    trade_dates = [row.trade_date for row in flow_rows]

    foreign_result = await db.execute(
        select(ForeignTrading).where(
            ForeignTrading.symbol == symbol_upper,
            ForeignTrading.trade_date.in_(trade_dates),
        )
    )
    foreign_map = {row.trade_date: row for row in foreign_result.scalars().all()}

    price_result = await db.execute(
        select(StockPrice).where(
            StockPrice.symbol == symbol_upper,
            StockPrice.interval == "1D",
            StockPrice.time.in_(trade_dates),
        )
    )
    price_map = {row.time: row for row in price_result.scalars().all()}

    def _finite_float(value: Any) -> Optional[float]:
        parsed = _coerce_optional_float(value)
        return parsed if parsed is not None and math.isfinite(parsed) else None

    def _finite_int(value: Any) -> Optional[int]:
        parsed = _finite_float(value)
        return int(parsed) if parsed is not None else None

    def _first_finite(*values: Any) -> Optional[float]:
        for value in values:
            parsed = _finite_float(value)
            if parsed is not None:
                return parsed
        return None

    points: List[TransactionFlowPoint] = []
    for row in flow_rows:
        price_row = price_map.get(row.trade_date)
        foreign_row = foreign_map.get(row.trade_date)
        coverage = row.coverage if isinstance(row.coverage, dict) else None
        full_session = bool(
            coverage
            and coverage.get("scope") == "full_session"
            and coverage.get("completed_session") is True
        )
        flow_scope = "full_session" if full_session else (
            "sampled" if coverage and coverage.get("scope") == "sampled" else "unknown"
        )

        price_value = _finite_float(None if price_row is None else price_row.close)
        total_buy_value = _finite_float(row.buy_value)
        total_sell_value = _finite_float(row.sell_value)
        total_net_value = _finite_float(row.net_value)
        if total_net_value is None and total_buy_value is not None and total_sell_value is not None:
            total_net_value = _finite_float(total_buy_value - total_sell_value)

        total_buy_volume = _finite_int(row.buy_volume)
        total_sell_volume = _finite_int(row.sell_volume)
        total_net_volume = _finite_int(row.net_volume)
        if (
            total_net_volume is None
            and total_buy_volume is not None
            and total_sell_volume is not None
        ):
            total_net_volume = _finite_int(total_buy_volume - total_sell_volume)
        observed_gross_value = (
            total_buy_value + total_sell_value
            if total_buy_value is not None and total_sell_value is not None else None
        )
        observed_volume = (
            total_buy_volume + total_sell_volume
            if total_buy_volume is not None and total_sell_volume is not None else None
        )

        foreign_net_volume = _finite_int(
            row.foreign_net_volume
            if row.foreign_net_volume is not None
            else (None if foreign_row is None else foreign_row.net_volume)
        )
        foreign_net_value = _first_finite(
            None if foreign_row is None else foreign_row.net_value,
            (
                None
                if foreign_net_volume is None or price_value in (None, 0)
                else foreign_net_volume * price_value
            ),
        )

        proprietary_net_volume = _finite_int(row.proprietary_net_volume)
        proprietary_net_value = _finite_float(
            None
            if proprietary_net_volume is None or price_value in (None, 0)
            else proprietary_net_volume * price_value
        )

        domestic_net_volume = None
        if (
            full_session
            and total_net_volume is not None
            and foreign_net_volume is not None
            and proprietary_net_volume is not None
        ):
            domestic_net_volume = _finite_int(
                total_net_volume - foreign_net_volume - proprietary_net_volume
            )

        domestic_net_value = None
        if (
            full_session
            and total_net_value is not None
            and foreign_net_value is not None
            and proprietary_net_value is not None
        ):
            domestic_net_value = _finite_float(
                total_net_value - foreign_net_value - proprietary_net_value
            )

        points.append(
            TransactionFlowPoint(
                date=row.trade_date.isoformat(),
                price=price_value,
                flow_scope=flow_scope,
                coverage=coverage,
                observed_buy_value=total_buy_value,
                observed_sell_value=total_sell_value,
                observed_gross_value=observed_gross_value,
                observed_net_value=total_net_value,
                observed_buy_volume=total_buy_volume,
                observed_sell_volume=total_sell_volume,
                observed_volume=observed_volume,
                observed_net_volume=total_net_volume,
                total_buy_value=total_buy_value if full_session else None,
                total_sell_value=total_sell_value if full_session else None,
                total_gross_value=observed_gross_value if full_session else None,
                total_net_value=total_net_value if full_session else None,
                total_buy_volume=total_buy_volume if full_session else None,
                total_sell_volume=total_sell_volume if full_session else None,
                total_volume=observed_volume if full_session else None,
                total_net_volume=total_net_volume if full_session else None,
                foreign_net_value=foreign_net_value,
                foreign_net_volume=foreign_net_volume,
                proprietary_net_value=proprietary_net_value,
                proprietary_net_volume=proprietary_net_volume,
                domestic_net_value=domestic_net_value,
                domestic_net_volume=domestic_net_volume,
                big_order_count=_coerce_optional_int(row.big_order_count),
                block_trade_count=_coerce_optional_int(row.block_trade_count),
            )
        )

    payload = TransactionFlowPayload(
        symbol=symbol_upper,
        days=days,
        scopes=["total", "domestic", "foreign", "proprietary"],
        modes=["value", "volume"],
        note="Observed flow is the acquired sample; session totals and domestic derivation require verified full-session coverage.",
        data=points,
    )
    last_data_date = points[-1].date if points else None
    return StandardResponse(
        data=payload,
        meta=MetaData(count=len(points), symbol=symbol_upper, last_data_date=last_data_date),
    )


async def _load_foreign_trading_fallback(
    db: AsyncSession,
    symbol: str,
    limit: int,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
) -> list[ForeignTradingData]:
    statement = (
        select(ForeignTrading)
        .where(ForeignTrading.symbol == symbol.upper())
        .order_by(ForeignTrading.trade_date.desc())
    )
    if start_date is None and end_date is None:
        statement = statement.limit(limit)
    if start_date is not None:
        statement = statement.where(ForeignTrading.trade_date >= start_date)
    if end_date is not None:
        statement = statement.where(ForeignTrading.trade_date <= end_date)
    result = await db.execute(statement)
    rows = result.scalars().all()
    return [
        ForeignTradingData(
            symbol=row.symbol,
            date=row.trade_date.isoformat() if row.trade_date else None,
            buy_volume=float(row.buy_volume) if row.buy_volume is not None else None,
            sell_volume=float(row.sell_volume) if row.sell_volume is not None else None,
            buy_value=row.buy_value,
            sell_value=row.sell_value,
            net_volume=float(row.net_volume) if row.net_volume is not None else None,
            net_value=row.net_value,
        )
        for row in rows
    ]


@router.get("/{symbol}/foreign-trading", response_model=StandardResponse[List[Any]])
async def get_foreign_trading(
    symbol: str,
    limit: int = Query(60, ge=1, le=365),
    sessions: Optional[int] = Query(
        None,
        ge=1,
        le=260,
        description=(
            "Market sessions requested, counted back from the latest expected "
            "session. Omit to read the latest retained rows."
        ),
    ),
    window_contract: Optional[Literal["sessions-v2"]] = Query(
        None, description="Opt in to versioned session-window coverage metadata."
    ),
    db: AsyncSession = Depends(get_db),
):
    """Foreign flow for an explicit market-session window.

    A row count is not a calendar window: retained history can be sparse, so a
    window is qualified against exchange sessions and the response discloses
    the requested and observed ranges, gaps and the last validated session
    (#249). Rows dated on a weekend or closure are excluded rather than summed,
    and rows whose buy/sell volumes are unknown never become zero.
    """
    symbol_upper = symbol.upper()
    if sessions and window_contract != "sessions-v2":
        # Legacy consumers infer completeness from row counts, ignoring calendar
        # certification. Never expose a session packet they could sum as 20D.
        warning = "session-window coverage requires window_contract=sessions-v2"
        return StandardResponse(
            data=[],
            meta=MetaData(count=0, symbol=symbol_upper, window_contract="sessions", warnings=[warning]),
            error=warning,
        )
    provider_limit = provider_row_limit(sessions, limit)
    provider_error: str | None = None
    provider_rows: list[ForeignTradingData] = []
    try:
        provider_rows = await asyncio.wait_for(
            VnstockForeignTradingFetcher.fetch(
                ForeignTradingQueryParams(symbol=symbol_upper, limit=provider_limit)
            ),
            timeout=30,
        )
    except (asyncio.TimeoutError, ProviderTimeoutError):
        provider_error = "live foreign trading feed timed out"
    except Exception as exc:  # provider failure must not hide retained rows
        logger.warning("Live foreign trading feed failed for %s: %s", symbol_upper, exc)
        provider_error = "live foreign trading feed unavailable"

    checked_at = datetime.now(UTC)
    market_time = checked_at.astimezone(ZoneInfo(settings.vn_timezone))
    selection_cutoff = market_time.date()
    if market_time.time() < time.fromisoformat(settings.intraday_market_close):
        selection_cutoff -= timedelta(days=1)
    expected_session = expected_market_session(now=checked_at)
    closure = verified_market_closure(now=checked_at, latest_session=expected_session)
    if closure and not foreign_flow_calendar_verified(
        expected_session,
        datetime.fromisoformat(closure["valid_until"]).astimezone(
            ZoneInfo(settings.vn_timezone)
        ).date(),
    ):
        closure = None
    window_start: date | None = None
    window_end: date | None = None
    if sessions:
        requested_days = requested_session_dates(sessions, end=expected_session)
        window_start, window_end = requested_days[0], requested_days[-1]

    # Each source is read at the window's own size: a 120/250-session window
    # must not be truncated to the default 60-row limit before the merge. The
    # row limit is applied once, after dedupe, and only to unwindowed reads.
    retained = await _load_foreign_trading_fallback(
        db,
        symbol_upper,
        max(limit, sessions or 0),
        start_date=window_start,
        end_date=window_end,
    )
    coverage = build_foreign_flow_coverage(
        [*provider_rows, *retained],
        requested_sessions=sessions,
        start_date=window_start,
        end_date=window_end,
        selection_cutoff=selection_cutoff,
        row_limit=None if sessions else limit,
        primary_source_count=len(provider_rows),
    )

    live_feed_empty = provider_error is None and not provider_rows
    warnings: list[str] = list(coverage.warnings)
    if provider_error:
        warnings.insert(
            0,
            provider_error + ("; using cached database fallback" if retained else ""),
        )
    elif live_feed_empty and retained:
        # A live feed that answers with no rows is degradation, not evidence
        # that the retained sessions are live (#249).
        warnings.insert(
            0,
            "Live foreign trading feed returned no rows; using cached database fallback.",
        )
    if sessions and sessions > PROVIDER_ROW_CAP:
        warnings.append(
            f"the live feed caps a request at {PROVIDER_ROW_CAP} rows; "
            f"{sessions}-session coverage relies on retained history"
        )
    # The envelope and meta carry the same degradation record: a consumer that
    # keeps rows must still see why the window is partial (#249).
    coverage.warnings = warnings

    return StandardResponse(
        data=coverage.rows,
        meta=MetaData(
            count=len(coverage.rows),
            symbol=symbol_upper,
            last_data_date=(
                coverage.last_validated_session.isoformat()
                if coverage.last_validated_session
                else None
            ),
            latest_closed_session=closure,
            **coverage.meta(),
        ),
        error="; ".join(warnings) if warnings else None,
    )


@router.get("/{symbol}/subsidiaries", response_model=StandardResponse[List[Any]])
async def get_subsidiaries(symbol: str):
    try:
        data = await asyncio.wait_for(
            VnstockSubsidiariesFetcher.fetch(SubsidiariesQueryParams(symbol=symbol.upper())),
            timeout=30,
        )
        return StandardResponse(data=data, meta=MetaData(count=len(data)))
    except (TimeoutError, ProviderTimeoutError):
        return StandardResponse(data=[], error="Provider request timed out")
    except Exception as exc:
        logger.warning("Subsidiaries source failed for %s: %s", symbol.upper(), exc)
        return StandardResponse(data=[], error="Provider unavailable")


@router.get("/{symbol}/trading-stats", response_model=StandardResponse[Any])
async def get_trading_stats(symbol: str, db: AsyncSession = Depends(get_db)):
    symbol_upper = symbol.upper()

    async def _hydrate_range(data: Optional[TradingStatsData]) -> Optional[TradingStatsData]:
        computed_high, computed_low = await _compute_rolling_high_low(
            db, symbol_upper, trading_days=252
        )

        if data is None:
            if computed_high is None and computed_low is None:
                return None
            return TradingStatsData(
                symbol=symbol_upper, high_52w=computed_high, low_52w=computed_low
            )

        updates: dict[str, Any] = {}
        if data.high_52w is None and computed_high is not None:
            updates["high_52w"] = computed_high
        if data.low_52w is None and computed_low is not None:
            updates["low_52w"] = computed_low

        return data.model_copy(update=updates) if updates else data

    try:
        data = await asyncio.wait_for(
            VnstockTradingStatsFetcher.fetch(symbol=symbol_upper), timeout=30
        )
        data = await _hydrate_range(data)
        return StandardResponse(data=data, meta=MetaData(count=1 if data else 0))
    except (asyncio.TimeoutError, ProviderTimeoutError):
        fallback = await _hydrate_range(None)
        return StandardResponse(
            data=fallback,
            meta=MetaData(count=1 if fallback else 0),
            error="Request timed out",
        )
    except Exception as e:
        fallback = await _hydrate_range(None)
        return StandardResponse(
            data=fallback,
            meta=MetaData(count=1 if fallback else 0),
            error=str(e),
        )


@router.get("/{symbol}/rating", response_model=StandardResponse[Any])
async def get_rating(symbol: str):
    try:
        data = await asyncio.wait_for(
            VnstockGeneralRatingFetcher.fetch(symbol=symbol.upper()),
            timeout=30,
        )
        return StandardResponse(data=data, meta=MetaData(count=1 if data else 0))
    except (asyncio.TimeoutError, ProviderTimeoutError):
        return StandardResponse(data=None, error="Request timed out")
    except Exception as e:
        return StandardResponse(data=None, error=str(e))


@router.get("/{symbol}/financial-ratios", response_model=StandardResponse[List[FinancialRatioData]])
@router.get("/{symbol}/ratios", response_model=StandardResponse[List[FinancialRatioData]])
# Keep prior scale-guessed responses out of the certified-unit serving path.
@cached(ttl=86400, key_prefix="ratios_v12_provider_deadline")
async def get_financial_ratios(
    symbol: str,
    period: Literal["year", "quarter", "Q", "FY", "Q1", "Q2", "Q3", "Q4", "TTM"] = "year",
    db: AsyncSession = Depends(get_db),
):
    symbol_upper = symbol.upper()
    normalized_period = "year" if period in {"year", "FY"} else "quarter"
    owns_read_transaction = not db.in_transaction() and not (db.new or db.dirty or db.deleted)
    latest_price_time = (
        await db.execute(
            select(func.max(StockPrice.time)).where(
                StockPrice.symbol == symbol_upper,
                StockPrice.interval == "1D",
            )
        )
    ).scalar_one_or_none()
    meta_kwargs = {
        "symbol": symbol_upper,
        "last_data_date": _serialize_meta_datetime(latest_price_time),
    }
    if str(period or "").strip().upper() == "TTM":
        # Ratio TTM is unsupported: no provider supplies it, and the removed helper
        # fabricated one by summing EPS/DPS and inheriting stale values for the rest.
        # State the unsupported period explicitly rather than returning that row
        # (issues #101/#106).
        return StandardResponse(
            data=[],
            meta=MetaData(count=0, **meta_kwargs),
            error="TTM ratios are not supported: no source supplies a certified four-quarter ratio basis.",
        )
    primary_error: Exception | None = None
    mongo_ratio_rows: List[FinancialRatioData] = []
    try:
        mongo_ratio_rows = await _load_mongo_financial_ratio_rows(symbol_upper, period, limit=80)
        # Percent-only here, before merging: `_merge_ratio_rows` reads a present
        # `ratio_units` key as "this source has evidence", so fraction cells stay
        # untouched until the single final admission pass.
        from vnibb.core.ratio_units import PERCENT_RATIO_FIELDS
        for item in mongo_ratio_rows:
            for metric in ("revenue_growth", "earnings_growth"):
                value = getattr(item, metric)
                if value is not None and not math.isfinite(value):
                    setattr(item, metric, None)
                    item.ratio_units.pop(metric, None)
            for metric in PERCENT_RATIO_FIELDS:
                if item.ratio_units.get(metric) != "percent":
                    if getattr(item, metric) is not None:
                        item.ratio_units[metric] = "unknown"
                    setattr(item, metric, None)
        if mongo_ratio_rows and all(
            any(evidence.get("source") == "vietcap" for evidence in row.provider_evidence)
            and _ratio_has_metric_value(row) for row in mongo_ratio_rows
        ):
            # The early return skips the final gate, so admit here too; the
            # rows feeding `_merge_ratio_rows` stay untouched on purpose.
            return StandardResponse(
                data=[admit_ratio_units(item) for item in mongo_ratio_rows],
                meta=MetaData(count=len(mongo_ratio_rows), data_points=len(mongo_ratio_rows), **meta_kwargs),
            )
    except Exception as exc:
        primary_error = exc
        logger.warning("IQ ratio read failed for %s: %s", symbol_upper, exc)
    db_ratio_rows: List[FinancialRatioData] = []
    provider_ratio_rows: List[FinancialRatioData] = []
    provider_error: Exception | None = None
    can_enrich = True
    support_rows = {
        StatementType.INCOME.value: [],
        StatementType.BALANCE.value: [],
        StatementType.CASHFLOW.value: [],
    }


    try:
        stmt = (
            select(FinancialRatio)
            .where(
                FinancialRatio.symbol == symbol_upper,
                FinancialRatio.period_type == normalized_period,
                or_(FinancialRatio.source.is_(None), FinancialRatio.source != "issuer_report"),
            )
            .order_by(desc(FinancialRatio.fiscal_year), desc(FinancialRatio.fiscal_quarter))
        )
        result = await db.execute(stmt)
        rows = result.scalars().all()
        if rows:
            db_ratio_rows = [_to_ratio_data(row) for row in rows]
    except Exception as db_error:
        logger.warning(f"Ratio DB lookup failed for {symbol_upper}: {db_error}")


    latest_statement_period_key = await _get_latest_statement_period_key(
        db,
        symbol_upper,
        normalized_period,
    )
    latest_ratio_period_key = _latest_ratio_period_key(db_ratio_rows + mongo_ratio_rows)
    statements_are_newer = latest_statement_period_key > latest_ratio_period_key


    should_fetch_provider = (
        not db_ratio_rows
        or normalized_period == "quarter"
        or statements_are_newer
    )
    if should_fetch_provider:
        try:
            async with asyncio.timeout(min(10, _provider_timeout_budget())):
                if normalized_period == "quarter" or statements_are_newer:
                    support_rows = await _load_ratio_statement_support(
                        db=db,
                        symbol=symbol_upper,
                        period=normalized_period,
                        limit=40 if normalized_period == "quarter" else 20,
                    )
                provider_ratio_rows = await VnstockFinancialRatiosFetcher.fetch(
                    FinancialRatiosQueryParams(symbol=symbol_upper, period=normalized_period)
                )
        except Exception as exc:
            provider_error = exc
            can_enrich = False
            if owns_read_transaction and db.in_transaction():
                try:
                    await db.rollback()
                    can_enrich = True
                except Exception as rollback_error:
                    logger.warning("Ratio read recovery failed for %s: %s", symbol_upper, rollback_error)
            logger.warning("Provider ratio fetch failed for %s: %s", symbol_upper, exc)

    acquisition_error = None
    if provider_error is not None:
        acquisition_error = (
            "Financial ratio provider deadline exceeded"
            if isinstance(provider_error, (TimeoutError, ProviderTimeoutError))
            else "Financial ratio provider unavailable"
        )
    elif primary_error is not None:
        acquisition_error = "IQ financial source unavailable"

    for rows in (provider_ratio_rows, db_ratio_rows):
        for item in rows:
            for metric in ("revenue_growth", "earnings_growth"):
                value = getattr(item, metric)
                if value is not None and not math.isfinite(value):
                    setattr(item, metric, None)
                    item.ratio_units.pop(metric, None)

    data = _merge_ratio_row_collections(
        provider_ratio_rows,
        _merge_ratio_row_collections(mongo_ratio_rows, db_ratio_rows),
    )
    if not data:
        data = mongo_ratio_rows or db_ratio_rows or provider_ratio_rows
    if not data:
        data = _build_placeholder_ratio_rows_from_support(
            symbol_upper,
            support_rows.get(StatementType.INCOME.value, []),
            support_rows.get(StatementType.BALANCE.value, []),
            support_rows.get(StatementType.CASHFLOW.value, []),
        )

    if data:
        if can_enrich:
            data = await _enrich_missing_ratio_metrics(
                symbol=symbol_upper,
                period=normalized_period,
                rows=data,
                db=db,
                income_support_rows=support_rows.get(StatementType.INCOME.value),
                balance_support_rows=support_rows.get(StatementType.BALANCE.value),
                cashflow_support_rows=support_rows.get(StatementType.CASHFLOW.value),
            )
        else:
            for item in data:
                item.interest_coverage = None
                # Classification cannot be read safely; withhold fields that may not apply.
                _apply_bank_ratio_normalization(item)
        data = [item for item in data if VALID_RATIO_PERIOD_RE.match(str(item.period or ""))]
        data = _dedupe_ratio_rows(data)
        data = _filter_ratio_rows_for_period(data, period)
        # Covers percent and fraction fields; idempotent, so rows admitted
        # earlier in this request are already stamped `percent`.
        data = [admit_ratio_units(item) for item in data]
        usable_data = [item for item in data if _ratio_has_metric_value(item)]
        payload = usable_data if usable_data else data
        if payload:
            # Compute coverage hint: earliest period with at least one
            # profitability/liquidity ratio populated. Pre-2020 KBS
            # rows usually only have valuation ratios (pe/pb/ps/ev_*),
            # so we tell the UI when "full" ratios actually start.
            # (QA-v2 F1 — surface coverage instead of misleading nulls.)
            full_coverage_periods: List[str] = []
            for item in payload:
                if (
                    item.roe is not None
                    or item.roa is not None
                    or getattr(item, "current_ratio", None) is not None
                    or getattr(item, "net_margin", None) is not None
                ):
                    period_str = str(item.period or "").strip()
                    if period_str:
                        full_coverage_periods.append(period_str)
            coverage_starts = (
                min(full_coverage_periods, key=_ratio_period_sort_key)
                if full_coverage_periods
                else None
            )
            return StandardResponse(
                data=payload,
                meta=MetaData(
                    count=len(payload),
                    data_points=len(payload),
                    full_ratio_coverage_starts=coverage_starts,
                    **meta_kwargs,
                ),
                error=acquisition_error,
            )

    await _schedule_critical_reinforcement(
        symbol=symbol_upper,
        endpoint="equity.ratios",
        domains=["ratios"],
    )
    return StandardResponse(data=[], error=acquisition_error)


@router.get("/{symbol}/ratios/history", response_model=StandardResponse[List[dict[str, Any]]])
async def get_ratio_history(
    symbol: str,
    ratios: str = Query("pe,pb,ps", description="Comma-separated ratio keys"),
    period: Literal["year", "quarter"] = Query("year"),
    limit: int = Query(20, ge=1, le=60),
    db: AsyncSession = Depends(get_db),
):
    ratio_list = [r.strip() for r in ratios.split(",") if r.strip()]
    if not ratio_list:
        ratio_list = ["pe", "pb", "ps"]
    stored_errors: list[str] = []

    try:
        data = await _load_mongo_financial_ratio_rows(symbol.upper(), period, limit=limit)
    except Exception as exc:
        stored_errors.append("Mongo")
        logger.warning("Stored Mongo ratio history unavailable for %s: %s", symbol.upper(), exc)
        data = []
    if not data:
        release_read = (
            not db.in_transaction() and not (db.new or db.dirty or db.deleted)
        )
        try:
            stored = (await db.execute(
                select(FinancialRatio)
                .where(
                    FinancialRatio.symbol == symbol.upper(),
                    FinancialRatio.period_type == period,
                    or_(FinancialRatio.source.is_(None), FinancialRatio.source != "issuer_report"),
                )
                .order_by(desc(FinancialRatio.fiscal_year), desc(FinancialRatio.fiscal_quarter))
                .limit(limit)
            )).scalars().all()
            data = _filter_ratio_rows_for_period(
                _dedupe_ratio_rows([_to_ratio_data(item) for item in stored]), period
            )
        except Exception as exc:
            if not release_read:
                raise
            stored_errors.append("SQL")
            logger.warning("Stored SQL ratio history unavailable for %s: %s", symbol.upper(), exc)
        finally:
            if release_read and db.in_transaction():
                await db.rollback()
    if not data and stored_errors:
        return StandardResponse(
            data=[], meta=MetaData(count=0),
            error="Financial ratio history stored source unavailable: " + "; ".join(stored_errors),
        )
    warnings = ["Retained ratio history freshness and completeness are unverified."]
    if stored_errors:
        warnings.append("Retained ratio history stored source unavailable: " + "; ".join(stored_errors))
    try:
        rows: List[dict[str, Any]] = []
        for item in data:
            # Admit through the shared site so `fcf_yield`/`ocf_sales` cannot
            # publish an undeclared magnitude here either; idempotent for rows
            # that already passed a gate upstream.
            admitted = admit_ratio_units(item)
            row: dict[str, Any] = {"period": admitted.period or ""}
            for key in ratio_list:
                row[key] = getattr(admitted, key, None) if key in ADMITTED_RATIO_FIELDS else admitted_ratio_value(
                    getattr(admitted, key, None), key, ratio_units=admitted.ratio_units,
                )
            rows.append(row)

        rows = sorted(rows, key=lambda r: _ratio_period_sort_key(str(r.get("period", ""))))
        return StandardResponse(
            data=rows[:limit], meta=MetaData(count=min(len(rows), limit), warnings=warnings),
        )
    except Exception as exc:
        logger.warning("Stored ratio history could not be processed for %s: %s", symbol.upper(), exc)
        return StandardResponse(data=[], error="Financial ratio history retained data unavailable")


@router.get("/{symbol}/metrics/history", response_model=MetricsHistoryResponse)
@cached(ttl=3600, key_prefix="metrics_history_v2_certified")
async def get_metrics_history(
    symbol: str,
    days: int = Query(30, ge=1, le=3650),
    metrics: str = Query("roe,roa,pe_ratio,pb_ratio"),
    period: Literal["year", "quarter"] = Query("year"),
    db: AsyncSession = Depends(get_db),
) -> MetricsHistoryResponse:
    metrics_list = [m.strip() for m in metrics.split(",") if m.strip()]
    include_all = not metrics_list
    symbol_upper = symbol.upper()
    start_date = date.today() - timedelta(days=days)

    def build_series_from_rows(rows: List[Any], metric_key: str, attr: str) -> List[Optional[float]]:
        if not (include_all or metric_key in metrics_list):
            return []
        return [
            _coerce_optional_float(admitted_ratio_value(
                getattr(row, attr, None), metric_key,
                ratio_units=(row.extended_metrics or {}).get("ratio_units"),
            ))
            for row in rows
        ]

    try:
        from vnibb.models.screener import ScreenerSnapshot

        stmt = (
            select(ScreenerSnapshot)
            .where(
                ScreenerSnapshot.symbol == symbol_upper,
                ScreenerSnapshot.snapshot_date >= start_date,
            )
            .order_by(ScreenerSnapshot.snapshot_date.asc())
        )
        res = await db.execute(stmt)
        rows = res.scalars().all()
        if rows:
            periods = [r.snapshot_date.isoformat() for r in rows]
            return MetricsHistoryResponse(
                symbol=symbol_upper,
                periods=periods,
                roe=build_series_from_rows(rows, "roe", "roe"),
                roa=build_series_from_rows(rows, "roa", "roa"),
                pe_ratio=build_series_from_rows(rows, "pe_ratio", "pe"),
                pb_ratio=build_series_from_rows(rows, "pb_ratio", "pb"),
            )

        fallback_stmt = (
            select(ScreenerSnapshot)
            .where(ScreenerSnapshot.symbol == symbol_upper)
            .order_by(ScreenerSnapshot.snapshot_date.desc())
            .limit(30)
        )
        fallback_res = await db.execute(fallback_stmt)
        fallback_rows = list(reversed(fallback_res.scalars().all()))
        if fallback_rows:
            periods = [r.snapshot_date.isoformat() for r in fallback_rows]
            return MetricsHistoryResponse(
                symbol=symbol_upper,
                periods=periods,
                roe=build_series_from_rows(fallback_rows, "roe", "roe"),
                roa=build_series_from_rows(fallback_rows, "roa", "roa"),
                pe_ratio=build_series_from_rows(fallback_rows, "pe_ratio", "pe"),
                pb_ratio=build_series_from_rows(fallback_rows, "pb_ratio", "pb"),
            )
    except Exception as e:
        logger.warning(f"Metrics history DB lookup failed for {symbol_upper}: {e}")

    try:
        data = await VnstockFinancialRatiosFetcher.fetch(
            FinancialRatiosQueryParams(symbol=symbol_upper, period=period)
        )
    except Exception:
        data = []

    if not data:
        return MetricsHistoryResponse(symbol=symbol_upper)

    ordered = list(reversed(data))
    periods = [r.period or "" for r in ordered]

    def build_series(metric_key: str, attr: str) -> List[Optional[float]]:
        if not (include_all or metric_key in metrics_list):
            return []
        return [
            _coerce_optional_float(admitted_ratio_value(
                getattr(row, attr, None), metric_key, ratio_units=getattr(row, "ratio_units", None),
            ))
            for row in ordered
        ]

    return MetricsHistoryResponse(
        symbol=symbol_upper,
        periods=periods,
        roe=build_series("roe", "roe"),
        roa=build_series("roa", "roa"),
        pe_ratio=build_series("pe_ratio", "pe"),
        pb_ratio=build_series("pb_ratio", "pb"),
    )


@router.get(
    "/{symbol}/income-statement", response_model=StandardResponse[List[FinancialStatementData]]
)
@cached(ttl=86400, key_prefix="income_statement_v7_final_admission")
async def get_income_statement(
    symbol: str,
    period: Literal[
        "year", "quarter", "Q", "FY", "Q1", "Q2", "Q3", "Q4", "TTM", "ttm"
    ] = Query("year"),
    limit: int = Query(20, ge=1, le=80),
    db: AsyncSession = Depends(get_db),
):
    symbol_upper = symbol.upper()
    last_data_date = await _get_model_last_updated(db, IncomeStatement, symbol_upper)
    try:
        data = await get_financials_with_ttm(
            symbol=symbol,
            statement_type=StatementType.INCOME.value,
            period=period,
            limit=limit,
        )
        fallback_data = await _load_financial_statement_fallback(
            db=db,
            symbol=symbol,
            statement_type=StatementType.INCOME.value,
            period=period,
            limit=limit,
        )
        fy_legacy_primary = str(period).upper() in {"FY", "YEAR"} and bool(fallback_data)
        if fy_legacy_primary:
            # #104: the legacy annual row is primary and the provider row fills gaps.
            data = _merge_financial_statement_rows(fallback_data, data)
        if not data:
            data = fallback_data
        elif not fy_legacy_primary:
            # For FY `fallback_data` is already primary above, so merging it again
            # would apply the same rows twice.
            data = _merge_financial_statement_rows(data, fallback_data)
        data = _enrich_financial_statement_rows(data)
        data = await _cross_fill_income_statement_rows(
            db=db,
            symbol=symbol,
            period=period,
            limit=limit,
            rows=data,
        )
        data = await _enrich_income_eps_from_ratios(
            symbol=symbol_upper,
            period=period,
            rows=data,
            db=db,
        )
        # Return the admitted rows, not the pre-admission ones. Enrichment and
        # cross-fill add values after `admit_statement_rows` has run, so copying
        # back only EPS let SG&A survive with `currency=null` and
        # `value_unit=null` while revenue and net income were withheld (#206).
        admitted_rows = _final_statement_admission(data, period)
        return StandardResponse(
            data=admitted_rows,
            meta=MetaData(count=len(admitted_rows), last_data_date=last_data_date),
        )
    except BaseException as e:
        if _is_control_flow_exception(e):
            raise
        try:
            fallback_data = await _load_financial_statement_fallback(
                db=db,
                symbol=symbol,
                statement_type=StatementType.INCOME.value,
                period=period,
                limit=limit,
            )
            fallback_data = _enrich_financial_statement_rows(fallback_data)
            fallback_data = await _cross_fill_income_statement_rows(
                db=db,
                symbol=symbol,
                period=period,
                limit=limit,
                rows=fallback_data,
            )
            fallback_data = await _enrich_income_eps_from_ratios(
                symbol=symbol_upper,
                period=period,
                rows=fallback_data,
                db=db,
            )
            admitted_rows = _final_statement_admission(fallback_data, period)
            if admitted_rows:
                return StandardResponse(
                    data=admitted_rows,
                    meta=MetaData(count=len(admitted_rows), last_data_date=last_data_date),
                )
        except Exception:
            pass
        return StandardResponse(data=[], error=str(e))


@router.get(
    "/{symbol}/balance-sheet", response_model=StandardResponse[List[FinancialStatementData]]
)
@cached(ttl=86400, key_prefix="balance_sheet_v6_final_admission")
async def get_balance_sheet(
    symbol: str,
    period: Literal[
        "year", "quarter", "Q", "FY", "Q1", "Q2", "Q3", "Q4", "TTM", "ttm"
    ] = Query("year"),
    limit: int = Query(20, ge=1, le=80),
    db: AsyncSession = Depends(get_db),
):
    last_data_date = await _get_model_last_updated(db, BalanceSheet, symbol)
    try:
        data = await get_financials_with_ttm(
            symbol=symbol,
            statement_type=StatementType.BALANCE.value,
            period=period,
            limit=limit,
        )
        fallback_data = await _load_financial_statement_fallback(
            db=db,
            symbol=symbol,
            statement_type=StatementType.BALANCE.value,
            period=period,
            limit=limit,
        )
        if data:
            data = _merge_financial_statement_rows(data, fallback_data)
        else:
            data = fallback_data
        data = _enrich_financial_statement_rows(data)
        # #206: enrichment fills from `raw_data` after admission, so its output
        # is gated again. Without this, a metric admission withheld came back
        # with no unit evidence behind it.
        return StandardResponse(
            data=_final_statement_admission(data, period),
            meta=MetaData(count=len(data), last_data_date=last_data_date),
        )
    except BaseException as e:
        if _is_control_flow_exception(e):
            raise
        try:
            fallback_data = await _load_financial_statement_fallback(
                db=db,
                symbol=symbol,
                statement_type=StatementType.BALANCE.value,
                period=period,
                limit=limit,
            )
            if fallback_data:
                fallback_data = _enrich_financial_statement_rows(fallback_data)
                return StandardResponse(
                    data=_final_statement_admission(fallback_data, period),
                    meta=MetaData(count=len(fallback_data), last_data_date=last_data_date),
                )
        except Exception:
            pass
        return StandardResponse(data=[], error=str(e))


@router.get("/{symbol}/cash-flow", response_model=StandardResponse[List[FinancialStatementData]])
@cached(ttl=86400, key_prefix="cash_flow_v6_final_admission")
async def get_cash_flow(
    symbol: str,
    period: Literal[
        "year", "quarter", "Q", "FY", "Q1", "Q2", "Q3", "Q4", "TTM", "ttm"
    ] = Query("year"),
    limit: int = Query(20, ge=1, le=80),
    db: AsyncSession = Depends(get_db),
):
    last_data_date = await _get_model_last_updated(db, CashFlow, symbol)
    try:
        data = await get_financials_with_ttm(
            symbol=symbol,
            statement_type=StatementType.CASHFLOW.value,
            period=period,
            limit=limit,
        )
        fallback_data = await _load_financial_statement_fallback(
            db=db,
            symbol=symbol,
            statement_type=StatementType.CASHFLOW.value,
            period=period,
            limit=limit,
        )
        if data:
            data = _merge_financial_statement_rows(data, fallback_data)
        else:
            data = fallback_data
        data = _enrich_financial_statement_rows(data)
        # #206: same final gate as the balance sheet, for the same reason.
        return StandardResponse(
            data=_final_statement_admission(data, period),
            meta=MetaData(count=len(data), last_data_date=last_data_date),
        )
    except BaseException as e:
        if _is_control_flow_exception(e):
            raise
        try:
            fallback_data = await _load_financial_statement_fallback(
                db=db,
                symbol=symbol,
                statement_type=StatementType.CASHFLOW.value,
                period=period,
                limit=limit,
            )
            if fallback_data:
                fallback_data = _enrich_financial_statement_rows(fallback_data)
                return StandardResponse(
                    data=_final_statement_admission(fallback_data, period),
                    meta=MetaData(count=len(fallback_data), last_data_date=last_data_date),
                )
        except Exception:
            pass
        return StandardResponse(data=[], error=str(e))


class DividendHistoryMeta(MetaData):
    coverage: DividendCoverage


class DividendHistoryResponse(StandardResponse[list[DividendDistribution]]):
    meta: DividendHistoryMeta


@router.get("/{symbol}/dividends", response_model=DividendHistoryResponse)
async def get_dividends(
    symbol: str,
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
) -> DividendHistoryResponse:
    """Read retained dividend observations, not a complete payout history.

    No provider fallback: its lossy projection cannot establish payout and
    date basis. Action dates are not source freshness or proof of payment.
    """
    symbol = symbol.strip().upper()
    try:
        history = await load_dividend_history(db, symbol, limit)
    except Exception:
        logger.exception("Failed to read retained dividend history for %s", symbol)
        return DividendHistoryResponse(
            data=[],
            meta=DividendHistoryMeta(count=0, limit=limit, coverage=DividendCoverage()),
            error="Unable to read retained dividend observations",
        )
    return DividendHistoryResponse(
        data=history.rows,
        meta=DividendHistoryMeta(count=len(history.rows), limit=limit, coverage=history.coverage),
    )


@router.get("/{symbol}/ownership", response_model=StandardResponse[List[Any]])
async def get_ownership(symbol: str):
    try:
        data = await VnstockOwnershipFetcher.fetch(symbol=symbol.upper())
        return StandardResponse(data=data, meta=MetaData(count=len(data)))
    except Exception as e:
        return StandardResponse(data=[], error=str(e))
