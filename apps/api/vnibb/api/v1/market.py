"""
Market API Endpoints

Provides endpoints for:
- Market heatmap data (treemap visualization)
- Sector aggregations
- Market overview statistics
"""

import asyncio
import logging
import re
import time
import unicodedata
from functools import wraps
from datetime import UTC, date, datetime, time as market_time, timedelta
from types import SimpleNamespace
from typing import Any, Dict, List, Literal, Optional
from collections import defaultdict
from zoneinfo import ZoneInfo

import httpx
import numpy as np
import pandas as pd
from bs4 import BeautifulSoup
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, or_, text

from vnibb.core.config import settings
from vnibb.core.database import async_session_maker, get_db
from vnibb.core.market_cap import resolve_market_cap
from vnibb.core.price_units import persisted_price_record, screener_price_record
from vnibb.core.ratio_units import admitted_ratio_value
from vnibb.core.vn_sectors import VN_SECTORS
from vnibb.providers.vnstock.equity_screener import (
    VnstockScreenerFetcher,
    StockScreenerParams,
)
from vnibb.providers.vnstock.market_overview import (
    VnstockMarketOverviewFetcher,
    MarketOverviewQueryParams,
)
from vnibb.providers.vnstock.top_movers import VnstockTopMoversFetcher
from vnibb.core.cache import cached
from vnibb.core.exceptions import ProviderError, ProviderTimeoutError
from vnibb.models.company import Company
from vnibb.models.financials import IncomeStatement
from vnibb.models.screener import ScreenerSnapshot
from vnibb.models.stock import Stock, StockIndex, StockPrice
from vnibb.models.sync_status import SyncStatus
from vnibb.models.trading import FinancialRatio, ForeignTrading, OrderFlowDaily
from vnibb.services.cache_manager import CacheManager, snapshot_session_coverage
from vnibb.services.data_quality import latest_market_business_day
from vnibb.services.market_session import (
    expected_market_session,
    market_session_date,
    market_sessions_are_adjacent,
)
from vnibb.services.sector_service import SectorService
from vnibb.services.mongo_market_data_service import get_mongo_market_data_service
from vnibb.providers import market_data
from vnibb.api.v1.market_heatmap import (
    HeatmapGroupBuilder,
    HeatmapGroupConfig,
    HeatmapRowTools,
    HeatmapSectorBuilder,
    build_heatmap_groups,
    build_heatmap_sectors,
    enrich_heatmap_rows,
    filter_heatmap_rows_by_exchange,
    heatmap_symbols as collect_heatmap_symbols,
    normalize_heatmap_rows,
    resolve_hnx30_symbols,
)


router = APIRouter()
logger = logging.getLogger(__name__)


class ForeignFlowRow(BaseModel):
    symbol: str
    net_volume: int | None = None
    net_value: float | None = None
    observations: int
    settlement_dates: list[date]


class ForeignFlowBreadth(BaseModel):
    positive: int
    negative: int
    flat: int


class ForeignFlowLeaderboardResponse(BaseModel):
    trade_date: date | None = None
    requested_metric: Literal["net_volume", "net_value"]
    requested_window: Literal["1D", "5D", "20D"]
    metric_unit: Literal["shares", "provider_native_value"]
    available_settlement_dates: int
    window_coverage: str
    settlement_dates: list[date]
    source: str
    source_precedence: list[str]
    freshness: str
    fallback_used: bool
    universe_symbols: int
    symbols_covered: int
    symbols_unavailable: int
    available_fields: list[Literal["net_volume", "net_value"]]
    breadth: ForeignFlowBreadth
    top_net_buy: list[ForeignFlowRow]
    top_net_sell: list[ForeignFlowRow]


async def _load_completed_foreign_settlement_dates(
    db: AsyncSession,
    limit: int,
) -> list[date]:
    sync_rows = (
        await db.execute(
            select(SyncStatus.additional_data, SyncStatus.error_count)
            .where(
                SyncStatus.sync_type == "daily_trading",
                SyncStatus.status == "completed",
            )
            .order_by(SyncStatus.completed_at.desc(), SyncStatus.id.desc())
                .limit(max(100, limit))
        )
    ).all()
    settlement_dates: list[date] = []
    for payload, error_count in sync_rows:
        if not isinstance(payload, dict) or error_count != 0:
            continue
        stage_stats = payload.get("stage_stats")
        foreign_stats = stage_stats.get("foreign_trading") if isinstance(stage_stats, dict) else None
        success = foreign_stats.get("success") if isinstance(foreign_stats, dict) else None
        errors = foreign_stats.get("errors") if isinstance(foreign_stats, dict) else None
        total = foreign_stats.get("total") if isinstance(foreign_stats, dict) else None
        if (
            not isinstance(success, (int, float))
            or not isinstance(errors, (int, float))
            or not isinstance(total, (int, float))
            or success <= 0
            or errors != 0
            or success != total
        ):
            continue
        raw_date = payload.get("trade_date")
        try:
            settlement_date = raw_date if isinstance(raw_date, date) else date.fromisoformat(str(raw_date))
        except (TypeError, ValueError):
            continue
        if settlement_date in settlement_dates:
            continue
        settlement_dates.append(settlement_date)
        if len(settlement_dates) >= limit:
            break
    return settlement_dates


class HeatmapStock(BaseModel):
    """Individual stock data for heatmap visualization."""

    symbol: str
    name: str
    sector: str
    industry: Optional[str] = None
    market_cap: float | None = None
    market_cap_provenance: dict[str, Any]
    size_value: float
    price: float
    change: float | None = None  # Absolute price change
    change_pct: float | None = None  # Percentage change
    volume: Optional[float] = None
    trade_date: str | None = None
    session_date: str | None = None
    session_status: str | None = None
    session_source: str | None = None
    session_scope: str | None = None

class SectorGroup(BaseModel):
    """Aggregated sector data for heatmap."""

    sector: str
    stocks: List[HeatmapStock]
    total_market_cap: float | None = None
    total_size_value: float
    cap_count: int
    avg_change_pct: float | None = None
    stock_count: int


class HeatmapResponse(BaseModel):
    """API response for heatmap data."""

    count: int
    group_by: str
    color_metric: str
    size_metric: str
    sectors: List[SectorGroup]
    cached: bool = False
    updated_at: Optional[str] = None
    price_updated_at: Optional[str] = None
    constituents_as_of: Optional[str] = None
    constituents_stale: bool = False
    partial: bool = False


class IndustryBubblePoint(BaseModel):
    symbol: str
    name: str
    sector: str
    industry: Optional[str] = None
    x: float
    y: float
    size: float
    price: Optional[float] = None
    change_pct: Optional[float] = None
    color: str
    market_cap: float | None = None
    market_cap_provenance: dict[str, Any]
    is_reference: bool = False


class IndustryBubbleSectorAverage(BaseModel):
    x: Optional[float] = None
    y: Optional[float] = None


class IndustryBubbleResponse(BaseModel):
    sector: str
    reference_symbol: str
    x_metric: str
    y_metric: str
    size_metric: str
    top_n: int
    sector_average: IndustryBubbleSectorAverage
    sector_point_count: int
    displayed_point_count: int
    data: List[IndustryBubblePoint]
    updated_at: Optional[str] = None


class SectorBoardStock(BaseModel):
    symbol: str
    price: Optional[float] = None
    change_pct: Optional[float] = None
    volume: Optional[float] = None
    market_cap: Optional[float] = None
    market_cap_provenance: dict[str, Any]
    color: str


class SectorBoardSector(BaseModel):
    name: str
    change_pct: float | None
    constituent_count: int
    displayed_count: int
    stocks: List[SectorBoardStock]


class SectorBoardResponse(BaseModel):
    market_summary: Dict[str, dict[str, Any]]
    sectors: List[SectorBoardSector]
    sort_by: str
    limit_per_sector: int
    updated_at: Optional[str] = None


class MoneyFlowTrailPoint(BaseModel):
    date: str
    s_trend: Optional[float] = None
    s_strength: Optional[float] = None


class MoneyFlowTrendStock(BaseModel):
    symbol: str
    name: Optional[str] = None
    sector: Optional[str] = None
    price: Optional[float] = None
    change_pct: Optional[float] = None
    s_trend: Optional[float] = None
    s_strength: Optional[float] = None
    quadrant: str
    color: str
    trail: List[MoneyFlowTrailPoint]


class MoneyFlowTrendResponse(BaseModel):
    timeframe: str
    benchmark: str
    center: List[float]
    reference_symbol: Optional[str] = None
    sector: Optional[str] = None
    stocks: List[MoneyFlowTrendStock]
    updated_at: Optional[str] = None


class MarketIndicesResponse(BaseModel):
    count: int
    data: List[dict[str, Any]]
    updated_at: Optional[str] = None
    source: Optional[str] = None
    error: Optional[str] = None


class MarketTopMoversResponse(BaseModel):
    type: str
    index: str
    count: int
    data: List[dict[str, Any]]
    updated_at: Optional[str] = None
    error: Optional[str] = None
    is_last_session: bool = False
    session_label: Optional[str] = None
    source: str | None = None
    is_stale: bool | None = None


class MarketSectorPerformanceResponse(BaseModel):
    count: int
    data: List[dict[str, Any]]
    error: Optional[str] = None


class MarketBreadthExchangeData(BaseModel):
    exchange: str
    total: int
    advancers: int
    decliners: int
    unchanged: int
    unknown_change: int = 0
    ad_ratio: Optional[float] = None
    pct_above_sma20: Optional[float] = None
    pct_above_sma50: Optional[float] = None
    new_highs_52w: int = 0
    new_lows_52w: int = 0


class MarketBreadthResponse(BaseModel):
    count: int
    data: List[MarketBreadthExchangeData]
    updated_at: Optional[str] = None
    error: Optional[str] = None


class EarningsSeasonItem(BaseModel):
    symbol: str
    name: str
    exchange: Optional[str] = None
    period: str
    updated_at: Optional[str] = None
    revenue: Optional[float] = None
    net_income: Optional[float] = None
    eps: Optional[float] = None
    gross_margin: Optional[float] = None
    revenue_yoy: Optional[float] = None
    earnings_yoy: Optional[float] = None
    gross_margin_delta: Optional[float] = None
    score: Optional[float] = None
    signal: str


class EarningsSeasonResponse(BaseModel):
    count: int
    season: Optional[str] = None
    data: List[EarningsSeasonItem]
    updated_at: Optional[str] = None
    error: Optional[str] = None


class WorldIndicesResponse(BaseModel):
    count: int
    data: List[dict[str, Any]]
    source: str
    error: Optional[str] = None


class ForexRatesResponse(BaseModel):
    count: int
    data: List[dict[str, Any]]
    source: str
    error: Optional[str] = None


class CommoditiesResponse(BaseModel):
    count: int
    data: List[dict[str, Any]]
    source: str
    error: Optional[str] = None


class ResearchRssItem(BaseModel):
    title: str
    url: str
    published_at: Optional[str] = None
    description: Optional[str] = None


class ResearchRssFeedResponse(BaseModel):
    source: str
    count: int
    data: List[ResearchRssItem]
    fetched_at: str
    error: Optional[str] = None


RSS_FEED_URLS: dict[str, list[str]] = {
    # CafeF frequently challenges bots/crawlers with a captcha page.
    # Keep multiple candidates and fail gracefully when blocked.
    "cafef": [
        "https://cafef.vn/rss/chung-khoan.rss",
        "https://cafef.vn/Ajax/RssLinkNew.ashx?CatID=18831",
    ],
    "vietstock": ["https://vietstock.vn/rss/chung-khoan.rss"],
    "vnexpress": ["https://vnexpress.net/rss/kinh-doanh/chung-khoan.rss"],
}

WORLD_INDEX_FALLBACK_TIMEOUT_SECONDS = 5
HEATMAP_FETCH_TIMEOUT_SECONDS = 8
MARKET_PROVIDER_TIMEOUT_SECONDS = 8
MARKET_ROUTE_TIMEOUT_SECONDS = 12
MARKET_YAHOO_TIMEOUT_SECONDS = 2
_market_provider_jobs: dict[tuple, asyncio.Task] = {}
TOP_MOVER_TYPES = {"gainer", "loser", "volume", "value"}
MARKET_INDEX_ORDER = ("VNINDEX", "VN30", "HNX", "UPCOM")
MARKET_INDEX_ALIASES = {
    "VNINDEX": "VNINDEX",
    "VN-INDEX": "VNINDEX",
    "VN30": "VN30",
    "HNX": "HNX",
    "HNXINDEX": "HNX",
    "HNX-INDEX": "HNX",
    "UPCOM": "UPCOM",
    "UPCOMINDEX": "UPCOM",
    "UPCOM-INDEX": "UPCOM",
}
MARKET_INDEX_MIN_EXPECTED_VALUE = {
    "VNINDEX": 100.0,
    "VN30": 100.0,
    "HNX": 10.0,
    "UPCOM": 10.0,
}
YAHOO_MARKET_INDEX_SYMBOLS = {
    "VNINDEX": "^VNINDEX.VN",
}
YAHOO_WORLD_INDEX_SYMBOLS: list[tuple[str, str]] = [
    ("^DJI", "Dow Jones"),
    ("^GSPC", "S&P 500"),
    ("^IXIC", "Nasdaq Composite"),
    ("^N225", "Nikkei 225"),
    ("^HSI", "Hang Seng"),
    ("^FTSE", "FTSE 100"),
    ("^GDAXI", "DAX"),
    ("^STOXX50E", "Euro Stoxx 50"),
]
YAHOO_COMMODITY_SYMBOLS: list[tuple[str, str]] = [
    ("GC=F", "Gold Futures"),
    ("SI=F", "Silver Futures"),
    ("CL=F", "WTI Crude Oil"),
    ("BZ=F", "Brent Crude Oil"),
    ("NG=F", "Natural Gas"),
    ("HG=F", "Copper Futures"),
]
YAHOO_FINANCE_QUOTE_URL = "https://query1.finance.yahoo.com/v7/finance/quote"
YAHOO_FINANCE_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
TOP_MOVER_TYPE_ALIASES = {
    "gainers": "gainer",
    "losers": "loser",
}
TOP_MOVER_INDEX_EXCHANGE = {
    "VNINDEX": {"HOSE", "HSX"},
    "HNX": {"HNX"},
}
SECTOR_CLASSIFICATION_IDS = [
    sector_id for sector_id in VN_SECTORS.keys() if sector_id not in {"vn30"}
]

INDUSTRY_TO_SECTOR_ID: dict[str, str] = {
    "Ngân hàng": "banking",
    "Chứng khoán": "securities",
    "Bất động sản": "real_estate",
    "Vật liệu xây dựng": "construction_materials",
    "Bán lẻ": "retail",
    "Thực phẩm - Đồ uống": "food",
    "Sản xuất thực phẩm": "food",
    "Bia và đồ uống": "food",
    "Công nghệ và thông tin": "technology",
    "Bảo hiểm": "insurance",
    "SX Nhựa - Hóa chất": "chemicals_fertilizer",
    "Hóa chất": "chemicals_fertilizer",
    "Thiết bị điện": "power_energy",
    "Vận tải - kho bãi": "port_logistics",
    "Vận tải": "port_logistics",
    "Chế biến Thủy sản": "seafood",
    "Xây dựng": "public_investment",
    "Tiện ích": "power_energy",
    "SX Phụ trợ": "construction_materials",
    "Khai khoáng": "oil_gas",
    "Dịch vụ lưu trú, ăn uống, giải trí": "aviation_tourism",
    "Du lịch & Giải trí": "aviation_tourism",
    "SX Hàng gia dụng": "textile",
    "Hàng cá nhân": "textile",
    "Kim loại": "steel",
    "Bán buôn": "retail",
    "Tư vấn & Hỗ trợ Kinh doanh": "public_investment",
    "Xây dựng và Vật liệu": "construction_materials",
    "Nước & Khí đốt": "water_plastic",
    "Viễn thông cố định": "technology",
    "Viễn thông di động": "technology",
    "Dược phẩm": "pharma_healthcare",
    "Chăm sóc sức khỏe": "pharma_healthcare",
    "Thiết bị và Dịch vụ Y tế": "pharma_healthcare",
    "Sản xuất & Phân phối Điện": "power_energy",
    "Thiết bị, Dịch vụ và Phân phối Dầu khí": "oil_gas",
    "Điện tử & Thiết bị điện": "power_energy",
    "Lâm nghiệp và Giấy": "sugar_wood_paper",
    "Ô tô và phụ tùng": "auto_parts",
    "SX Thiết bị, máy móc": "power_energy",
    "Công nghiệp nặng": "steel",
    "Tài chính khác": "securities",
    "Bảo hiểm phi nhân thọ": "insurance",
    "Truyền thông": "technology",
}


def _normalize_lookup_text(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not text:
        return ""
    normalized = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    normalized = re.sub(r"[^a-z0-9]+", " ", normalized)
    normalized = re.sub(r"\s+", " ", normalized)
    return normalized.strip()


INDUSTRY_TO_SECTOR_ID_LOOKUP: dict[str, str] = {
    _normalize_lookup_text(industry): sector_id
    for industry, sector_id in INDUSTRY_TO_SECTOR_ID.items()
}

INDUSTRY_BUBBLE_COLORS = [
    "#f97316",
    "#22c55e",
    "#38bdf8",
    "#eab308",
    "#a855f7",
    "#ef4444",
    "#14b8a6",
    "#f472b6",
]


def _resolve_board_color(change_pct: Optional[float]) -> str:
    if change_pct is None:
        return "yellow"
    if change_pct >= 6.8:
        return "purple"
    if change_pct <= -6.8:
        return "blue"
    if change_pct > 0:
        return "green"
    if change_pct < 0:
        return "red"
    return "yellow"


MONEY_FLOW_TRENDS = {
    "short": {"lookback": 20, "momentum": 5, "step": 1},
    "medium": {"lookback": 60, "momentum": 10, "step": 5},
    "long": {"lookback": 120, "momentum": 20, "step": 20},
}

MONEY_FLOW_QUADRANT_COLORS = {
    "bullish": "#22c55e",
    "accumulation": "#38bdf8",
    "weakening": "#eab308",
    "bearish": "#ef4444",
    "unknown": "#94a3b8",
}


def _classify_money_flow_quadrant(s_trend: float | None, s_strength: float | None) -> str:
    if s_trend is None or s_strength is None:
        return "unknown"
    if s_trend >= 100 and s_strength >= 100:
        return "bullish"
    if s_trend < 100 and s_strength >= 100:
        return "accumulation"
    if s_trend >= 100 and s_strength < 100:
        return "weakening"
    return "bearish"


def _compute_money_flow_metrics(
    rs_series: pd.Series,
    *,
    ratio_lookback: int,
    momentum_lookback: int,
) -> tuple[float | None, float | None]:
    series = pd.to_numeric(rs_series, errors="coerce").dropna()
    if series.empty:
        return None, None

    ratio_window = series.tail(ratio_lookback)
    ratio_mean = ratio_window.mean()
    ratio_std = ratio_window.std(ddof=0)
    if ratio_std and not np.isnan(ratio_std):
        s_trend = 100 + ((series.iloc[-1] - ratio_mean) / ratio_std) * 10
    else:
        s_trend = 100.0

    momentum_base = series.pct_change(momentum_lookback) * 100
    momentum_window = momentum_base.dropna().tail(ratio_lookback)
    if momentum_window.empty:
        return round(float(s_trend), 2), 100.0

    momentum_mean = momentum_window.mean()
    momentum_std = momentum_window.std(ddof=0)
    latest_momentum = momentum_window.iloc[-1]
    if momentum_std and not np.isnan(momentum_std):
        s_strength = 100 + ((latest_momentum - momentum_mean) / momentum_std) * 10
    else:
        s_strength = 100.0

    return round(float(s_trend), 2), round(float(s_strength), 2)


async def _fetch_benchmark_history_from_provider(start_date: date, end_date: date) -> pd.DataFrame:
    def _load_history() -> pd.DataFrame:
        source = market_data.validate_source(settings.vnstock_source)
        history = market_data.index_history(
            "VNINDEX", source,
            start=start_date.strftime("%Y-%m-%d"),
            end=end_date.strftime("%Y-%m-%d"),
        )
        if history is None or history.empty:
            return pd.DataFrame(columns=["time", "close_index"])
        frame = history.copy()
        if "date" in frame.columns and "time" not in frame.columns:
            frame = frame.rename(columns={"date": "time"})
        if "close" not in frame.columns:
            return pd.DataFrame(columns=["time", "close_index"])
        return frame[["time", "close"]].rename(columns={"close": "close_index"})

    try:
        return await asyncio.wait_for(asyncio.to_thread(_load_history), timeout=20)
    except Exception as exc:
        logger.warning("Money flow trend benchmark provider fallback failed: %s", exc)
        return pd.DataFrame(columns=["time", "close_index"])


def _map_text_to_sector_name(value: Optional[str]) -> Optional[str]:
    normalized_value = _normalize_lookup_text(value)
    if not normalized_value:
        return None

    sector_id = INDUSTRY_TO_SECTOR_ID_LOOKUP.get(normalized_value)
    if sector_id is None:
        for known_industry, mapped_sector in INDUSTRY_TO_SECTOR_ID_LOOKUP.items():
            if not known_industry:
                continue
            if known_industry in normalized_value or normalized_value in known_industry:
                sector_id = mapped_sector
                break

    if sector_id is None:
        return None

    sector_config = VN_SECTORS.get(sector_id)
    return sector_config.name if sector_config else None


def _market_deadline(func):
    @wraps(func)
    async def bounded(*args, **kwargs):
        try:
            async with asyncio.timeout(MARKET_ROUTE_TIMEOUT_SECONDS):
                return await func(*args, **kwargs)
        except TimeoutError as exc:
            raise HTTPException(status_code=503, detail="Market data deadline exceeded") from exc

    return bounded


async def _await_market_provider(key: tuple, loader, timeout: float):
    task = _market_provider_jobs.get(key)
    if task is None:
        if len(_market_provider_jobs) >= 12:
            raise ProviderError(message="Market acquisition capacity reached", provider="vnstock")
        task = asyncio.create_task(loader())
        _market_provider_jobs[key] = task

        def finished(done):
            if _market_provider_jobs.get(key) is done:
                _market_provider_jobs.pop(key, None)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(finished)
    # A caller deadline must not permit duplicate acquisition while worker threads run.
    return await asyncio.wait_for(asyncio.shield(task), timeout=timeout)


async def _fetch_heatmap_screener(params: StockScreenerParams):
    try:
        rows = await _await_market_provider(
            ("heatmap", params.source, params.exchange, params.limit),
            lambda: VnstockScreenerFetcher.fetch(params),
            HEATMAP_FETCH_TIMEOUT_SECONDS,
        )
        if not rows:
            raise ProviderError(message="Heatmap screener data unavailable", provider="vnstock")
        return rows
    except TimeoutError as exc:
        raise ProviderTimeoutError("vnstock", HEATMAP_FETCH_TIMEOUT_SECONDS) from exc


def _normalize_market_index_code(value: Any) -> str:
    normalized = str(value or "").strip().upper().replace(" ", "")
    if not normalized:
        return ""
    return MARKET_INDEX_ALIASES.get(normalized, normalized.replace("-", ""))


def _coerce_market_number(value: Any) -> Optional[float]:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


async def _fetch_yahoo_quote_rows(symbols: list[str]) -> list[dict[str, Any]]:
    if not symbols:
        return []

    try:
        async with httpx.AsyncClient(
            timeout=8.0,
            follow_redirects=True,
            headers={"User-Agent": YAHOO_FINANCE_USER_AGENT},
        ) as client:
            response = await client.get(
                YAHOO_FINANCE_QUOTE_URL,
                params={"symbols": ",".join(symbols)},
            )
            response.raise_for_status()
    except Exception as exc:
        logger.warning("Yahoo Finance quote fetch failed: %s", exc)
        return []

    return response.json().get("quoteResponse", {}).get("result", [])


async def _fetch_yahoo_market_indices() -> list[dict[str, Any]]:
    if not YAHOO_MARKET_INDEX_SYMBOLS:
        return []

    payload = await _fetch_yahoo_quote_rows(list(YAHOO_MARKET_INDEX_SYMBOLS.values()))
    symbol_lookup = {symbol: code for code, symbol in YAHOO_MARKET_INDEX_SYMBOLS.items()}
    rows: list[dict[str, Any]] = []
    for item in payload:
        code = symbol_lookup.get(str(item.get("symbol") or "").upper())
        if not code:
            continue

        market_time = item.get("regularMarketTime")
        updated_at = None
        if isinstance(market_time, (int, float)):
            updated_at = datetime.utcfromtimestamp(market_time).isoformat()

        rows.append(
            {
                "index_name": code,
                "current_value": _coerce_market_number(item.get("regularMarketPrice")),
                "change": _coerce_market_number(item.get("regularMarketChange")),
                "change_pct": _coerce_market_number(item.get("regularMarketChangePercent")),
                "high": _coerce_market_number(item.get("regularMarketDayHigh")),
                "low": _coerce_market_number(item.get("regularMarketDayLow")),
                "volume": _coerce_market_number(item.get("regularMarketVolume")),
                "time": updated_at,
                "source": "yahoo_finance",
            }
        )

    return rows


async def _fetch_yahoo_world_indices(limit: int) -> list[dict[str, Any]]:
    symbol_lookup = {symbol.upper(): name for symbol, name in YAHOO_WORLD_INDEX_SYMBOLS[:limit]}
    payload = await _fetch_yahoo_quote_rows(list(symbol_lookup.keys()))
    rows: list[dict[str, Any]] = []

    for item in payload:
        raw_symbol = str(item.get("symbol") or "").upper()
        if raw_symbol not in symbol_lookup:
            continue
        market_time = item.get("regularMarketTime")
        updated_at = None
        if isinstance(market_time, (int, float)):
            updated_at = datetime.utcfromtimestamp(market_time).isoformat()

        rows.append(
            {
                "symbol": raw_symbol,
                "name": symbol_lookup[raw_symbol],
                "value": _coerce_market_number(item.get("regularMarketPrice")),
                "change": _coerce_market_number(item.get("regularMarketChange")),
                "change_pct": _coerce_market_number(item.get("regularMarketChangePercent")),
                "updated_at": updated_at,
            }
        )

    return rows


async def _fetch_yahoo_commodities(limit: int) -> list[dict[str, Any]]:
    symbol_lookup = {symbol.upper(): name for symbol, name in YAHOO_COMMODITY_SYMBOLS[:limit]}
    payload = await _fetch_yahoo_quote_rows(list(symbol_lookup.keys()))
    rows: list[dict[str, Any]] = []

    for item in payload:
        raw_symbol = str(item.get("symbol") or "").upper()
        if raw_symbol not in symbol_lookup:
            continue
        market_time = item.get("regularMarketTime")
        updated_at = None
        if isinstance(market_time, (int, float)):
            updated_at = datetime.utcfromtimestamp(market_time).isoformat()

        price = _coerce_market_number(item.get("regularMarketPrice"))
        previous_close = _coerce_market_number(item.get("regularMarketPreviousClose"))
        rows.append(
            {
                "source": "Yahoo Finance",
                "name": symbol_lookup[raw_symbol],
                "symbol": raw_symbol,
                "buy_price": price,
                "sell_price": price,
                "reference_price": previous_close,
                "time": updated_at,
            }
        )

    return rows


_INDEX_CHANGE_TOLERANCE = 0.011


def _reconcile_index_change_pct(row: dict[str, Any]) -> dict[str, Any]:
    """Publish level, base, change and percentage only when all four agree.

    A supplied base is admitted only if it reconciles with the change the same
    row publishes: a provider can return `(252.74, 259.86, -3.87)` where the
    base belongs to a different session (#205). The percentage is then checked
    against the admitted base, and a contradictory one is withheld with
    `change_pct_status` so a later normalization pass cannot re-derive it.
    A dropped base records why, and only an admitted replacement clears it.
    """
    current_value = _coerce_market_number(
        row.get("current_value") or row.get("close") or row.get("price")
    )
    change = _coerce_market_number(row.get("change"))
    change_pct = _coerce_market_number(row.get("change_pct"))
    previous_close_status = row.get("previous_close_status")
    if previous_close_status is not None:
        # An incoming withholding reason means a base was already refused. Only
        # a canonical replacement may be reconsidered here: reading an alias
        # back would resurrect exactly the base that reason withheld (#205).
        supplied_base = _coerce_market_number(row.get("previous_close"))
    else:
        supplied_base = _coerce_market_number(
            row.get("previous_close") or row.get("prev_close") or row.get("ref_price")
        )
    if supplied_base in (None, 0):
        supplied_base = None

    if change is None and current_value is not None and supplied_base is not None:
        change = current_value - supplied_base

    base = supplied_base
    if (
        base is not None
        and current_value is not None
        and change is not None
        and abs((current_value - base) - change) > _INDEX_CHANGE_TOLERANCE
    ):
        # The base does not belong to the change this row reports.
        base = None

    if base is not None:
        # A replacement base was admitted, so an earlier withholding is stale.
        previous_close_status = None
    elif supplied_base is not None:
        previous_close_status = "inconsistent_with_retained_change"

    # Only an admitted base may anchor the percentage. Otherwise the base the
    # retained change implies is the sole honest reference, and it is never
    # published as `previous_close`.
    reference = base
    if reference in (None, 0) and current_value is not None and change is not None:
        reference = current_value - change

    expected_pct = None
    if change is not None and reference not in (None, 0):
        expected_pct = (change / reference) * 100

    status = row.get("change_pct_status")
    if change_pct is not None and expected_pct is not None:
        if abs(change_pct) < 1e-9 and abs(change) > 1e-9:
            change_pct = expected_pct
            status = None
        elif abs(change_pct - expected_pct) > _INDEX_CHANGE_TOLERANCE:
            change_pct = None
            status = "inconsistent_with_retained_change"
        else:
            # An agreeing percentage clears any status a merged row carried in,
            # so a withheld value cannot keep its reason after it is repaired.
            status = None
    elif change_pct is None and expected_pct is not None and status is None:
        change_pct = expected_pct

    result = {
        **row,
        "current_value": current_value,
        "change": change,
        "change_pct": change_pct,
    }
    # Every base spelling must go: leaving `prev_close`/`ref_price` behind lets
    # the next normalization pass read the withheld base straight back (#205).
    for key in ("previous_close", "prev_close", "ref_price"):
        result.pop(key, None)
    if base is not None:
        result["previous_close"] = base
    if previous_close_status is not None:
        result["previous_close_status"] = previous_close_status
    else:
        result.pop("previous_close_status", None)
    if status is not None:
        result["change_pct_status"] = status
    else:
        result.pop("change_pct_status", None)
    return result


def _normalize_market_index_metrics(row: dict[str, Any]) -> dict[str, Any]:
    return _reconcile_index_change_pct(row)


def _is_suspicious_market_index_value(index_code: str, value: Optional[float]) -> bool:
    if value is None:
        return False
    min_expected = MARKET_INDEX_MIN_EXPECTED_VALUE.get(index_code)
    return min_expected is not None and value < min_expected


async def _load_latest_market_indices_from_db(db: AsyncSession) -> list[dict[str, Any]]:
    ranked_indices = (
        select(
            StockIndex.index_code.label("index_code"),
            StockIndex.time.label("time"),
            StockIndex.open.label("open"),
            StockIndex.high.label("high"),
            StockIndex.low.label("low"),
            StockIndex.close.label("close"),
            StockIndex.volume.label("volume"),
            StockIndex.change.label("change"),
            StockIndex.change_pct.label("change_pct"),
            func.row_number()
            .over(partition_by=StockIndex.index_code, order_by=StockIndex.time.desc())
            .label("row_num"),
        )
        .where(StockIndex.index_code.in_(MARKET_INDEX_ORDER))
        .subquery()
    )

    rows = (
        await db.execute(
            select(
                ranked_indices.c.index_code,
                ranked_indices.c.time,
                ranked_indices.c.open,
                ranked_indices.c.high,
                ranked_indices.c.low,
                ranked_indices.c.close,
                ranked_indices.c.volume,
                ranked_indices.c.change,
                ranked_indices.c.change_pct,
            )
            .where(ranked_indices.c.row_num <= 2)
            .order_by(ranked_indices.c.index_code.asc(), ranked_indices.c.time.desc())
        )
    ).all()

    history_by_code: dict[str, list[Any]] = {code: [] for code in MARKET_INDEX_ORDER}
    for row in rows:
        code = _normalize_market_index_code(row.index_code)
        if code:
            history_by_code.setdefault(code, []).append(row)

    results: list[dict[str, Any]] = []
    for code in MARKET_INDEX_ORDER:
        history = history_by_code.get(code) or []
        if not history:
            continue

        latest = history[0]
        previous = history[1] if len(history) > 1 else None
        current_value = _coerce_market_number(latest.close)
        if _is_suspicious_market_index_value(code, current_value):
            continue

        change = _coerce_market_number(latest.change)
        change_pct = _coerce_market_number(latest.change_pct)
        # `row_num <= 2` selects the second newest stored row, not necessarily
        # the previous session: HNX is missing 2026-10-29, so the second row is
        # 2026-10-28 (259.86) while the row's own change is -3.87. Publishing
        # that close made level, base and change incompatible (#205).
        observed_previous_close = (
            _coerce_market_number(previous.close) if previous is not None else None
        )
        if observed_previous_close in (None, 0):
            observed_previous_close = None

        # Dates prove the base, arithmetic never does: two rows with a matching
        # `close - change` may still be two sessions apart (#205).
        previous_close = None
        if previous is None or observed_previous_close is None:
            previous_close_status = "previous_session_not_retained"
        else:
            previous_session = market_session_date(previous.time)
            latest_session = market_session_date(latest.time)
            if previous_session is None or latest_session is None:
                previous_close_status = "previous_session_unconfirmed"
            elif not market_sessions_are_adjacent(previous_session, latest_session):
                # The retained row is not the session before this one, so its
                # close is not this row's base. The unobserved close is never
                # synthesized from `close - change`.
                previous_close_status = "previous_session_not_retained"
            else:
                previous_close = observed_previous_close
                previous_close_status = "observed"
                if change is None and current_value is not None:
                    # A proven adjacent base may derive the change it implies.
                    change = current_value - previous_close

        row = _reconcile_index_change_pct(
            {
                "index_name": code,
                "current_value": current_value,
                "change": change,
                "change_pct": change_pct,
                "volume": _coerce_market_number(latest.volume),
                "high": _coerce_market_number(latest.high),
                "low": _coerce_market_number(latest.low),
                "time": latest.time,
                "previous_close": previous_close,
            }
        )
        row = _normalize_market_index_metrics(row)
        if previous_close_status != "observed":
            row["previous_close_status"] = previous_close_status
        results.append(row)

    return results


def _index_session_date(row: dict[str, Any]) -> date | None:
    """Session date of a row's own source observation, or `None` if unknown.

    Only the row's published source time is evidence. `updated_at` (or a
    response envelope) describes the fetch, not the session observed (#205).
    """
    return market_session_date(
        _first_non_none(row.get("time"), row.get("date"), row.get("trading_date"))
    )


def _merge_market_index_rows(
    db_rows: list[dict[str, Any]],
    provider_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}

    for row in provider_rows:
        code = _normalize_market_index_code(row.get("index_name") or row.get("index_code"))
        current_value = _coerce_market_number(row.get("current_value"))
        if not code or _is_suspicious_market_index_value(code, current_value):
            continue
        merged[code] = _normalize_market_index_metrics({**row, "index_name": code})

    for row in db_rows:
        code = _normalize_market_index_code(row.get("index_name"))
        if not code:
            continue

        normalized_db_row = _normalize_market_index_metrics({**row, "index_name": code})
        existing_row = merged.get(code)
        if existing_row is None:
            merged[code] = normalized_db_row
            continue

        provider_change = _coerce_market_number(existing_row.get("change"))
        provider_change_pct = _coerce_market_number(existing_row.get("change_pct"))
        db_change_pct = _coerce_market_number(normalized_db_row.get("change_pct"))
        provider_level = _coerce_market_number(existing_row.get("current_value"))
        db_level = _coerce_market_number(normalized_db_row.get("current_value"))
        # Two sources describe the same session only when both dates are known,
        # equal, and their levels agree. An undated row proves nothing, and an
        # unchanged level on another day is a different observation (#205).
        provider_date = _index_session_date(existing_row)
        db_date = _index_session_date(normalized_db_row)
        same_session = (
            provider_date is not None
            and provider_date == db_date
            and provider_level is not None
            and db_level is not None
            and abs(provider_level - db_level) <= 0.011
        )

        # The merged row is the provider observation, not a field-by-field blend.
        # Spreading the DB row in first lent its date, volume, range and base to
        # a provider row from another session (#205). `time` is not fillable:
        # the observation time is the provider's own, never a borrowed clock.
        combined_row = dict(existing_row)
        if same_session:
            for key in ["volume", "high", "low", "previous_close"]:
                if combined_row.get(key) is None and normalized_db_row.get(key) is not None:
                    combined_row[key] = normalized_db_row.get(key)
            if (
                provider_change_pct in (None, 0.0)
                and provider_change not in (None, 0.0)
                and db_change_pct is not None
            ):
                combined_row["change_pct"] = db_change_pct
        merged[code] = _normalize_market_index_metrics(combined_row)

    ordered_codes = [code for code in MARKET_INDEX_ORDER if code in merged]
    extra_codes = sorted(code for code in merged.keys() if code not in ordered_codes)
    return [merged[code] for code in [*ordered_codes, *extra_codes]]


async def _fetch_rss_content(url: str) -> str:
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        response = await client.get(url)
        response.raise_for_status()
        return response.text


def _is_probably_rss_payload(payload: str) -> bool:
    content = payload.lstrip().lower()
    return content.startswith("<?xml") or "<rss" in content or "<feed" in content


def _to_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        parsed = float(value)
        return parsed if np.isfinite(parsed) else None

    text = str(value).strip()
    if not text:
        return None

    normalized = text.replace(",", "")
    try:
        parsed = float(normalized)
        return parsed if np.isfinite(parsed) else None
    except ValueError:
        return None


def _first_non_none(*values: Any) -> Any:
    for value in values:
        if value is not None:
            return value
    return None


def _pick_optional_float(*values: Any) -> Optional[float]:
    for value in values:
        parsed = _to_float(value)
        if parsed is not None:
            return parsed
    return None


def _normalize_symbol(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip().upper()


def _normalize_text(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _parse_datetime_like(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time())
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            return None
    return None


def _serialize_datetime_like(value: Any) -> Optional[str]:
    parsed = _parse_datetime_like(value)
    return parsed.isoformat() if parsed else None


def _latest_timestamp(values: List[Any]) -> Optional[str]:
    future_cutoff = datetime.utcnow() + timedelta(days=1)
    parsed_values = [
        parsed
        for parsed in (_parse_datetime_like(value) for value in values)
        if parsed and parsed <= future_cutoff
    ]
    if not parsed_values:
        return None
    return max(parsed_values).isoformat()


def _quarter_label(year: Any, quarter: Any) -> Optional[str]:
    if year is None or quarter is None:
        return None
    try:
        return f"Q{int(quarter)} {int(year)}"
    except (TypeError, ValueError):
        return None


def _growth_rate(current: Optional[float], previous: Optional[float]) -> Optional[float]:
    if current is None or previous in (None, 0):
        return None
    if abs(previous) < 0.001:
        return None
    return round(((current - previous) / abs(previous)) * 100, 2)


def _margin_rate(numerator: Optional[float], denominator: Optional[float]) -> Optional[float]:
    if numerator is None or denominator in (None, 0):
        return None
    if abs(denominator) < 0.001:
        return None
    return round((numerator / denominator) * 100, 2)


def _earnings_signal(
    revenue_yoy: Optional[float],
    earnings_yoy: Optional[float],
    margin_delta: Optional[float],
) -> tuple[str, float]:
    score = 50.0
    if revenue_yoy is not None:
        score += max(min(revenue_yoy, 60), -40) * 0.25
    if earnings_yoy is not None:
        score += max(min(earnings_yoy, 80), -50) * 0.35
    if margin_delta is not None:
        score += max(min(margin_delta, 15), -15) * 1.0

    score = round(max(min(score, 99), 1), 1)
    if score >= 72:
        return "High Conviction", score
    if score >= 58:
        return "Watch", score
    if score >= 45:
        return "Mixed", score
    return "Weak", score


def _earnings_period_sort_key(period: str | None) -> int:
    text = str(period or "").upper()
    year_match = re.search(r"(20\d{2})", text)
    quarter_match = re.search(r"Q([1-4])", text)
    year = int(year_match.group(1)) if year_match else 0
    quarter = int(quarter_match.group(1)) if quarter_match else 0
    return year * 10 + quarter


def _normalize_mover_type(value: Optional[str]) -> str:
    if value is None:
        return "gainer"

    normalized = str(value).strip().lower()
    if normalized in TOP_MOVER_TYPE_ALIASES:
        return TOP_MOVER_TYPE_ALIASES[normalized]
    if normalized in TOP_MOVER_TYPES:
        return normalized
    return "gainer"


def _extract_snapshot_change_pct(extended_metrics: dict[str, Any]) -> Optional[float]:
    return _to_float(
        _first_non_none(
            extended_metrics.get("change_1d"),
            extended_metrics.get("price_change_1d_pct"),
            extended_metrics.get("change_pct"),
            extended_metrics.get("price_change_pct"),
        )
    )


def _extract_snapshot_value_traded(extended_metrics: dict[str, Any]) -> Optional[float]:
    return _to_float(
        _first_non_none(
            extended_metrics.get("value_traded"),
            extended_metrics.get("valueTraded"),
            extended_metrics.get("trading_value"),
            extended_metrics.get("value"),
        )
    )


def _snapshot_session_projection(row: Any, metrics: dict[str, Any]) -> tuple[dict[str, Any] | None, bool]:
    if "market_session" not in metrics:
        return None, False
    now = datetime.now(UTC)
    coverage = snapshot_session_coverage(row, expected_market_session(now=now), now)
    session = metrics["market_session"]
    return (
        {key: session.get(key) for key in ("session_date", "status", "source", "scope")}
        if coverage is not None else None,
        coverage != "traded",
    )


def _normalize_screener_row(item: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    if hasattr(item, "model_dump"):
        payload = item.model_dump(mode="json", by_alias=False, exclude_unset=True)
    elif isinstance(item, ScreenerSnapshot):
        payload = vars(item)
    elif isinstance(item, dict):
        payload = item

    symbol = _normalize_symbol(_first_non_none(payload.get("symbol"), payload.get("ticker")))
    if not symbol:
        return {}

    industry = _normalize_text(
        _first_non_none(
            payload.get("industry"),
            payload.get("industry_name"),
            payload.get("industryName"),
            payload.get("icb_name4"),
            payload.get("icb_name3"),
            payload.get("icb_name2"),
        )
    )
    sector = _normalize_text(_first_non_none(payload.get("sector"), payload.get("sector_name")))
    price_record = screener_price_record({**payload, "symbol": symbol, "price": _first_non_none(payload.get("price"), payload.get("close"))})
    metrics = payload.get("extended_metrics")
    metrics = dict(metrics) if isinstance(metrics, dict) else {}
    if "market_session" not in metrics and "market_session" in payload:
        metrics["market_session"] = payload["market_session"]
    for key in ("price_unit", "price_source"):
        if key not in metrics and key in payload:
            metrics[key] = payload[key]
    row = SimpleNamespace(
        symbol=symbol, price=_first_non_none(payload.get("price"), payload.get("close")),
        volume=payload.get("volume"),
        trade_date=_coerce_to_date(_first_non_none(payload.get("trade_date"), payload.get("tradeDate"), payload.get("constituent_date"))),
        extended_metrics=metrics,
    )
    market_session, returns_withheld = _snapshot_session_projection(row, metrics)
    returns_withheld = returns_withheld or bool(payload.get("_session_returns_withheld"))
    market_cap = resolve_market_cap(payload, source=str(payload.get("source") or "market:screener"))

    return {
        "symbol": symbol,
        "name": _normalize_text(
            _first_non_none(
                payload.get("organ_name"), payload.get("organName"), payload.get("company_name"), payload.get("name")
            )
        )
        or symbol,
        "exchange": _normalize_text(payload.get("exchange")),
        "industry": industry,
        "sector": sector,
        "price": _to_float(price_record.get("price")) if price_record["price_unit"] != "unknown" else None,
        "price_unit": price_record["price_unit"],
        "market_session": market_session,
        "_session_returns_withheld": returns_withheld,
        "volume": _to_float(payload.get("volume")),
        "market_cap": market_cap["value"],
        "market_cap_provenance": market_cap,
        "extended_metrics": payload.get("extended_metrics"),
        "shares_outstanding": _to_float(
            _first_non_none(payload.get("shares_outstanding"), payload.get("sharesOutstanding"))
        ),
        "change_pct": None if returns_withheld else _to_float(
            _first_non_none(
                payload.get("price_change_1d_pct"),
                payload.get("change_1d"),
                payload.get("change_pct"),
                payload.get("changePct"),
                payload.get("price_change_pct"),
                payload.get("priceChangePct"),
                _extract_snapshot_change_pct(metrics),
            )
        ),
        "weekly_pct": None if returns_withheld else _to_float(
            _first_non_none(
                payload.get("price_change_1w_pct"),
                payload.get("weekly_pct"),
                payload.get("weeklyPct"),
            )
        ),
        "monthly_pct": None if returns_withheld else _to_float(
            _first_non_none(
                payload.get("price_change_1m_pct"),
                payload.get("monthly_pct"),
                payload.get("monthlyPct"),
            )
        ),
        "ytd_pct": None if returns_withheld else _to_float(
            _first_non_none(
                payload.get("price_change_ytd_pct"),
                payload.get("ytd_pct"),
                payload.get("ytdPct"),
            )
        ),
        "value_traded": _to_float(
            _first_non_none(
                payload.get("value_traded"),
                payload.get("valueTraded"),
                payload.get("trading_value"),
                _extract_snapshot_value_traded(metrics),
            )
        ),
        "updated_at": _first_non_none(
            payload.get("updated_at"),
            payload.get("snapshot_date"),
            payload.get("time"),
        ),
        "constituent_date": _first_non_none(
            payload.get("trade_date"),
            payload.get("tradeDate"),
            payload.get("constituent_date"),
        ),
    }


def _resolve_sector_name(symbol: str, industry: Optional[str], sector_hint: Optional[str]) -> str:
    mapped_sector_hint = _map_text_to_sector_name(sector_hint)
    if mapped_sector_hint:
        return mapped_sector_hint

    symbol_upper = _normalize_symbol(symbol)
    for sector_id in SECTOR_CLASSIFICATION_IDS:
        config = VN_SECTORS.get(sector_id)
        if not config:
            continue
        if symbol_upper in {s.upper() for s in config.symbols}:
            return config.name

    mapped_industry = _map_text_to_sector_name(industry)
    if mapped_industry:
        return mapped_industry

    industry_text = (industry or "").strip().lower()
    if industry_text:
        for sector_id in SECTOR_CLASSIFICATION_IDS:
            config = VN_SECTORS.get(sector_id)
            if not config:
                continue
            for keyword in config.keywords:
                if keyword.lower() in industry_text:
                    return config.name

    if sector_hint:
        return sector_hint

    return "Other"


async def _load_stock_metadata(symbols: List[str]) -> Dict[str, Dict[str, Optional[str]]]:
    unique_symbols = sorted({_normalize_symbol(symbol) for symbol in symbols if symbol})
    if not unique_symbols:
        return {}

    async with async_session_maker() as session:
        stock_rows = (
            await session.execute(
                select(Stock.symbol, Stock.exchange, Stock.industry, Stock.sector).where(
                    Stock.symbol.in_(unique_symbols)
                )
            )
        ).all()

        company_rows = (
            await session.execute(
                select(Company.symbol, Company.exchange, Company.industry, Company.sector).where(
                    Company.symbol.in_(unique_symbols)
                )
            )
        ).all()

        ranked_snapshots = (
            select(
                ScreenerSnapshot.symbol.label("symbol"),
                ScreenerSnapshot.exchange.label("exchange"),
                ScreenerSnapshot.industry.label("industry"),
                func.row_number()
                .over(
                    partition_by=ScreenerSnapshot.symbol,
                    order_by=ScreenerSnapshot.snapshot_date.desc(),
                )
                .label("rn"),
            )
            .where(ScreenerSnapshot.symbol.in_(unique_symbols))
            .subquery()
        )
        latest_snapshot_rows = (
            await session.execute(
                select(
                    ranked_snapshots.c.symbol,
                    ranked_snapshots.c.exchange,
                    ranked_snapshots.c.industry,
                ).where(ranked_snapshots.c.rn == 1)
            )
        ).all()

    metadata: Dict[str, Dict[str, Optional[str]]] = {
        _normalize_symbol(symbol): {
            "exchange": _normalize_text(exchange),
            "industry": _normalize_text(industry),
            "sector": _normalize_text(sector),
        }
        for symbol, exchange, industry, sector in stock_rows
    }

    for symbol, exchange, industry, sector in company_rows:
        symbol_key = _normalize_symbol(symbol)
        if not symbol_key:
            continue
        payload = metadata.setdefault(
            symbol_key, {"exchange": None, "industry": None, "sector": None}
        )
        if not payload.get("exchange") and _normalize_text(exchange):
            payload["exchange"] = _normalize_text(exchange)
        if not payload.get("industry") and _normalize_text(industry):
            payload["industry"] = _normalize_text(industry)
        if not payload.get("sector") and _normalize_text(sector):
            payload["sector"] = _normalize_text(sector)

    for symbol, exchange, industry in latest_snapshot_rows:
        symbol_key = _normalize_symbol(symbol)
        if not symbol_key:
            continue
        payload = metadata.setdefault(
            symbol_key, {"exchange": None, "industry": None, "sector": None}
        )
        if not payload.get("exchange") and _normalize_text(exchange):
            payload["exchange"] = _normalize_text(exchange)
        if not payload.get("industry") and _normalize_text(industry):
            payload["industry"] = _normalize_text(industry)

    return metadata


async def _load_latest_price_time(symbols: List[str]) -> str | None:
    """Return the freshest daily StockPrice time among the heatmap symbols."""
    unique_symbols = sorted({_normalize_symbol(symbol) for symbol in symbols if symbol})
    if not unique_symbols:
        return None
    try:
        async with async_session_maker() as session:
            row = await session.execute(
                select(func.max(StockPrice.time)).where(
                    StockPrice.interval == "1D",
                    StockPrice.symbol.in_(unique_symbols),
                )
            )
            latest = row.scalar()
            if latest is None:
                return None
            return latest.isoformat() if hasattr(latest, "isoformat") else str(latest)
    except Exception as exc:
        logger.warning("Latest price time lookup failed: %s", exc)
        return None


async def _load_change_pct_map(symbols: List[str]) -> Dict[str, float]:
    unique_symbols = sorted({_normalize_symbol(symbol) for symbol in symbols if symbol})
    if not unique_symbols:
        return {}

    change_map: Dict[str, float] = {}

    try:
        async with async_session_maker() as session:
            ranked_prices = (
                select(
                    StockPrice.symbol.label("symbol"),
                    StockPrice.close.label("close"),
                    StockPrice.source.label("source"),
                    func.row_number()
                    .over(partition_by=StockPrice.symbol, order_by=StockPrice.time.desc())
                    .label("rn"),
                )
                .where(StockPrice.interval == "1D", StockPrice.symbol.in_(unique_symbols))
                .subquery()
            )
            price_rows = (
                await session.execute(
                    select(ranked_prices).where(
                        ranked_prices.c.rn <= 2
                    )
                )
            ).mappings().all()

            price_lookup: Dict[str, Dict[int, float]] = defaultdict(dict)
            for row in price_rows:
                price = persisted_price_record(row)
                symbol, rn = row["symbol"], row["rn"]
                close_value = _to_float(price.get("close"))
                if price["price_unit"] == "unknown" or close_value is None:
                    continue
                price_lookup[_normalize_symbol(symbol)][int(rn)] = close_value

            for symbol, data in price_lookup.items():
                latest = data.get(1)
                previous = data.get(2)
                if latest is not None and previous not in (None, 0):
                    change_map[symbol] = ((latest - previous) / previous) * 100.0

            missing_symbols = [symbol for symbol in unique_symbols if symbol not in change_map]
            if missing_symbols:
                ranked_snapshots = (
                    select(
                        ScreenerSnapshot.symbol.label("symbol"),
                        ScreenerSnapshot.price.label("price"),
                        ScreenerSnapshot.extended_metrics.label("extended_metrics"),
                        func.row_number()
                        .over(
                            partition_by=ScreenerSnapshot.symbol,
                            order_by=ScreenerSnapshot.snapshot_date.desc(),
                        )
                        .label("rn"),
                    )
                    .where(
                        ScreenerSnapshot.symbol.in_(missing_symbols),
                        ScreenerSnapshot.price.is_not(None),
                    )
                    .subquery()
                )
                snapshot_rows = (
                    await session.execute(
                        select(ranked_snapshots).where(ranked_snapshots.c.rn <= 2)
                    )
                ).mappings().all()

                snapshot_lookup: Dict[str, Dict[int, float]] = defaultdict(dict)
                for row in snapshot_rows:
                    price = screener_price_record(row)
                    symbol, rn = row["symbol"], row["rn"]
                    price_value = _to_float(price.get("price"))
                    if price["price_unit"] == "unknown" or price_value is None:
                        continue
                    snapshot_lookup[_normalize_symbol(symbol)][int(rn)] = price_value

                for symbol, data in snapshot_lookup.items():
                    latest = data.get(1)
                    previous = data.get(2)
                    if latest is not None and previous not in (None, 0):
                        change_map[symbol] = ((latest - previous) / previous) * 100.0
    except Exception as exc:
        logger.warning("Failed to build change map from DB fallback: %s", exc)
        return {}

    return change_map


async def _load_latest_snapshot_metrics(
    symbols: List[str],
) -> Dict[str, dict[str, Any]]:
    unique_symbols = sorted({_normalize_symbol(symbol) for symbol in symbols if symbol})
    if not unique_symbols:
        return {}

    metrics_map: Dict[str, dict[str, Any]] = {}

    try:
        async with async_session_maker() as session:
            ranked_snapshots = (
                select(
                    ScreenerSnapshot.symbol.label("symbol"),
                    ScreenerSnapshot.price.label("price"),
                    ScreenerSnapshot.volume.label("volume"),
                    ScreenerSnapshot.trade_date.label("trade_date"),
                    ScreenerSnapshot.snapshot_date.label("snapshot_date"),
                    ScreenerSnapshot.created_at.label("created_at"),
                    ScreenerSnapshot.extended_metrics.label("extended_metrics"),
                    func.row_number()
                    .over(
                        partition_by=ScreenerSnapshot.symbol,
                        order_by=(
                            ScreenerSnapshot.snapshot_date.desc(),
                            ScreenerSnapshot.created_at.desc(),
                        ),
                    )
                    .label("rn"),
                )
                .where(ScreenerSnapshot.symbol.in_(unique_symbols))
                .subquery()
            )

            rows = (
                await session.execute(
                    select(
                        ranked_snapshots.c.symbol,
                        ranked_snapshots.c.price,
                        ranked_snapshots.c.volume,
                        ranked_snapshots.c.trade_date,
                        ranked_snapshots.c.snapshot_date,
                        ranked_snapshots.c.created_at,
                        ranked_snapshots.c.extended_metrics,
                    ).where(ranked_snapshots.c.rn == 1)
                )
            ).all()

            for symbol, price, volume, trade_date, snapshot_date, created_at, extended_metrics in rows:
                symbol_key = _normalize_symbol(symbol)
                payload = extended_metrics if isinstance(extended_metrics, dict) else {}
                price_record = screener_price_record({"symbol": symbol, "price": price, "extended_metrics": payload})
                snapshot = SimpleNamespace(
                    symbol=symbol, price=price, volume=volume, trade_date=trade_date,
                    extended_metrics=payload,
                )
                market_session, returns_withheld = _snapshot_session_projection(snapshot, payload)
                metrics_map[symbol_key] = {
                    "price": _to_float(price_record.get("price")) if price_record["price_unit"] != "unknown" else None,
                    "price_unit": price_record["price_unit"],
                    "trade_date": trade_date.isoformat() if trade_date else None,
                    "volume": _to_float(volume),
                    "change_pct": (
                        None if returns_withheld
                        else _extract_snapshot_change_pct(payload)
                    ),
                    "market_session": market_session,
                    "_session_returns_withheld": returns_withheld,
                    "value": _extract_snapshot_value_traded(payload),
                    "updated_at": _serialize_datetime_like(
                        _first_non_none(payload.get("updated_at"), snapshot_date, created_at)
                    ),
                }
    except Exception as exc:
        logger.warning("Failed to load latest snapshot metrics: %s", exc)
        return {}

    return metrics_map


async def _load_latest_ratio_metrics(symbols: List[str]) -> Dict[str, dict[str, Optional[float]]]:
    unique_symbols = sorted({_normalize_symbol(symbol) for symbol in symbols if symbol})
    if not unique_symbols:
        return {}

    async with async_session_maker() as session:
        ranked_ratios = (
            select(
                FinancialRatio.symbol.label("symbol"),
                FinancialRatio.pe_ratio.label("pe_ratio"),
                FinancialRatio.pb_ratio.label("pb_ratio"),
                FinancialRatio.ps_ratio.label("ps_ratio"),
                FinancialRatio.roe.label("roe"),
                FinancialRatio.roa.label("roa"),
                FinancialRatio.roic.label("roic"),
                FinancialRatio.debt_to_equity.label("debt_to_equity"),
                FinancialRatio.revenue_growth.label("revenue_growth"),
                FinancialRatio.earnings_growth.label("earnings_growth"),
                FinancialRatio.raw_data.label("raw_data"),
                FinancialRatio.source.label("source"),
                func.row_number()
                .over(
                    partition_by=FinancialRatio.symbol,
                    order_by=(
                        FinancialRatio.fiscal_year.desc(),
                        FinancialRatio.fiscal_quarter.desc(),
                        FinancialRatio.updated_at.desc(),
                    ),
                )
                .label("rn"),
            )
            .where(FinancialRatio.symbol.in_(unique_symbols))
            .where(or_(FinancialRatio.source.is_(None), FinancialRatio.source != "issuer_report"))
            .subquery()
        )

        rows = (
            (await session.execute(select(ranked_ratios).where(ranked_ratios.c.rn == 1)))
            .mappings()
            .all()
        )

    return {
        _normalize_symbol(row["symbol"]): {
            "pe_ratio": _to_float(row.get("pe_ratio")),
            "pb_ratio": _to_float(row.get("pb_ratio")),
            "ps_ratio": _to_float(row.get("ps_ratio")),
            "roe": _to_float(admitted_ratio_value(row.get("roe"), "roe", ratio_units=(row.get("raw_data") or {}).get("ratio_units"), source=row.get("source"))),
            "roa": _to_float(admitted_ratio_value(row.get("roa"), "roa", ratio_units=(row.get("raw_data") or {}).get("ratio_units"), source=row.get("source"))),
            "roic": _to_float(admitted_ratio_value(row.get("roic"), "roic", ratio_units=(row.get("raw_data") or {}).get("ratio_units"), source=row.get("source"))),
            "debt_to_equity": _to_float(row.get("debt_to_equity")),
            "revenue_growth": _to_float(admitted_ratio_value(row.get("revenue_growth"), "revenue_growth", ratio_units=(row.get("raw_data") or {}).get("ratio_units"), source=row.get("source"))),
            "earnings_growth": _to_float(admitted_ratio_value(row.get("earnings_growth"), "earnings_growth", ratio_units=(row.get("raw_data") or {}).get("ratio_units"), source=row.get("source"))),
        }
        for row in rows
    }


async def _load_latest_income_revenue(symbols: List[str]) -> Dict[str, Optional[float]]:
    unique_symbols = sorted({_normalize_symbol(symbol) for symbol in symbols if symbol})
    if not unique_symbols:
        return {}

    async with async_session_maker() as session:
        ranked_income = (
            select(
                IncomeStatement.symbol.label("symbol"),
                IncomeStatement.revenue.label("revenue"),
                func.row_number()
                .over(
                    partition_by=IncomeStatement.symbol,
                    order_by=(
                        IncomeStatement.fiscal_year.desc(),
                        IncomeStatement.fiscal_quarter.desc(),
                        IncomeStatement.updated_at.desc(),
                    ),
                )
                .label("rn"),
            )
            .where(IncomeStatement.symbol.in_(unique_symbols))
            .where(or_(IncomeStatement.source.is_(None), IncomeStatement.source != "issuer_report"))
            .subquery()
        )
        rows = (
            (await session.execute(select(ranked_income).where(ranked_income.c.rn == 1)))
            .mappings()
            .all()
        )

    return {_normalize_symbol(row["symbol"]): _to_float(row.get("revenue")) for row in rows}


def _expected_latest_trading_day(today: Optional[date] = None) -> date:
    """Most recent weekday on/before ``today`` (ignores VN holidays).

    Used only as a *staleness floor*: if the freshest screener snapshot predates
    this date, the Postgres universe is considered behind and the canonical Mongo
    corpus is consulted. Holidays are not modeled, so the floor is intentionally
    lenient (a holiday simply means Mongo will also be a day behind and the
    "only replace when Mongo is strictly fresher" guard prevents a downgrade).
    """

    anchor = today or date.today()
    while anchor.weekday() >= 5:  # 5=Sat, 6=Sun
        anchor -= timedelta(days=1)
    return anchor


def _coerce_to_date(value: Any) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except (TypeError, ValueError):
        return None


async def _load_latest_screener_rows_from_db(limit: int = 500) -> List[dict[str, Any]]:
    """Only a completed daily Universe can supply whole-market DB rows."""
    cache_result = await CacheManager().get_screener_data(
        symbol=None, source=None, allow_stale=True
    )
    if not cache_result.hit or not cache_result.data:
        return []
    rows = [_normalize_screener_row(row) for row in cache_result.data]
    rows = [row for row in rows if row.get("symbol")]
    rows.sort(key=lambda row: (row["market_cap"] is None, -(row["market_cap"] or 0), row["symbol"]))
    return rows[:limit]


async def _fetch_market_screener_rows(limit: int = 1500) -> List[dict[str, Any]]:
    cache_manager = CacheManager()
    screener_rows: List[dict[str, Any]] = []

    cache_result = await cache_manager.get_screener_data(
        symbol=None, source=None, allow_stale=True
    )
    if not cache_result.hit or not cache_result.data:
        raise RuntimeError("Verified screener Universe unavailable")
    screener_rows = [_normalize_screener_row(item) for item in cache_result.data]

    screener_rows = [row for row in screener_rows if row.get("symbol")]
    symbols = [row["symbol"] for row in screener_rows]
    metadata_map = await _load_stock_metadata(symbols)
    change_map = await _load_change_pct_map(symbols)

    for row in screener_rows:
        symbol = row["symbol"]
        metadata = metadata_map.get(symbol) or {}
        if not row.get("exchange") and metadata.get("exchange"):
            row["exchange"] = metadata.get("exchange")
        if not row.get("industry") and metadata.get("industry"):
            row["industry"] = metadata.get("industry")
        if not row.get("sector") and metadata.get("sector"):
            row["sector"] = metadata.get("sector")
        if row.get("change_pct") is None and not row.get("_session_returns_withheld") and symbol in change_map:
            row["change_pct"] = change_map[symbol]

    return screener_rows


def _canonical_price_frame(rows: List[Any]) -> pd.DataFrame:
    prices = []
    for row in rows:
        price = persisted_price_record(row)
        if price["price_unit"] == "unknown":
            continue
        prices.append({key: price.get(key) for key in ("symbol", "time", "close")})
    return pd.DataFrame(prices, columns=["symbol", "time", "close"])


async def _load_latest_technical_indicator_map(
    symbols: List[str],
) -> Dict[str, Dict[str, Optional[float]]]:
    unique_symbols = sorted({_normalize_symbol(symbol) for symbol in symbols if symbol})
    if not unique_symbols:
        return {}

    async with async_session_maker() as session:
        rows = (
            await session.execute(
                select(StockPrice)
                .where(
                    StockPrice.symbol.in_(unique_symbols),
                    StockPrice.interval == "1D",
                    StockPrice.time >= date.today() - timedelta(days=120),
                )
                .order_by(StockPrice.symbol, StockPrice.time)
            )
        ).scalars().all()

    frame = _canonical_price_frame(rows)
    indicators = {}
    for symbol, group in frame.groupby("symbol"):
        closes = pd.to_numeric(group["close"], errors="coerce").dropna()
        indicators[_normalize_symbol(symbol)] = {
            "calc_date": _serialize_datetime_like(group.iloc[-1]["time"]),
            "sma_20": float(closes.iloc[-20:].mean()) if len(closes) >= 20 else None,
            "sma_50": float(closes.iloc[-50:].mean()) if len(closes) >= 50 else None,
        }
    return indicators


async def _load_52_week_range_map(
    symbols: List[str],
    lookback_days: int = 380,
) -> Dict[str, Dict[str, Optional[float]]]:
    unique_symbols = sorted({_normalize_symbol(symbol) for symbol in symbols if symbol})
    if not unique_symbols:
        return {}

    start_date = date.today() - timedelta(days=lookback_days)

    async with async_session_maker() as session:
        rows = (
            await session.execute(
                select(StockPrice)
                .where(StockPrice.symbol.in_(unique_symbols))
                .where(StockPrice.interval == "1D")
                .where(StockPrice.time >= start_date)
            )
        ).scalars().all()

    ranges: Dict[str, Dict[str, Optional[float]]] = {}
    for row in rows:
        price = persisted_price_record(row)
        if price["price_unit"] == "unknown":
            continue
        values = ranges.setdefault(_normalize_symbol(price["symbol"]), {"high_52w": None, "low_52w": None})
        high, low = _to_float(price.get("high")), _to_float(price.get("low"))
        if high is not None:
            values["high_52w"] = max(values["high_52w"], high) if values["high_52w"] is not None else high
        if low is not None:
            values["low_52w"] = min(values["low_52w"], low) if values["low_52w"] is not None else low
    return ranges


def _build_market_breadth_rows(
    screener_rows: List[dict[str, Any]],
    technical_map: Dict[str, Dict[str, Optional[float]]],
    range_map: Dict[str, Dict[str, Optional[float]]],
) -> List[MarketBreadthExchangeData]:
    rows_by_exchange: Dict[str, List[dict[str, Any]]] = {"HOSE": [], "HNX": [], "UPCOM": []}

    for row in screener_rows:
        exchange = _normalize_text(row.get("exchange"))
        if exchange in rows_by_exchange:
            rows_by_exchange[exchange].append(row)

    payload: List[MarketBreadthExchangeData] = []
    for exchange in ["HOSE", "HNX", "UPCOM"]:
        exchange_rows = rows_by_exchange[exchange]
        total = len(exchange_rows)
        advancers = 0
        decliners = 0
        unchanged = 0
        above_sma20 = 0
        above_sma50 = 0
        sma20_eligible = 0
        sma50_eligible = 0
        new_highs_52w = 0
        new_lows_52w = 0
        unknown_change = 0

        for row in exchange_rows:
            symbol = _normalize_symbol(row.get("symbol"))
            price = _to_float(row.get("price"))
            change_pct = _to_float(row.get("change_pct"))
            session = row.get("market_session")
            if change_pct is None or (isinstance(session, dict) and session.get("status") in {"no_trade", "suspended"}):
                unknown_change += 1
            elif change_pct > 0:
                advancers += 1
            elif change_pct < 0:
                decliners += 1
            else:
                unchanged += 1

            technicals = technical_map.get(symbol) or {}
            sma_20 = _to_float(technicals.get("sma_20"))
            sma_50 = _to_float(technicals.get("sma_50"))
            if price not in (None, 0):
                if sma_20 not in (None, 0):
                    sma20_eligible += 1
                    if price > sma_20:
                        above_sma20 += 1
                if sma_50 not in (None, 0):
                    sma50_eligible += 1
                    if price > sma_50:
                        above_sma50 += 1

                ranges = range_map.get(symbol) or {}
                high_52w = _to_float(ranges.get("high_52w"))
                low_52w = _to_float(ranges.get("low_52w"))
                if high_52w not in (None, 0) and price >= high_52w * 0.999:
                    new_highs_52w += 1
                if low_52w not in (None, 0) and price <= low_52w * 1.001:
                    new_lows_52w += 1

        payload.append(
            MarketBreadthExchangeData(
                exchange=exchange,
                total=total,
                advancers=advancers,
                decliners=decliners,
                unchanged=unchanged,
                unknown_change=unknown_change,
                ad_ratio=(round(advancers / decliners, 2) if decliners > 0 else None),
                pct_above_sma20=(
                    round((above_sma20 / sma20_eligible) * 100, 1) if sma20_eligible > 0 else None
                ),
                pct_above_sma50=(
                    round((above_sma50 / sma50_eligible) * 100, 1) if sma50_eligible > 0 else None
                ),
                new_highs_52w=new_highs_52w,
                new_lows_52w=new_lows_52w,
            )
        )

    return payload


def _resolve_industry_bubble_metric(
    row: dict[str, Any],
    ratio_metrics: dict[str, Optional[float]],
    revenue_map: dict[str, Optional[float]],
    metric: str,
) -> Optional[float]:
    metric = str(metric or "").strip().lower()
    if metric == "market_cap":
        return _to_float(row.get("market_cap"))
    if metric == "volume":
        return _to_float(row.get("volume"))
    if metric == "revenue":
        return _to_float(revenue_map.get(row.get("symbol", "")))

    screener_map = {
        "pe_ratio": "pe",
        "pb_ratio": "pb",
        "ps_ratio": "ps",
    }
    screener_key = screener_map.get(metric)
    if screener_key:
        return _pick_optional_float(row.get(screener_key), ratio_metrics.get(metric))
    return _to_float(ratio_metrics.get(metric))


def _apply_snapshot_metrics_to_movers(
    payload: List[dict[str, Any]],
    metrics_map: Dict[str, dict[str, Any]],
) -> List[dict[str, Any]]:
    if not payload or not metrics_map:
        return payload

    for item in payload:
        symbol = _normalize_symbol(item.get("symbol"))
        metrics = metrics_map.get(symbol)
        if not metrics:
            continue
        session = metrics.get("market_session")
        if isinstance(session, dict):
            item["market_session"] = session
        if "trade_date" in metrics:
            item["trade_date"] = metrics["trade_date"]
        if metrics.get("_session_returns_withheld") or (
            isinstance(session, dict) and session.get("status") in {"no_trade", "suspended"}
        ):
            item["price_change_pct"] = None
            item["price_change"] = None
            if not isinstance(session, dict):
                item.pop("market_session", None)
            continue

        current_pct = _to_float(item.get("price_change_pct"))
        snapshot_pct = metrics.get("change_pct")
        if (current_pct is None or abs(current_pct) < 1e-9) and snapshot_pct is not None:
            item["price_change_pct"] = snapshot_pct
            current_pct = snapshot_pct

        price_value = _to_float(item.get("last_price"))
        snapshot_price = metrics.get("price")
        if price_value in (None, 0) and snapshot_price not in (None, 0):
            item["last_price"] = snapshot_price
            item["price_unit"] = metrics.get("price_unit", "unknown")
            item["price_change"] = None
            price_value = snapshot_price

        volume_value = _to_float(item.get("volume"))
        snapshot_volume = metrics.get("volume")
        if volume_value in (None, 0) and snapshot_volume not in (None, 0):
            item["volume"] = int(snapshot_volume)
            volume_value = snapshot_volume

        value_value = _to_float(item.get("value"))
        snapshot_value = metrics.get("value")
        if value_value in (None, 0) and snapshot_value not in (None, 0):
            item["value"] = snapshot_value
            value_value = snapshot_value

        if (
            value_value in (None, 0)
            and price_value not in (None, 0)
            and volume_value not in (None, 0)
        ):
            item["value"] = price_value * volume_value

        if not item.get("updated_at") and metrics.get("updated_at"):
            item["updated_at"] = metrics["updated_at"]

        current_change = _to_float(item.get("price_change"))
        if (
            (current_change is None or abs(current_change) < 1e-9)
            and current_pct is not None
            and price_value not in (None, 0)
            and abs(current_pct + 100.0) > 1e-6
        ):
            previous_price = price_value / (1.0 + (current_pct / 100.0))
            item["price_change"] = price_value - previous_price

    return payload


def _sort_top_movers(
    payload: List[dict[str, Any]], mover_type: str, limit: int
) -> List[dict[str, Any]]:
    def _effective_pct(item: dict[str, Any]) -> float | None:
        # QA-v4 D.3: when the provider omits `price_change_pct`, derive
        # one from `price_change` and `last_price` so a row with otherwise
        # valid data isn't silently dropped from gainers/losers.
        pct = _to_float(item.get("price_change_pct"))
        if pct is not None:
            return pct
        change = _to_float(item.get("price_change"))
        last = _to_float(item.get("price") or item.get("last_price"))
        if change is not None and last not in (None, 0):
            base = last - change
            if base not in (None, 0):
                return (change / base) * 100.0
        return None

    if mover_type == "gainer":
        rows = [item for item in payload if (_effective_pct(item) or 0.0) > 0]
        rows.sort(key=lambda item: _effective_pct(item) or 0.0, reverse=True)
        return rows[:limit]

    if mover_type == "loser":
        rows = [item for item in payload if (_effective_pct(item) or 0.0) < 0]
        rows.sort(key=lambda item: _effective_pct(item) or 0.0)
        return rows[:limit]

    if mover_type == "volume":
        rows = sorted(payload, key=lambda item: _to_float(item.get("volume")) or 0.0, reverse=True)
        return rows[:limit]

    if mover_type == "value":
        rows = sorted(payload, key=lambda item: _to_float(item.get("value")) or 0.0, reverse=True)
        return rows[:limit]

    return payload[:limit]


def _has_non_zero_top_mover_signal(payload: List[dict[str, Any]]) -> bool:
    for item in payload:
        change_pct = _to_float(item.get("price_change_pct"))
        if change_pct is not None and abs(change_pct) > 1e-9:
            return True
    return False


@cached(ttl=120, key_prefix="market_retained_mover_inputs")
async def _load_retained_mover_inputs() -> list[dict[str, Any]]:
    async with async_session_maker() as session:
        # Coverage is market-wide; exchange and membership restrictions come later.
        latest_session = await session.execute(text("""
            SELECT time FROM stock_prices
            WHERE interval = '1D'
            GROUP BY time
            HAVING COUNT(DISTINCT symbol) >= 10
            ORDER BY time DESC
            LIMIT 1
        """))
        latest_date = latest_session.scalar()
        if not latest_date:
            return []

        result = await session.execute(text("""
            SELECT current.symbol, current.time, current.close, current.volume,
                   current.value, current.source, stocks.exchange,
                   previous.close AS previous_close, previous.source AS previous_source
            FROM stock_prices AS current
            LEFT JOIN stocks ON stocks.symbol = current.symbol
            LEFT JOIN stock_prices AS previous ON previous.id = (
                SELECT prior.id FROM stock_prices AS prior
                WHERE prior.symbol = current.symbol AND prior.interval = '1D'
                  AND prior.time < current.time
                ORDER BY prior.time DESC
                LIMIT 1
            )
            WHERE current.interval = '1D' AND current.time = :latest_date
        """), {"latest_date": latest_date})
        return [dict(row) for row in result.mappings()]


async def _build_last_session_top_movers(
    index: str, mover_type: str, limit: int
) -> List[dict[str, Any]]:
    if mover_type not in TOP_MOVER_TYPES:
        return []

    vn30_symbols = {
        symbol.upper()
        for symbol in (VN_SECTORS.get("vn30").symbols if VN_SECTORS.get("vn30") else [])
    } if index == "VN30" else None
    exchange_allow = TOP_MOVER_INDEX_EXCHANGE.get(index)
    now_ict = datetime.now(ZoneInfo(settings.vn_timezone))
    close_time = market_time.fromisoformat(settings.intraday_market_close)
    session_anchor = now_ict.date()
    if now_ict.time() < close_time:
        session_anchor -= timedelta(days=1)
    expected_session = latest_market_business_day(
        session_anchor, {date.fromisoformat(day) for day in settings.market_holiday_dates}
    )
    rows = []
    for row in await _load_retained_mover_inputs():
        symbol = str(row.get("symbol") or "").upper()
        if not symbol or (vn30_symbols is not None and symbol not in vn30_symbols):
            continue
        if exchange_allow and str(row.get("exchange") or "").upper() not in exchange_allow:
            continue
        latest = persisted_price_record(row)
        if latest["price_unit"] == "unknown":
            continue
        if mover_type in {"volume", "value"} and _to_float(latest.get(mover_type)) is None:
            continue

        previous = persisted_price_record({
            "close": row.get("previous_close"), "source": row.get("previous_source"),
        })
        close = _to_float(latest.get("close"))
        previous_close = _to_float(previous.get("close")) if previous["price_unit"] == latest["price_unit"] else None
        price_change = change_pct = None
        if close is not None and previous_close not in (None, 0):
            price_change = _to_float(close - previous_close)
            change_pct = _to_float((close - previous_close) / previous_close * 100.0)
        if mover_type in {"gainer", "loser"} and change_pct is None:
            continue
        observed = latest["time"]
        session_label = observed.isoformat() if hasattr(observed, "isoformat") else str(observed)
        observed_date = _coerce_to_date(observed)
        rows.append({
            "symbol": symbol, "index": index,
            "last_price": close, "price_unit": latest["price_unit"],
            "price_source": latest.get("price_source"), "source": latest.get("source"),
            "price_change": price_change, "price_change_pct": change_pct,
            "volume": _to_float(latest.get("volume")), "value": _to_float(latest.get("value")),
            "avg_volume_20d": None, "volume_spike_pct": None,
            "updated_at": session_label, "is_last_session": True,
            "session_label": session_label,
            "is_stale": bool(observed_date and observed_date < expected_session),
        })
    return _sort_top_movers(rows, mover_type=mover_type, limit=limit)


async def _build_snapshot_top_movers(
    index: str, mover_type: str, limit: int
) -> List[dict[str, Any]]:
    cache_manager = CacheManager()
    cache_result = await cache_manager.get_screener_data(
        symbol=None,
        source=settings.vnstock_source,
        allow_stale=True,
    )
    if not cache_result.data:
        return []

    vn30_symbols = {
        symbol.upper()
        for symbol in (VN_SECTORS.get("vn30").symbols if VN_SECTORS.get("vn30") else [])
    }

    rows: List[dict[str, Any]] = []
    for item in cache_result.data:
        symbol = _normalize_symbol(getattr(item, "symbol", None))
        if not symbol:
            continue

        if index == "VN30" and symbol not in vn30_symbols:
            continue

        exchange = _normalize_symbol(getattr(item, "exchange", None))
        if index in TOP_MOVER_INDEX_EXCHANGE and exchange:
            allowed_exchanges = TOP_MOVER_INDEX_EXCHANGE[index]
            if exchange not in allowed_exchanges:
                continue

        extended_metrics = (
            getattr(item, "extended_metrics", None)
            if isinstance(getattr(item, "extended_metrics", None), dict)
            else {}
        )

        price_record = screener_price_record(item)
        price = _to_float(price_record.get("price")) if price_record["price_unit"] != "unknown" else None
        volume = _to_float(
            _first_non_none(getattr(item, "volume", None), extended_metrics.get("volume"))
        )
        session, returns_withheld = _snapshot_session_projection(item, extended_metrics)
        change_pct = None if returns_withheld else _extract_snapshot_change_pct(extended_metrics)
        value = _extract_snapshot_value_traded(extended_metrics)
        if value in (None, 0) and price not in (None, 0) and volume not in (None, 0):
            value = price * volume

        rows.append(
            {
                "symbol": symbol,
                "price": price,
                "price_unit": price_record["price_unit"],
                "trade_date": _coerce_to_date(getattr(item, "trade_date", None)),
                "volume": volume,
                "change_pct": change_pct,
                "market_session": session,
                "_session_returns_withheld": returns_withheld,
                "value": value,
                "updated_at": _serialize_datetime_like(
                    _first_non_none(
                        extended_metrics.get("updated_at"),
                        getattr(item, "updated_at", None),
                        getattr(item, "snapshot_date", None),
                    )
                ),
            }
        )

    if not rows:
        return []

    missing_change_symbols = [
        row["symbol"] for row in rows
        if row.get("change_pct") is None
        and not row.get("_session_returns_withheld")
    ]
    if missing_change_symbols:
        change_map = await _load_change_pct_map(missing_change_symbols)
        for row in rows:
            if row.get("change_pct") is None and not row.get("_session_returns_withheld") and row["symbol"] in change_map:
                row["change_pct"] = change_map[row["symbol"]]

    sorted_rows = _sort_top_movers(
        [
            {
                "symbol": row["symbol"],
                "price_change_pct": row.get("change_pct"),
                "last_price": row.get("price"),
                "price_unit": row.get("price_unit"),
                "trade_date": row.get("trade_date"),
                "volume": row.get("volume"),
                "value": row.get("value"),
            }
            for row in rows
        ],
        mover_type=mover_type,
        limit=limit,
    )

    session_by_symbol = {row["symbol"]: row.get("market_session") for row in rows}
    payload: List[dict[str, Any]] = []
    for row in sorted_rows:
        last_price = _to_float(row.get("last_price"))
        change_pct = _to_float(row.get("price_change_pct"))
        price_change = None
        if (
            last_price not in (None, 0)
            and change_pct is not None
            and abs(change_pct + 100.0) > 1e-6
        ):
            previous_price = last_price / (1.0 + (change_pct / 100.0))
            price_change = last_price - previous_price

        payload.append(
            {
                "symbol": row.get("symbol"),
                "index": index,
                "last_price": last_price,
                "price_unit": row.get("price_unit"),
                "trade_date": row["trade_date"].isoformat() if row.get("trade_date") else None,
                "price_change": price_change,
                "price_change_pct": change_pct,
                "volume": row.get("volume"),
                "value": row.get("value"),
                "avg_volume_20d": None,
                "volume_spike_pct": None,
                "updated_at": row.get("updated_at"),
                "market_session": session_by_symbol.get(row.get("symbol")),
            }
        )

    return payload[:limit]


def _clean_rss_description(raw_description: Optional[str]) -> Optional[str]:
    if not raw_description:
        return None

    plain_text = BeautifulSoup(raw_description, "html.parser").get_text(" ", strip=True)
    if not plain_text:
        return None

    return plain_text[:280]


@router.get(
    "/heatmap",
    response_model=HeatmapResponse,
    summary="Get Market Heatmap Data",
    description="Get aggregated market data for treemap visualization. Supports grouping by sector/industry.",
)
@cached(ttl=120, key_prefix="market_heatmap_v3_cap_lineage")
@_market_deadline
async def get_heatmap_data(
    group_by: str = Query(
        default="sector",
        pattern=r"^(sector|industry|vn30|hnx30)$",
        description="Group stocks by: sector, industry, vn30, or hnx30",
    ),
    color_metric: str = Query(
        default="change_pct",
        pattern=r"^(change_pct|weekly_pct|monthly_pct|ytd_pct)$",
        description="Metric for color intensity: change_pct, weekly_pct, monthly_pct, ytd_pct",
    ),
    size_metric: str = Query(
        default="market_cap",
        pattern=r"^(market_cap|volume|value_traded)$",
        description="Metric for rectangle size: market_cap, volume, value_traded",
    ),
    exchange: str = Query(
        default="HOSE",
        pattern=r"^(HOSE|HNX|UPCOM|ALL)$",
        description="Exchange filter: HOSE, HNX, UPCOM, or ALL",
    ),
    limit: int = Query(
        default=200,
        ge=1,
        le=2000,
        description="Maximum stocks to include",
    ),
    use_cache: bool = Query(
        default=True,
        description="Use cached data if available",
    ),
) -> HeatmapResponse:
    """
    Fetch market heatmap data with sector/industry grouping.

    ## Features
    - **Treemap Visualization**: Rectangle size by market cap, color by price change
    - **Grouping**: By sector, industry, or index (VN30, HNX30)
    - **Metrics**: Customizable color and size metrics

    ## Use Cases
    - Market overview dashboard
    - Sector performance analysis
    - Visual stock screening
    """
    cache_manager = CacheManager()

    # Step 1: Fetch screener data (with cache support)
    try:
        params = StockScreenerParams(
            symbol=None,
            exchange=exchange,
            limit=limit,
            source=settings.vnstock_source,
            include_ratios=False,
        )

        # Try cache first
        screener_data: list[Any] = []
        cached = False
        partial = True

        if use_cache:
            try:
                cache_result = await cache_manager.get_screener_data(
                    symbol=None,
                    source=settings.vnstock_source,
                    allow_stale=True,
                )

                if cache_result.hit and cache_result.data:
                    freshness = "fresh" if cache_result.is_fresh else "stale"
                    logger.info(
                        "Using %s cached screener data for heatmap (%d records)",
                        freshness,
                        len(cache_result.data),
                    )
                    screener_data = list(cache_result.data)
                    cached = True
                    partial = not cache_result.hit
            except Exception as e:
                logger.warning(f"Cache lookup failed for heatmap: {e}")

        # Fetch from API if no cache
        if not screener_data:
            # Reuse the verified daily partition after hours. A live provider
            # response is request-limited and cannot certify full coverage.
            try:
                db_rows = await _load_latest_screener_rows_from_db(limit=limit)
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("Heatmap DB screener fallback failed: %s", exc)
                db_rows = []
            if db_rows:
                screener_data = db_rows
                partial = len(db_rows) >= limit
                logger.info("Heatmap served from verified screener partition (%d rows)", len(db_rows))

        if not screener_data:
            screener_data = await _fetch_heatmap_screener(params)
            logger.info(f"Fetched {len(screener_data)} stocks from API for heatmap")

        # Step 2: Normalize input rows and enrich missing metadata/returns from DB snapshots.
        heatmap_tools = HeatmapRowTools(
            normalize_symbol=_normalize_symbol,
            normalize_text=_normalize_text,
            to_float=_to_float,
            resolve_sector_name=_resolve_sector_name,
        )
        vn30_symbols = frozenset(
            symbol.upper()
            for symbol in (VN_SECTORS.get("vn30").symbols if VN_SECTORS.get("vn30") else [])
        )

        normalized_rows = normalize_heatmap_rows(screener_data, _normalize_screener_row)
        symbols = collect_heatmap_symbols(normalized_rows)
        metadata_map = await _load_stock_metadata(symbols)
        change_map = await _load_change_pct_map(symbols)
        normalized_rows = enrich_heatmap_rows(normalized_rows, metadata_map, change_map)
        normalized_rows = filter_heatmap_rows_by_exchange(normalized_rows, exchange)

        hnx30_symbols = (
            frozenset(resolve_hnx30_symbols(normalized_rows, heatmap_tools))
            if group_by == "hnx30"
            else frozenset()
        )
        group_builder = HeatmapGroupBuilder(
            config=HeatmapGroupConfig(
                group_by=group_by,
                color_metric=color_metric,
                size_metric=size_metric,
                hnx30_symbols=hnx30_symbols,
                vn30_symbols=vn30_symbols,
            ),
            tools=heatmap_tools,
            stock_factory=HeatmapStock,
        )

        # Step 3: Group stocks by selected view
        groups = build_heatmap_groups(normalized_rows, group_builder)

        # If cached payload is stale/sparse enough to produce an empty heatmap,
        # fall back to a fresh provider fetch once before returning empty data.
        if cached and not groups:
            logger.info("Cached screener data produced empty heatmap; retrying with fresh fetch")
            screener_data = await _fetch_heatmap_screener(params)

            refreshed_rows = normalize_heatmap_rows(
                screener_data,
                _normalize_screener_row,
            )
            refreshed_symbols = collect_heatmap_symbols(refreshed_rows)
            refreshed_metadata = await _load_stock_metadata(refreshed_symbols)
            refreshed_change_map = await _load_change_pct_map(refreshed_symbols)
            refreshed_rows = enrich_heatmap_rows(
                refreshed_rows,
                refreshed_metadata,
                refreshed_change_map,
            )
            refreshed_rows = filter_heatmap_rows_by_exchange(refreshed_rows, exchange)

            if group_by == "hnx30":
                hnx30_symbols = frozenset(resolve_hnx30_symbols(refreshed_rows, heatmap_tools))
                group_builder = HeatmapGroupBuilder(
                    config=HeatmapGroupConfig(
                        group_by=group_by,
                        color_metric=color_metric,
                        size_metric=size_metric,
                        hnx30_symbols=hnx30_symbols,
                        vn30_symbols=vn30_symbols,
                    ),
                    tools=heatmap_tools,
                    stock_factory=HeatmapStock,
                )

            groups = build_heatmap_groups(refreshed_rows, group_builder)
            normalized_rows = refreshed_rows
            cached = False
            partial = True

        if group_by == "hnx30":
            partial = partial or any(
                (row.get("exchange") or "").upper() == "HNX" and row.get("market_cap") is None
                for row in normalized_rows
            )
        elif size_metric == "market_cap":
            partial = partial or any(
                row.get("market_cap") is None
                and (group_by != "vn30" or row["symbol"] in vn30_symbols)
                and (_to_float(row.get("price")) or 0) > 0
                for row in normalized_rows
            )

        # Step 5: Create sector aggregations
        sectors = build_heatmap_sectors(
            groups,
            HeatmapSectorBuilder(sector_factory=SectorGroup),
        )
        total_stocks = sum(len(s.stocks) for s in sectors)

        # Price bars can be current while the rows supplying constituent weights are old.
        included_symbols = {stock.symbol for sector in sectors for stock in sector.stocks}
        included_rows = [row for row in normalized_rows if row["symbol"] in included_symbols]
        price_updated_at = await _load_latest_price_time(list(included_symbols))
        snapshot_updated_at = _latest_timestamp([row.get("updated_at") for row in included_rows])
        constituent_dates = [
            day for row in included_rows
            if (day := _coerce_to_date(row.get("constituent_date"))) is not None
        ]
        constituents_as_of = (
            min(constituent_dates)
            if included_rows and len(constituent_dates) == len(included_rows) else None
        )
        updated_at = price_updated_at or snapshot_updated_at

        return HeatmapResponse(
            count=total_stocks,
            group_by=group_by,
            color_metric=color_metric,
            size_metric=size_metric,
            sectors=sectors,
            cached=cached,
            partial=partial,
            updated_at=updated_at,
            price_updated_at=price_updated_at,
            constituents_as_of=constituents_as_of.isoformat() if constituents_as_of else None,
            constituents_stale=(
                constituents_as_of < _expected_latest_trading_day()
                if constituents_as_of else False
            ),
        )

    except ProviderTimeoutError as e:
        logger.warning("Heatmap provider timeout: %s", e.message)
        raise HTTPException(status_code=503, detail=e.message) from e
    except ProviderError as e:
        logger.warning("Heatmap provider unavailable: %s", e.message)
        raise HTTPException(status_code=503, detail=e.message) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/foreign-flow-leaderboard", response_model=ForeignFlowLeaderboardResponse)
async def get_foreign_flow_leaderboard(
    limit: int = Query(default=10, ge=1, le=50),
    metric: Literal["net_volume", "net_value"] = Query(default="net_volume"),
    window: Literal["1D", "5D", "20D"] = Query(default="1D"),
    db: AsyncSession = Depends(get_db),
) -> ForeignFlowLeaderboardResponse:
    window_size = {"1D": 1, "5D": 5, "20D": 20}[window]
    metric_column = ForeignTrading.net_volume if metric == "net_volume" else ForeignTrading.net_value
    completed_dates = await _load_completed_foreign_settlement_dates(db, window_size * 20)
    settlement_dates = (
        list(
            (
                await db.scalars(
                    select(ForeignTrading.trade_date)
                    .where(
                        ForeignTrading.trade_date.in_(completed_dates),
                        metric_column.is_not(None),
                    )
                    .distinct()
                    .order_by(ForeignTrading.trade_date.desc())
                    .limit(window_size)
                )
            ).all()
        )
        if completed_dates
        else []
    )
    source = "VNIBB stored foreign_trading"
    source_precedence = ["completed daily_trading sync", f"foreign_trading.{metric}"]
    metric_unit: Literal["shares", "provider_native_value"] = (
        "shares" if metric == "net_volume" else "provider_native_value"
    )
    if not settlement_dates:
        return ForeignFlowLeaderboardResponse(
            requested_metric=metric,
            requested_window=window,
            metric_unit=metric_unit,
            available_settlement_dates=0,
            window_coverage=f"0/{window_size} settlement dates",
            settlement_dates=[],
            source=source,
            source_precedence=source_precedence,
            freshness="Settlement date unavailable",
            fallback_used=False,
            universe_symbols=0,
            symbols_covered=0,
            symbols_unavailable=0,
            available_fields=[],
            breadth=ForeignFlowBreadth(positive=0, negative=0, flat=0),
            top_net_buy=[],
            top_net_sell=[],
        )

    ending_date = settlement_dates[0]
    universe_symbols = list(
        (
            await db.scalars(
                select(ForeignTrading.symbol)
                .where(ForeignTrading.trade_date == ending_date)
                .distinct()
                .order_by(ForeignTrading.symbol.asc())
            )
        ).all()
    )
    stored_rows = (
        await db.execute(
            select(
                ForeignTrading.symbol,
                ForeignTrading.trade_date,
                ForeignTrading.net_volume,
                ForeignTrading.net_value,
            )
            .where(
                ForeignTrading.symbol.in_(universe_symbols),
                ForeignTrading.trade_date.in_(settlement_dates),
            )
            .order_by(ForeignTrading.symbol.asc(), ForeignTrading.trade_date.desc())
        )
    ).all()
    by_symbol: dict[str, dict[date, tuple[Any, Any]]] = defaultdict(dict)
    for symbol, trade_date, net_volume, net_value in stored_rows:
        by_symbol[symbol][trade_date] = (net_volume, net_value)

    normalized: list[ForeignFlowRow] = []
    for symbol in universe_symbols:
        observations = by_symbol[symbol]
        parsed_fields: dict[str, list[float] | None] = {}
        for field_index, field_name in enumerate(("net_volume", "net_value")):
            raw_values = [
                observations.get(settlement_date, (None, None))[field_index]
                for settlement_date in settlement_dates
            ]
            values = [
                int(value) if field_name == "net_volume" and value is not None else _to_float(value)
                for value in raw_values
            ]
            parsed_fields[field_name] = values if all(value is not None for value in values) else None
        selected_values = parsed_fields[metric]
        if selected_values is None:
            continue
        volume_values = parsed_fields["net_volume"]
        value_values = parsed_fields["net_value"]
        normalized.append(
            ForeignFlowRow(
                symbol=symbol,
                net_volume=int(sum(volume_values)) if volume_values is not None else None,
                net_value=sum(value_values) if value_values is not None else None,
                observations=len(settlement_dates),
                settlement_dates=settlement_dates,
            )
        )

    def selected_value(row: ForeignFlowRow) -> float:
        value = row.net_volume if metric == "net_volume" else row.net_value
        return float(value) if value is not None else 0.0

    return ForeignFlowLeaderboardResponse(
        trade_date=ending_date,
        requested_metric=metric,
        requested_window=window,
        metric_unit=metric_unit,
        available_settlement_dates=len(settlement_dates),
        window_coverage=f"{len(settlement_dates)}/{window_size} settlement dates",
        settlement_dates=settlement_dates,
        source=source,
        source_precedence=source_precedence,
        freshness=f"Settlement end {ending_date.isoformat()}",
        fallback_used=False,
        universe_symbols=len(universe_symbols),
        symbols_covered=len(normalized),
        symbols_unavailable=len(universe_symbols) - len(normalized),
        available_fields=[
            field_name
            for field_name in ("net_volume", "net_value")
            if normalized and all(getattr(row, field_name) is not None for row in normalized)
        ],
        breadth=ForeignFlowBreadth(
            positive=sum(selected_value(row) > 0 for row in normalized),
            negative=sum(selected_value(row) < 0 for row in normalized),
            flat=sum(selected_value(row) == 0 for row in normalized),
        ),
        top_net_buy=sorted(
            (row for row in normalized if selected_value(row) > 0),
            key=lambda row: (-selected_value(row), row.symbol),
        )[:limit],
        top_net_sell=sorted(
            (row for row in normalized if selected_value(row) < 0),
            key=lambda row: (selected_value(row), row.symbol),
        )[:limit],
    )


@router.get("/indices", response_model=MarketIndicesResponse)
@cached(key_prefix="market_indices_v3")
@_market_deadline
async def get_market_indices(
    limit: int = Query(default=10, ge=1, le=20),
    db: AsyncSession = Depends(get_db),
) -> MarketIndicesResponse:
    db_rows: list[dict[str, Any]] = []
    owns_read_transaction = not db.in_transaction() and not (db.new or db.dirty or db.deleted)
    try:
        db_rows = await _load_latest_market_indices_from_db(db)
    except Exception as db_error:
        if not owns_read_transaction:
            raise
        logger.warning(f"Market indices DB fallback failed: {db_error}")
    finally:
        if owns_read_transaction and db.in_transaction():
            await db.rollback()

    required_codes = MARKET_INDEX_ORDER[: min(limit, len(MARKET_INDEX_ORDER))]
    stored_codes = {_normalize_market_index_code(row.get("index_name")) for row in db_rows}
    if all(code in stored_codes for code in required_codes):
        rows = db_rows[:limit]
        return MarketIndicesResponse(
            count=len(rows),
            data=rows,
            updated_at=_latest_timestamp([row.get("time") for row in rows]),
            source="db_fallback",
        )

    try:
        try:
            yahoo_rows = await _await_market_provider(
                ("indices", "yahoo"), _fetch_yahoo_market_indices, MARKET_YAHOO_TIMEOUT_SECONDS
            )
        except TimeoutError:
            yahoo_rows = []
        yahoo_codes = {
            code
            for code in (
                _normalize_market_index_code(row.get("index_name") or row.get("index_code"))
                for row in yahoo_rows
            )
            if code
        }

        provider_rows: list[dict[str, Any]] = []
        if any(code not in yahoo_codes for code in required_codes):
            try:
                indices = await _await_market_provider(
                    ("indices", "vnstock"),
                    lambda: VnstockMarketOverviewFetcher.fetch(MarketOverviewQueryParams()),
                    MARKET_PROVIDER_TIMEOUT_SECONDS,
                )
            except TimeoutError as exc:
                raise ProviderTimeoutError("vnstock", MARKET_PROVIDER_TIMEOUT_SECONDS) from exc
            provider_rows = [
                item.model_dump(mode="json", by_alias=False)
                if hasattr(item, "model_dump")
                else item
                for item in indices
            ]
            source = "yahoo_finance+vnstock_fallback"
        else:
            source = "yahoo_finance+db_fallback"

        merged = _merge_market_index_rows(db_rows, [*yahoo_rows, *provider_rows])

        if merged:
            rows = merged[:limit]
            return MarketIndicesResponse(
                count=len(rows),
                data=rows,
                updated_at=_latest_timestamp(
                    [
                        _first_non_none(row.get("time"), row.get("updated_at"), row.get("date"))
                        for row in rows
                    ]
                ),
                source=source,
            )

        rows = db_rows[:limit]
        return MarketIndicesResponse(
            count=len(rows),
            data=rows,
            updated_at=_latest_timestamp(
                [
                    _first_non_none(row.get("time"), row.get("updated_at"), row.get("date"))
                    for row in rows
                ]
            ),
            source="db_fallback",
        )
    except Exception as e:
        logger.warning(f"Market indices fetch failed: {e}")
        if db_rows:
            rows = db_rows[:limit]
            return MarketIndicesResponse(
                count=len(rows),
                data=rows,
                updated_at=_latest_timestamp(
                    [
                        _first_non_none(row.get("time"), row.get("updated_at"), row.get("date"))
                        for row in rows
                    ]
                ),
                source="db_fallback",
                error=str(e),
            )
        return MarketIndicesResponse(count=0, data=[], source="unavailable", error=str(e))


@router.get("/breadth", response_model=MarketBreadthResponse)
@cached(ttl=120, key_prefix="market_breadth_v2")
async def get_market_breadth() -> MarketBreadthResponse:
    try:
        screener_rows = await _fetch_market_screener_rows(limit=1500)
        symbols = [row["symbol"] for row in screener_rows if row.get("symbol")]
        technical_map = await _load_latest_technical_indicator_map(symbols)
        range_map = await _load_52_week_range_map(symbols)
        rows = _build_market_breadth_rows(screener_rows, technical_map, range_map)

        latest_updates = [row.get("updated_at") for row in screener_rows]
        latest_updates.extend(
            technical.get("calc_date")
            for technical in technical_map.values()
            if technical.get("calc_date")
        )

        return MarketBreadthResponse(
            count=len(rows),
            data=rows,
            updated_at=_latest_timestamp(latest_updates),
        )
    except Exception as exc:
        logger.warning("Market breadth fetch failed: %s", exc)
        return MarketBreadthResponse(count=0, data=[], error="Verified screener Universe unavailable")


@router.get("/earnings-season", response_model=EarningsSeasonResponse)
@cached(ttl=600, key_prefix="earnings_season")
async def get_earnings_season(
    limit: int = Query(default=25, ge=5, le=100),
    exchange: Optional[str] = Query(default=None),
    db: AsyncSession = Depends(get_db),
) -> EarningsSeasonResponse:
    exchange_filter = _normalize_text(exchange)
    normalized_exchange = exchange_filter.upper() if exchange_filter else None

    latest_quarter_rows = (
        select(
            IncomeStatement.symbol.label("symbol"),
            IncomeStatement.period.label("period"),
            IncomeStatement.fiscal_year.label("fiscal_year"),
            IncomeStatement.fiscal_quarter.label("fiscal_quarter"),
            IncomeStatement.revenue.label("revenue"),
            IncomeStatement.gross_profit.label("gross_profit"),
            IncomeStatement.net_income.label("net_income"),
            IncomeStatement.eps.label("eps"),
            IncomeStatement.updated_at.label("updated_at"),
            func.row_number()
            .over(
                partition_by=IncomeStatement.symbol,
                order_by=(
                    IncomeStatement.fiscal_year.desc(),
                    IncomeStatement.fiscal_quarter.desc(),
                    IncomeStatement.updated_at.desc(),
                ),
            )
            .label("rn"),
        )
        .where(IncomeStatement.period_type == "quarter")
        .where(or_(IncomeStatement.source.is_(None), IncomeStatement.source != "issuer_report"))
        .subquery()
    )

    current_stmt = (
        select(
            latest_quarter_rows,
            Stock.company_name.label("company_name"),
            Stock.short_name.label("short_name"),
            Stock.exchange.label("exchange"),
        )
        .join(Stock, Stock.symbol == latest_quarter_rows.c.symbol)
        .where(latest_quarter_rows.c.rn == 1)
    )
    if normalized_exchange in {"HOSE", "HNX", "UPCOM"}:
        current_stmt = current_stmt.where(Stock.exchange == normalized_exchange)

    current_stmt = current_stmt.order_by(
        latest_quarter_rows.c.fiscal_year.desc(),
        latest_quarter_rows.c.fiscal_quarter.desc(),
        latest_quarter_rows.c.updated_at.desc(),
    ).limit(limit * 3)

    current_rows = (await db.execute(current_stmt)).mappings().all()
    if not current_rows:
        return EarningsSeasonResponse(count=0, data=[])

    symbols = [str(row["symbol"]).upper() for row in current_rows if row.get("symbol")]
    previous_years = {int(row["fiscal_year"]) - 1 for row in current_rows if row.get("fiscal_year")}
    previous_quarters = {
        int(row["fiscal_quarter"]) for row in current_rows if row.get("fiscal_quarter")
    }

    previous_rows_stmt = (
        select(
            IncomeStatement.symbol,
            IncomeStatement.fiscal_year,
            IncomeStatement.fiscal_quarter,
            IncomeStatement.revenue,
            IncomeStatement.gross_profit,
            IncomeStatement.net_income,
            IncomeStatement.eps,
        )
        .where(IncomeStatement.period_type == "quarter")
        .where(or_(IncomeStatement.source.is_(None), IncomeStatement.source != "issuer_report"))
        .where(IncomeStatement.symbol.in_(symbols))
        .where(IncomeStatement.fiscal_year.in_(previous_years))
        .where(IncomeStatement.fiscal_quarter.in_(previous_quarters))
    )
    previous_rows = (await db.execute(previous_rows_stmt)).mappings().all()
    previous_map = {
        (
            str(row["symbol"]).upper(),
            int(row["fiscal_year"]),
            int(row["fiscal_quarter"]),
        ): row
        for row in previous_rows
        if row.get("symbol") and row.get("fiscal_year") and row.get("fiscal_quarter")
    }

    season_label = _quarter_label(
        current_rows[0].get("fiscal_year"), current_rows[0].get("fiscal_quarter")
    )
    payload: list[EarningsSeasonItem] = []

    for row in current_rows:
        symbol = str(row["symbol"]).upper()
        fiscal_year = int(row["fiscal_year"])
        fiscal_quarter = int(row["fiscal_quarter"])
        previous = previous_map.get((symbol, fiscal_year - 1, fiscal_quarter))

        revenue = _to_float(row.get("revenue"))
        gross_profit = _to_float(row.get("gross_profit"))
        net_income = _to_float(row.get("net_income"))
        eps = _to_float(row.get("eps"))
        previous_revenue = _to_float(previous.get("revenue") if previous else None)
        previous_gross_profit = _to_float(previous.get("gross_profit") if previous else None)
        previous_net_income = _to_float(previous.get("net_income") if previous else None)

        gross_margin = _margin_rate(gross_profit, revenue)
        previous_margin = _margin_rate(previous_gross_profit, previous_revenue)
        margin_delta = (
            None
            if gross_margin is None or previous_margin is None
            else round(gross_margin - previous_margin, 2)
        )
        revenue_yoy = _growth_rate(revenue, previous_revenue)
        earnings_yoy = _growth_rate(net_income, previous_net_income)
        signal, score = _earnings_signal(revenue_yoy, earnings_yoy, margin_delta)

        payload.append(
            EarningsSeasonItem(
                symbol=symbol,
                name=_normalize_text(row.get("short_name"))
                or _normalize_text(row.get("company_name"))
                or symbol,
                exchange=_normalize_text(row.get("exchange")),
                period=_quarter_label(fiscal_year, fiscal_quarter)
                or _normalize_text(row.get("period"))
                or "-",
                updated_at=_serialize_datetime_like(row.get("updated_at")),
                revenue=revenue,
                net_income=net_income,
                eps=eps,
                gross_margin=gross_margin,
                revenue_yoy=revenue_yoy,
                earnings_yoy=earnings_yoy,
                gross_margin_delta=margin_delta,
                score=score,
                signal=signal,
            )
        )

    payload.sort(
        key=lambda item: (
            _earnings_period_sort_key(item.period),
            item.score or 0,
            item.updated_at or "",
        ),
        reverse=True,
    )

    trimmed_payload = payload[:limit]
    updated_at = _latest_timestamp([item.updated_at for item in trimmed_payload])
    if trimmed_payload and season_label is None:
        season_label = trimmed_payload[0].period

    return EarningsSeasonResponse(
        count=len(trimmed_payload),
        season=season_label,
        data=trimmed_payload,
        updated_at=updated_at,
    )


@router.get("/industry-bubble", response_model=IndustryBubbleResponse)
@cached(ttl=300, key_prefix="industry_bubble_v3_cap_lineage")
@_market_deadline
async def get_industry_bubble(
    symbol: str = Query(..., description="Reference symbol used to determine sector"),
    x_metric: str = Query(
        default="pb_ratio",
        pattern=r"^(pe_ratio|pb_ratio|ps_ratio|roe|roa|roic|debt_to_equity|revenue_growth|earnings_growth|market_cap)$",
    ),
    y_metric: str = Query(
        default="pe_ratio",
        pattern=r"^(pe_ratio|pb_ratio|ps_ratio|roe|roa|roic|debt_to_equity|revenue_growth|earnings_growth|market_cap)$",
    ),
    size_metric: str = Query(
        default="market_cap",
        pattern=r"^(market_cap|volume|revenue)$",
    ),
    top_n: int = Query(default=20, ge=5, le=50),
) -> IndustryBubbleResponse:
    reference_symbol = _normalize_symbol(symbol)
    if not reference_symbol:
        raise HTTPException(status_code=400, detail="Reference symbol is required")

    cache_manager = CacheManager()
    screener_rows: List[dict[str, Any]] = []
    fresh_rows: list[dict[str, Any]] | None = None

    async def _fetch_fresh_rows() -> List[dict[str, Any]]:
        nonlocal fresh_rows
        params = StockScreenerParams(
            symbol=None,
            exchange="ALL",
            limit=500,
            source=settings.vnstock_source,
        )
        try:
            screener_data = await _await_market_provider(
                ("industry_bubble", tuple(sorted(params.model_dump().items()))),
                lambda: VnstockScreenerFetcher.fetch(params),
                HEATMAP_FETCH_TIMEOUT_SECONDS,
            )
        except TimeoutError as exc:
            error = ProviderTimeoutError("vnstock", HEATMAP_FETCH_TIMEOUT_SECONDS)
            raise HTTPException(status_code=503, detail=error.message) from exc
        except ProviderError as exc:
            raise HTTPException(status_code=503, detail=exc.message) from exc
        fresh_rows = [_normalize_screener_row(item) for item in screener_data]
        fresh_rows = [row for row in fresh_rows if row.get("symbol")]
        if not fresh_rows:
            raise HTTPException(
                status_code=503, detail="Industry bubble screener data unavailable"
            )
        return fresh_rows

    try:
        cache_result = await cache_manager.get_screener_data(
            symbol=None,
            source=settings.vnstock_source,
            allow_stale=True,
        )
        if cache_result.data:
            screener_rows = [_normalize_screener_row(item) for item in cache_result.data]
    except Exception as exc:
        logger.warning("Industry bubble cache lookup failed: %s", exc)

    try:
        db_rows = await _load_latest_screener_rows_from_db(limit=500)
        if db_rows:
            merged_rows = {row["symbol"]: row for row in db_rows if row.get("symbol")}
            for row in screener_rows:
                ticker = row.get("symbol")
                if not ticker:
                    continue
                merged_rows[ticker] = {**merged_rows.get(ticker, {}), **row}
            screener_rows = list(merged_rows.values())
    except Exception as exc:
        logger.warning("Industry bubble DB screener fallback failed: %s", exc)

    if not screener_rows:
        screener_rows = await _fetch_fresh_rows()

    screener_rows = [row for row in screener_rows if row.get("symbol")]
    symbols = [row["symbol"] for row in screener_rows]
    metadata_map = await _load_stock_metadata(symbols)
    change_map = await _load_change_pct_map(symbols)
    ratio_map = await _load_latest_ratio_metrics(symbols)
    revenue_map = await _load_latest_income_revenue(symbols)

    for row in screener_rows:
        ticker = row["symbol"]
        metadata = metadata_map.get(ticker) or {}
        if not row.get("exchange") and metadata.get("exchange"):
            row["exchange"] = metadata.get("exchange")
        if not row.get("industry") and metadata.get("industry"):
            row["industry"] = metadata.get("industry")
        if not row.get("sector") and metadata.get("sector"):
            row["sector"] = metadata.get("sector")
        if row.get("change_pct") is None and ticker in change_map:
            row["change_pct"] = change_map[ticker]

    reference_row = next(
        (row for row in screener_rows if row.get("symbol") == reference_symbol), None
    )
    if reference_row is None and fresh_rows is None:
        refreshed_rows = {row["symbol"]: row for row in await _fetch_fresh_rows()}
        for row in screener_rows:
            size_value = _resolve_industry_bubble_metric(
                row, ratio_map.get(row["symbol"], {}), revenue_map, size_metric
            )
            if size_value is not None and size_value > 0 and all(
                _resolve_industry_bubble_metric(
                    row, ratio_map.get(row["symbol"], {}), revenue_map, metric
                ) is not None for metric in (x_metric, y_metric)
            ):
                refreshed_rows[row["symbol"]] = row
            else:
                refreshed_rows.setdefault(row["symbol"], row)
        screener_rows = list(refreshed_rows.values())
        symbols = [row["symbol"] for row in screener_rows]
        metadata_map = await _load_stock_metadata(symbols)
        change_map = await _load_change_pct_map(symbols)
        ratio_map = await _load_latest_ratio_metrics(symbols)
        revenue_map = await _load_latest_income_revenue(symbols)
        for row in screener_rows:
            ticker = row["symbol"]
            metadata = metadata_map.get(ticker) or {}
            if not row.get("exchange") and metadata.get("exchange"):
                row["exchange"] = metadata.get("exchange")
            if not row.get("industry") and metadata.get("industry"):
                row["industry"] = metadata.get("industry")
            if not row.get("sector") and metadata.get("sector"):
                row["sector"] = metadata.get("sector")
            if row.get("change_pct") is None and ticker in change_map:
                row["change_pct"] = change_map[ticker]
        reference_row = next(
            (row for row in screener_rows if row.get("symbol") == reference_symbol), None
        )
    if reference_row is None:
        raise HTTPException(
            status_code=404, detail=f"Reference symbol {reference_symbol} not found"
        )

    sector_name = _resolve_sector_name(
        reference_symbol,
        reference_row.get("industry"),
        reference_row.get("sector"),
    )
    reference_sector_match = _normalize_lookup_text(sector_name)

    def _same_sector(row: dict[str, Any]) -> bool:
        return (
            _normalize_lookup_text(
                _resolve_sector_name(
                    row.get("symbol", ""),
                    row.get("industry"),
                    row.get("sector"),
                )
            )
            == reference_sector_match
        )

    sector_rows = [row for row in screener_rows if _same_sector(row)]

    points: List[IndustryBubblePoint] = []
    for index, row in enumerate(sector_rows):
        ticker = row.get("symbol", "")
        ratio_metrics = ratio_map.get(ticker, {})
        x_value = _resolve_industry_bubble_metric(row, ratio_metrics, revenue_map, x_metric)
        y_value = _resolve_industry_bubble_metric(row, ratio_metrics, revenue_map, y_metric)
        size_value = _resolve_industry_bubble_metric(row, ratio_metrics, revenue_map, size_metric)

        if x_value in (None,) or y_value in (None,) or size_value in (None,) or size_value <= 0:
            continue

        points.append(
            IndustryBubblePoint(
                symbol=ticker,
                name=str(row.get("name") or ticker),
                sector=sector_name,
                industry=row.get("industry"),
                x=float(x_value),
                y=float(y_value),
                size=float(size_value),
                price=_to_float(row.get("price")),
                change_pct=_to_float(row.get("change_pct")),
                market_cap=row.get("market_cap"),
                market_cap_provenance=row["market_cap_provenance"],
                color=INDUSTRY_BUBBLE_COLORS[index % len(INDUSTRY_BUBBLE_COLORS)],
                is_reference=ticker == reference_symbol,
            )
        )

    if not points:
        raise HTTPException(
            status_code=404, detail="No comparable sector data available for bubble chart"
        )

    points.sort(key=lambda item: (-item.size, item.symbol))
    selected = points[:top_n]
    if not any(item.is_reference for item in selected):
        reference_point = next((item for item in points if item.is_reference), None)
        if reference_point is not None:
            selected = selected[:-1] + [reference_point]
            selected.sort(key=lambda item: (-item.size, item.symbol))

    x_values = [point.x for point in points]
    y_values = [point.y for point in points]
    sector_average = IndustryBubbleSectorAverage(
        x=sum(x_values) / len(x_values) if x_values else None,
        y=sum(y_values) / len(y_values) if y_values else None,
    )

    point_symbols = {point.symbol for point in points}
    updated_at = _latest_timestamp(
        [row.get("updated_at") for row in sector_rows if row.get("symbol") in point_symbols]
    )
    return IndustryBubbleResponse(
        sector=sector_name,
        reference_symbol=reference_symbol,
        x_metric=x_metric,
        y_metric=y_metric,
        size_metric=size_metric,
        top_n=top_n,
        sector_average=sector_average,
        sector_point_count=len(points),
        displayed_point_count=len(selected),
        data=selected,
        updated_at=updated_at,
    )


@router.get("/sector-board", response_model=SectorBoardResponse)
@cached(ttl=180, key_prefix="sector_board_v2_cap_lineage")
async def get_sector_board(
    limit_per_sector: int = Query(default=15, ge=5, le=30),
    sectors: Optional[str] = Query(default=None),
    sort_by: str = Query(default="volume", pattern=r"^(volume|market_cap|change_pct)$"),
    db: AsyncSession = Depends(get_db),
) -> SectorBoardResponse:
    screener_rows: List[dict[str, Any]] = []
    cache_manager = CacheManager()

    try:
        cache_result = await cache_manager.get_screener_data(
            symbol=None,
            source=settings.vnstock_source,
            allow_stale=True,
        )
        if cache_result.data:
            screener_rows = [_normalize_screener_row(item) for item in cache_result.data]
    except Exception as exc:
        logger.warning("Sector board cache lookup failed: %s", exc)

    try:
        db_rows = await _load_latest_screener_rows_from_db(limit=500)
        if db_rows:
            merged_rows = {row["symbol"]: row for row in db_rows if row.get("symbol")}
            for row in screener_rows:
                ticker = row.get("symbol")
                if not ticker:
                    continue
                merged_rows[ticker] = {**merged_rows.get(ticker, {}), **row}
            screener_rows = list(merged_rows.values())
    except Exception as exc:
        logger.warning("Sector board DB screener fallback failed: %s", exc)

    screener_rows = [row for row in screener_rows if row.get("symbol")]
    symbols = [row["symbol"] for row in screener_rows]
    metadata_map = await _load_stock_metadata(symbols)
    change_map = await _load_change_pct_map(symbols)

    allowed_sector_filters = {
        _normalize_lookup_text(item) for item in (sectors or "").split(",") if str(item).strip()
    }

    grouped: Dict[str, List[dict[str, Any]]] = defaultdict(list)
    for row in screener_rows:
        ticker = row["symbol"]
        metadata = metadata_map.get(ticker) or {}
        if not row.get("exchange") and metadata.get("exchange"):
            row["exchange"] = metadata.get("exchange")
        if not row.get("industry") and metadata.get("industry"):
            row["industry"] = metadata.get("industry")
        if not row.get("sector") and metadata.get("sector"):
            row["sector"] = metadata.get("sector")
        if row.get("change_pct") is None and ticker in change_map:
            row["change_pct"] = change_map[ticker]

        sector_name = _resolve_sector_name(ticker, row.get("industry"), row.get("sector"))
        if (
            allowed_sector_filters
            and _normalize_lookup_text(sector_name) not in allowed_sector_filters
        ):
            continue
        grouped[sector_name].append(row)

    def _sort_metric(row: dict[str, Any]) -> float:
        value = _to_float(row.get(sort_by))
        return value if value is not None else float("-inf")

    sector_payloads: List[SectorBoardSector] = []
    sector_market_caps: Dict[str, float | None] = {}
    for sector_name, rows in grouped.items():
        valid_rows = [row for row in rows if _to_float(row.get("change_pct")) is not None]
        weighted_rows = [
            row for row in valid_rows if (_to_float(row.get("market_cap")) or 0.0) > 0
        ]
        weighted_total = sum(_to_float(row.get("market_cap")) or 0.0 for row in weighted_rows)
        if weighted_total > 0:
            change_pct = sum(
                (_to_float(row.get("change_pct")) or 0.0)
                * (_to_float(row.get("market_cap")) or 0.0)
                for row in weighted_rows
            ) / weighted_total
        else:
            change_pct = (
                sum(_to_float(row.get("change_pct")) or 0.0 for row in valid_rows) / len(valid_rows)
                if valid_rows
                else None
            )
        caps = [row["market_cap"] for row in rows if row.get("market_cap") is not None]
        sector_market_caps[sector_name] = sum(caps) if caps else None
        rows.sort(key=lambda row: (-_sort_metric(row), row["symbol"]))
        selected_rows = rows[:limit_per_sector]

        stocks = [
            SectorBoardStock(
                symbol=row["symbol"],
                price=_to_float(row.get("price")),
                change_pct=_to_float(row.get("change_pct")),
                volume=_to_float(row.get("volume")),
                market_cap=_to_float(row.get("market_cap")),
                market_cap_provenance=row["market_cap_provenance"],
                color=_resolve_board_color(_to_float(row.get("change_pct"))),
            )
            for row in selected_rows
        ]
        sector_payloads.append(
            SectorBoardSector(
                name=sector_name,
                change_pct=change_pct,
                constituent_count=len(valid_rows),
                displayed_count=len(stocks),
                stocks=stocks,
            )
        )

    sector_payloads.sort(key=lambda item: (
        sector_market_caps[item.name] is None,
        -sector_market_caps[item.name] if sector_market_caps[item.name] is not None else 0,
        item.name,
    ))

    market_summary_rows = await _load_latest_market_indices_from_db(db)
    market_summary = {
        str(row.get("index_name") or ""): {
            "value": _to_float(row.get("current_value")),
            "change_pct": _to_float(row.get("change_pct")),
            "time": row.get("time").isoformat()
            if hasattr(row.get("time"), "isoformat")
            else row.get("time"),
        }
        for row in market_summary_rows
    }

    updated_at = _latest_timestamp([row.get("updated_at") for row in screener_rows])
    return SectorBoardResponse(
        market_summary=market_summary,
        sectors=sector_payloads,
        sort_by=sort_by,
        limit_per_sector=limit_per_sector,
        updated_at=updated_at,
    )


@router.get("/money-flow-trend", response_model=MoneyFlowTrendResponse)
@cached(ttl=300, key_prefix="money_flow_trend")
async def get_money_flow_trend(
    symbol: Optional[str] = Query(
        default=None, description="Reference symbol to infer sector peers"
    ),
    symbols: Optional[str] = Query(default=None, description="Comma-separated symbol list"),
    sector: Optional[str] = Query(default=None, description="Sector filter"),
    timeframe: str = Query(default="medium", pattern=r"^(short|medium|long)$"),
    trail_length: int = Query(default=8, ge=3, le=20),
    db: AsyncSession = Depends(get_db),
) -> MoneyFlowTrendResponse:
    config = MONEY_FLOW_TRENDS[timeframe]
    reference_symbol = _normalize_symbol(symbol) if symbol else None
    manual_symbols = [
        _normalize_symbol(item) for item in (symbols or "").split(",") if _normalize_symbol(item)
    ]

    screener_rows: List[dict[str, Any]] = []
    cache_manager = CacheManager()
    try:
        cache_result = await cache_manager.get_screener_data(
            symbol=None,
            source=settings.vnstock_source,
            allow_stale=True,
        )
        if cache_result.data:
            screener_rows = [_normalize_screener_row(item) for item in cache_result.data]
    except Exception as exc:
        logger.warning("Money flow trend cache lookup failed: %s", exc)

    try:
        db_rows = await _load_latest_screener_rows_from_db(limit=500)
        if db_rows:
            merged_rows = {row["symbol"]: row for row in db_rows if row.get("symbol")}
            for row in screener_rows:
                ticker = row.get("symbol")
                if ticker:
                    merged_rows[ticker] = {**merged_rows.get(ticker, {}), **row}
            screener_rows = list(merged_rows.values())
    except Exception as exc:
        logger.warning("Money flow trend DB screener fallback failed: %s", exc)

    screener_rows = [row for row in screener_rows if row.get("symbol")]
    symbols_in_screener = [row["symbol"] for row in screener_rows]
    metadata_map = await _load_stock_metadata(symbols_in_screener)
    change_map = await _load_change_pct_map(symbols_in_screener)
    for row in screener_rows:
        ticker = row["symbol"]
        metadata = metadata_map.get(ticker) or {}
        if not row.get("exchange") and metadata.get("exchange"):
            row["exchange"] = metadata.get("exchange")
        if not row.get("industry") and metadata.get("industry"):
            row["industry"] = metadata.get("industry")
        if not row.get("sector") and metadata.get("sector"):
            row["sector"] = metadata.get("sector")
        if row.get("change_pct") is None and ticker in change_map:
            row["change_pct"] = change_map[ticker]

    sector_name: Optional[str] = None
    if manual_symbols:
        universe_symbols = manual_symbols
    else:
        if sector:
            sector_name = sector
        elif reference_symbol:
            reference_row = next(
                (row for row in screener_rows if row.get("symbol") == reference_symbol), None
            )
            if reference_row is not None:
                sector_name = _resolve_sector_name(
                    reference_symbol,
                    reference_row.get("industry"),
                    reference_row.get("sector"),
                )
        if sector_name:
            normalized_sector = _normalize_lookup_text(sector_name)
            universe_symbols = [
                row["symbol"]
                for row in screener_rows
                if _normalize_lookup_text(
                    _resolve_sector_name(
                        row.get("symbol", ""), row.get("industry"), row.get("sector")
                    )
                )
                == normalized_sector
            ]
        else:
            universe_symbols = sorted(VN_SECTORS["vn30"].symbols)

    if reference_symbol and reference_symbol not in universe_symbols:
        universe_symbols.append(reference_symbol)
    universe_symbols = sorted({ticker for ticker in universe_symbols if ticker})
    if not universe_symbols:
        raise HTTPException(status_code=404, detail="No symbols available for money flow trend")

    end_date = date.today()
    start_date = end_date - timedelta(days=max(config["lookback"] * 3, 200))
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
    index_result = await db.execute(
        select(StockIndex.time, StockIndex.close)
        .where(
            StockIndex.index_code == "VNINDEX",
            StockIndex.time >= start_date,
            StockIndex.time <= end_date,
        )
        .order_by(StockIndex.time)
    )

    price_frame = _canonical_price_frame(prices_result.scalars().all())
    index_frame = pd.DataFrame(index_result.all(), columns=["time", "close_index"])
    if index_frame.empty or len(index_frame.index) < config["lookback"] + 5:
        provider_index_frame = await _fetch_benchmark_history_from_provider(start_date, end_date)
        if not provider_index_frame.empty:
            index_frame = provider_index_frame

    # QA-v4 D.2: Money Flow Trend frequently returned "Showing 0 of 0
    # names" when the universe defaulted to VN30 but the price feed for
    # those symbols was thin in the requested window. Try a broader
    # universe (any symbol in screener_rows with a recorded price) once
    # before giving up.
    if (
        price_frame.empty
        and not manual_symbols
        and not sector_name
    ):
        broader_symbols = sorted({
            row["symbol"]
            for row in screener_rows
            if row.get("symbol") and row.get("price") is not None
        })
        if broader_symbols and broader_symbols != universe_symbols:
            broader_result = await db.execute(
                select(StockPrice)
                .where(
                    StockPrice.symbol.in_(broader_symbols[:200]),
                    StockPrice.interval == "1D",
                    StockPrice.time >= start_date,
                    StockPrice.time <= end_date,
                )
                .order_by(StockPrice.symbol, StockPrice.time)
            )
            broader_frame = _canonical_price_frame(broader_result.scalars().all())
            if not broader_frame.empty:
                logger.info(
                    "Money Flow universe broadened from VN30 (%d symbols) to "
                    "screener universe (%d symbols) because VN30 had no prices.",
                    len(universe_symbols),
                    len(broader_symbols),
                )
                price_frame = broader_frame
                universe_symbols = broader_symbols[:200]

    if price_frame.empty or index_frame.empty:
        return MoneyFlowTrendResponse(
            timeframe=timeframe,
            benchmark="VNINDEX",
            center=[100, 100],
            reference_symbol=reference_symbol,
            sector=sector_name,
            stocks=[],
        )

    price_frame["time"] = pd.to_datetime(price_frame["time"], errors="coerce").dt.date
    index_frame["time"] = pd.to_datetime(index_frame["time"], errors="coerce").dt.date
    price_frame["close"] = pd.to_numeric(price_frame["close"], errors="coerce")
    price_frame = price_frame.dropna(subset=["close"])
    index_frame["close_index"] = pd.to_numeric(index_frame["close_index"], errors="coerce")
    index_frame = index_frame.dropna(subset=["close_index"])

    screener_map = {row["symbol"]: row for row in screener_rows if row.get("symbol")}
    trail_points_required = max(trail_length, 4)
    stocks_payload: List[MoneyFlowTrendStock] = []

    for ticker, group in price_frame.groupby("symbol"):
        merged = group.merge(index_frame, on="time", how="inner")
        if len(merged) < config["lookback"] + config["momentum"] + 10:
            continue

        rs_series = (merged["close"] / merged["close_index"]).replace([np.inf, -np.inf], np.nan)
        rs_series = (rs_series.dropna() * 100).reset_index(drop=True)
        if len(rs_series) < config["lookback"] + config["momentum"]:
            continue

        s_trend, s_strength = _compute_money_flow_metrics(
            rs_series,
            ratio_lookback=config["lookback"],
            momentum_lookback=config["momentum"],
        )
        if s_trend is None or s_strength is None:
            continue

        merged = merged.iloc[-len(rs_series) :].reset_index(drop=True)
        trail: List[MoneyFlowTrailPoint] = []
        step = int(config["step"])
        for idx in range(
            max(0, len(rs_series) - trail_points_required * step), len(rs_series), step
        ):
            partial_series = rs_series.iloc[: idx + 1]
            trail_trend, trail_strength = _compute_money_flow_metrics(
                partial_series,
                ratio_lookback=min(config["lookback"], len(partial_series)),
                momentum_lookback=min(config["momentum"], max(1, len(partial_series) - 1)),
            )
            trail.append(
                MoneyFlowTrailPoint(
                    date=str(merged.iloc[idx]["time"]),
                    s_trend=trail_trend,
                    s_strength=trail_strength,
                )
            )
        trail = trail[-trail_length:]

        latest_meta = screener_map.get(ticker, {})
        quadrant = _classify_money_flow_quadrant(s_trend, s_strength)
        stocks_payload.append(
            MoneyFlowTrendStock(
                symbol=ticker,
                name=str(latest_meta.get("name") or ticker),
                sector=_resolve_sector_name(
                    ticker, latest_meta.get("industry"), latest_meta.get("sector")
                ),
                price=_to_float(latest_meta.get("price")),
                change_pct=_to_float(latest_meta.get("change_pct")),
                s_trend=s_trend,
                s_strength=s_strength,
                quadrant=quadrant,
                color=MONEY_FLOW_QUADRANT_COLORS.get(
                    quadrant, MONEY_FLOW_QUADRANT_COLORS["unknown"]
                ),
                trail=trail,
            )
        )

    stocks_payload.sort(
        key=lambda item: (item.symbol != reference_symbol, item.s_trend or 0), reverse=False
    )
    updated_at = _latest_timestamp(
        [point.date for stock in stocks_payload for point in stock.trail]
    )
    return MoneyFlowTrendResponse(
        timeframe=timeframe,
        benchmark="VNINDEX",
        center=[100, 100],
        reference_symbol=reference_symbol,
        sector=sector_name,
        stocks=stocks_payload,
        updated_at=updated_at,
    )


@router.get("/top-movers", response_model=MarketTopMoversResponse)
@cached(ttl=120, key_prefix="market_top_movers")
async def get_market_top_movers(
    type: str = Query(default="gainer", pattern=r"^(gainer|loser|volume|value|gainers|losers)$"),
    mode: Optional[str] = Query(
        default=None,
        pattern=r"^(gainer|loser|volume|value|gainers|losers)$",
    ),
    index: str = Query(default="VNINDEX", pattern=r"^(VNINDEX|HNX|VN30)$"),
    limit: int = Query(default=10, ge=1, le=50),
) -> MarketTopMoversResponse:
    mover_type = _normalize_mover_type(mode or type)

    try:
        provider_error = None
        retained_error = None
        try:
            retained = await _build_last_session_top_movers(
                index=index, mover_type=mover_type, limit=limit
            )
        except Exception as exc:
            retained_error = str(exc) or exc.__class__.__name__
            logger.warning("Market top movers retained read failed: %s", retained_error)
            retained = []
        if retained:
            sources = {item.get("source") for item in retained}
            return MarketTopMoversResponse(
                type=mover_type, index=index, count=len(retained), data=retained,
                updated_at=_latest_timestamp([item.get("updated_at") for item in retained]),
                source=next(iter(sources)) if len(sources) == 1 else None,
                is_stale=any(item.get("is_stale", False) for item in retained),
                is_last_session=True, session_label=retained[0].get("session_label"),
            )
        try:
            movers = await asyncio.wait_for(
                VnstockTopMoversFetcher.fetch(type=mover_type, index=index, limit=limit),
                timeout=30,
            )
        except Exception as exc:
            provider_error = str(exc) or exc.__class__.__name__
            logger.warning("Market top movers provider failed: %s", provider_error)
            movers = []
        payload = [
            item.model_dump(mode="json", by_alias=False) if hasattr(item, "model_dump") else item
            for item in movers
        ]

        if payload:
            symbols = [
                str(item.get("symbol", "")).upper() for item in payload if item.get("symbol")
            ]
            change_map = await _load_change_pct_map(symbols)
            for item in payload:
                symbol = str(item.get("symbol", "")).upper()
                fallback_change_pct = change_map.get(symbol)
                current_change_pct = _to_float(item.get("price_change_pct"))

                if (current_change_pct is None or abs(current_change_pct) < 1e-9) and (
                    fallback_change_pct is not None
                ):
                    item["price_change_pct"] = fallback_change_pct
                    current_change_pct = fallback_change_pct

                if current_change_pct is None or abs(current_change_pct) < 1e-9:
                    price_change = _to_float(item.get("price_change"))
                    last_price = _to_float(item.get("last_price"))
                    if price_change not in (None, 0) and last_price not in (None, 0):
                        previous_price = last_price - price_change
                        if previous_price not in (None, 0):
                            item["price_change_pct"] = (price_change / previous_price) * 100.0

            snapshot_metrics = await _load_latest_snapshot_metrics(symbols)
            payload = _apply_snapshot_metrics_to_movers(payload, snapshot_metrics)
            payload = _sort_top_movers(payload, mover_type=mover_type, limit=limit)

        if not payload and provider_error:
            return MarketTopMoversResponse(
                type=mover_type, index=index, count=0, data=[],
                error=(
                    f"{provider_error}; retained fallback failed: {retained_error}"
                    if retained_error else provider_error
                ),
            )

        if not payload and mover_type in {"gainer", "loser"}:
            # Graceful fallback: volume movers are generally the most stable upstream feed.
            fallback = await asyncio.wait_for(
                VnstockTopMoversFetcher.fetch(type="volume", index=index, limit=limit),
                timeout=30,
            )
            payload = [
                item.model_dump(mode="json", by_alias=False)
                if hasattr(item, "model_dump")
                else item
                for item in fallback
            ]

            fallback_symbols = [
                str(item.get("symbol", "")).upper() for item in payload if item.get("symbol")
            ]
            fallback_metrics = await _load_latest_snapshot_metrics(fallback_symbols)
            payload = _apply_snapshot_metrics_to_movers(payload, fallback_metrics)
            payload = _sort_top_movers(payload, mover_type=mover_type, limit=limit)

            if not payload or not _has_non_zero_top_mover_signal(payload):
                payload = await _build_snapshot_top_movers(
                    index=index, mover_type=mover_type, limit=limit
                )

            if payload:
                is_last_session_resp = bool(payload and payload[0].get("is_last_session"))
                session_label = payload[0].get("session_label") if payload else None
                return MarketTopMoversResponse(
                    type=mover_type,
                    index=index,
                    count=len(payload),
                    data=payload,
                    updated_at=_latest_timestamp(
                        [
                            _first_non_none(item.get("updated_at"), item.get("time"))
                            for item in payload
                        ]
                    ),
                    error=(
                        f"Requested '{mover_type}' movers unavailable, returned snapshot-derived "
                        f"fallback; retained read failed: {retained_error}"
                        if retained_error else
                        f"Requested '{mover_type}' movers unavailable, returned snapshot-derived fallback"
                    ),
                    is_last_session=is_last_session_resp,
                    session_label=session_label,
                )

        return MarketTopMoversResponse(
            type=mover_type,
            index=index,
            count=len(payload),
            data=payload,
            updated_at=_latest_timestamp(
                [_first_non_none(item.get("updated_at"), item.get("time")) for item in payload]
            ),
            error=retained_error,
        )
    except Exception as e:
        logger.warning(f"Market top movers fetch failed: {e}")
        errors = [provider_error]
        if retained_error:
            errors.append(f"retained fallback failed: {retained_error}")
        errors.append(str(e) or e.__class__.__name__)
        return MarketTopMoversResponse(
            type=mover_type, index=index, count=0, data=[],
            error="; ".join(error for error in errors if error),
        )


@router.get("/sector-performance", response_model=MarketSectorPerformanceResponse)
async def get_market_sector_performance(
    include_empty: bool = Query(default=False),
) -> MarketSectorPerformanceResponse:
    cache_manager = CacheManager()

    async def _build_sector_payload(rows: List[dict[str, Any]]) -> MarketSectorPerformanceResponse:
        sectors = await SectorService.calculate_sector_performance(rows)
        if not include_empty:
            sectors = [sector for sector in sectors if sector.total_stocks > 0]
        payload = [item.model_dump(mode="json", by_alias=True) for item in sectors]
        return MarketSectorPerformanceResponse(count=len(payload), data=payload)

    async def _load_cached_sector_rows() -> List[dict[str, Any]]:
        cache_result = await cache_manager.get_screener_data(
            symbol=None,
            source=settings.vnstock_source,
            allow_stale=True,
        )
        if not cache_result.data:
            return []

        rows: List[dict[str, Any]] = []
        for item in cache_result.data:
            symbol = _normalize_symbol(getattr(item, "symbol", None))
            if not symbol:
                continue

            extended_metrics = (
                getattr(item, "extended_metrics", None)
                if isinstance(getattr(item, "extended_metrics", None), dict)
                else {}
            )

            rows.append(
                {
                    "symbol": symbol,
                    "price": _to_float(getattr(item, "price", None)),
                    "change_pct": _extract_snapshot_change_pct(extended_metrics),
                    "industry_name": _normalize_text(
                        _first_non_none(
                            getattr(item, "industry", None),
                            getattr(item, "industry_name", None),
                            extended_metrics.get("industry_name"),
                            extended_metrics.get("industryName"),
                        )
                    ),
                    "sector": _normalize_text(
                        _first_non_none(
                            extended_metrics.get("sector"),
                            extended_metrics.get("sector_name"),
                            extended_metrics.get("sectorName"),
                        )
                    ),
                }
            )

        if not rows:
            return []

        symbols = [row["symbol"] for row in rows]
        metadata_map = await _load_stock_metadata(symbols)
        for row in rows:
            metadata = metadata_map.get(row["symbol"]) or {}
            if not row.get("industry_name") and metadata.get("industry"):
                row["industry_name"] = metadata.get("industry")
            if not row.get("sector") and metadata.get("sector"):
                row["sector"] = metadata.get("sector")

        missing_change_symbols = [row["symbol"] for row in rows if row.get("change_pct") is None]
        if missing_change_symbols:
            symbol_change_map = await _load_change_pct_map(missing_change_symbols)
            for row in rows:
                if row.get("change_pct") is None:
                    row["change_pct"] = symbol_change_map.get(row["symbol"])

        return rows

    try:
        cached_rows = await _load_cached_sector_rows()
        if cached_rows:
            return await _build_sector_payload(cached_rows)

        params = StockScreenerParams(
            symbol=None,
            exchange="ALL",
            limit=1200,
            source=settings.vnstock_source,
        )
        screener_data = await asyncio.wait_for(VnstockScreenerFetcher.fetch(params), timeout=20)
        rows = [
            item.model_dump(mode="json", by_alias=True) if hasattr(item, "model_dump") else item
            for item in screener_data
        ]
        return await _build_sector_payload(rows)
    except asyncio.TimeoutError:
        logger.warning("Market sector performance live fetch timed out")
        try:
            cached_rows = await _load_cached_sector_rows()
            if cached_rows:
                return await _build_sector_payload(cached_rows)
        except Exception as cache_error:
            logger.warning("Sector performance cache fallback failed: %s", cache_error)
        return MarketSectorPerformanceResponse(count=0, data=[], error="Live fetch timeout")
    except Exception as e:
        logger.warning(f"Market sector performance fetch failed: {e}")
        return MarketSectorPerformanceResponse(count=0, data=[], error=str(e))


@router.get("/world-indices", response_model=WorldIndicesResponse)
@cached(ttl=300, key_prefix="world_indices")
async def get_world_indices(limit: int = Query(default=8, ge=1, le=16)) -> WorldIndicesResponse:
    try:
        yahoo_rows = await _fetch_yahoo_world_indices(limit)
        if yahoo_rows:
            return WorldIndicesResponse(
                count=len(yahoo_rows), data=yahoo_rows, source="yahoo_finance:world_indices"
            )

        vn_indices = await asyncio.wait_for(
            VnstockMarketOverviewFetcher.fetch(MarketOverviewQueryParams()),
            timeout=WORLD_INDEX_FALLBACK_TIMEOUT_SECONDS,
        )
        fallback = []
        for item in vn_indices[:limit]:
            payload = item.model_dump(mode="json", by_alias=True)
            fallback.append(
                {
                    "symbol": payload.get("index_code") or payload.get("index_name"),
                    "name": payload.get("index_name") or payload.get("index_code"),
                    "value": payload.get("current_value"),
                    "change": payload.get("change"),
                    "change_pct": payload.get("change_pct"),
                    "updated_at": payload.get("updated_at"),
                }
            )

        return WorldIndicesResponse(
            count=len(fallback),
            data=fallback,
            source="vnstock:market_overview_fallback",
            error="Global index feed unavailable, using VN market index fallback",
        )
    except Exception as e:
        logger.warning(f"World indices fetch failed: {e}")
        return WorldIndicesResponse(
            count=0, data=[], source="yahoo_finance:world_indices", error=str(e)
        )


@router.get("/forex-rates", response_model=ForexRatesResponse)
async def get_forex_rates(limit: int = Query(default=12, ge=1, le=30)) -> ForexRatesResponse:
    def _sync_fetch() -> list[dict[str, Any]]:
        frame = market_data.forex_rates()
        if frame is None or len(frame.index) == 0:
            return []

        rows = frame.to_dict(orient="records")
        normalized: list[dict[str, Any]] = []
        for row in rows[:limit]:
            normalized.append(
                {
                    "currency_code": row.get("currency_code"),
                    "currency_name": row.get("currency_name"),
                    "buy_cash": _to_float(row.get("buy_cash")),
                    "buy_transfer": _to_float(row.get("buy_transfer")),
                    "sell": _to_float(row.get("sell")),
                    "date": row.get("date"),
                }
            )

        return normalized

    try:
        data = await asyncio.wait_for(asyncio.to_thread(_sync_fetch), timeout=15)
        return ForexRatesResponse(count=len(data), data=data, source="vnstock5:Retail.exchange_rate")
    except Exception as e:
        logger.warning(f"Forex rates fetch failed: {e}")
        return ForexRatesResponse(
            count=0, data=[], source="vnstock5:Retail.exchange_rate", error=str(e)
        )


@router.get("/commodities", response_model=CommoditiesResponse)
async def get_commodities(limit: int = Query(default=20, ge=1, le=40)) -> CommoditiesResponse:
    try:
        yahoo_rows = await _fetch_yahoo_commodities(limit)
        if yahoo_rows:
            return CommoditiesResponse(
                count=len(yahoo_rows), data=yahoo_rows, source="yahoo_finance:commodities"
            )

        return CommoditiesResponse(
            count=0,
            data=[],
            source="vnstock:gold_price",
            error="gold price helpers unavailable",
        )
    except Exception as e:
        logger.warning(f"Commodities fetch failed: {e}")
        return CommoditiesResponse(
            count=0, data=[], source="yahoo_finance:commodities", error=str(e)
        )


@router.get("/research/rss-feed", response_model=ResearchRssFeedResponse)
async def get_research_rss_feed(
    source: str = Query(default="cafef", pattern=r"^(cafef|vietstock|vnexpress)$"),
    limit: int = Query(default=10, ge=1, le=30),
) -> ResearchRssFeedResponse:
    feed_urls = RSS_FEED_URLS.get(source)
    fetched_at = datetime.utcnow().isoformat()

    if not feed_urls:
        return ResearchRssFeedResponse(
            source=source,
            count=0,
            data=[],
            fetched_at=fetched_at,
            error="Unsupported source",
        )

    errors: list[str] = []

    try:
        for feed_url in feed_urls:
            try:
                rss_text = await _fetch_rss_content(feed_url)
                if not _is_probably_rss_payload(rss_text):
                    errors.append(f"{feed_url}: non-rss payload")
                    continue

                parsed = BeautifulSoup(rss_text, "xml")
                entries: list[ResearchRssItem] = []

                for item in parsed.find_all("item")[:limit]:
                    title = item.find("title")
                    link = item.find("link")
                    published = item.find("pubDate") or item.find("published")
                    description = item.find("description")

                    url = link.get_text(strip=True) if link else ""
                    if not url:
                        continue

                    entries.append(
                        ResearchRssItem(
                            title=title.get_text(strip=True) if title else "Untitled",
                            url=url,
                            published_at=published.get_text(strip=True) if published else None,
                            description=_clean_rss_description(
                                description.decode_contents() if description else None
                            ),
                        )
                    )

                if entries:
                    return ResearchRssFeedResponse(
                        source=source,
                        count=len(entries),
                        data=entries,
                        fetched_at=fetched_at,
                    )

                errors.append(f"{feed_url}: parsed but empty")
            except Exception as feed_error:
                errors.append(f"{feed_url}: {feed_error}")

        return ResearchRssFeedResponse(
            source=source,
            count=0,
            data=[],
            fetched_at=fetched_at,
            error="; ".join(errors)[:500] if errors else "No feed data available",
        )
    except Exception as e:
        logger.warning(f"Research RSS fetch failed for {source}: {e}")
        return ResearchRssFeedResponse(
            source=source,
            count=0,
            data=[],
            fetched_at=fetched_at,
            error=str(e),
        )


# ---------------------------------------------------------------------------
# Transaction-flow coverage
# ---------------------------------------------------------------------------
#
# QA report: the Transaction Flow widget shows "Sparse Coverage" copy that
# hard-codes a small list of broker tickers (SSI/VND/HCM/VCI/MBS/SHS/BSI),
# which is contradictory because VCI is in that list but its own buckets are
# sparse. This endpoint returns the actual list of tickers that have
# verified full-session domestic / foreign / proprietary buckets in the last N days, so
# the widget can render dynamic copy.
#
# Cached server-side for 1h to keep the query cheap; the underlying data
# only updates once per session anyway.

class FlowCoverageEntry(BaseModel):
    symbol: str
    days_with_buckets: int


class FlowCoverageResponse(BaseModel):
    window_days: int
    last_data_date: Optional[date] = None
    count: int
    symbols_unavailable: int = 0
    data: List[FlowCoverageEntry]


@router.get("/flow-coverage", response_model=FlowCoverageResponse)
@cached(ttl=3600, key_prefix="flow_coverage_v2")
async def get_flow_coverage(
    days: int = Query(30, ge=7, le=120),
    db: AsyncSession = Depends(get_db),
) -> FlowCoverageResponse:
    cutoff = date.today() - timedelta(days=days)
    total_net_volume = (
        OrderFlowDaily.net_volume.is_not(None)
        | (
            OrderFlowDaily.buy_volume.is_not(None)
            & OrderFlowDaily.sell_volume.is_not(None)
        )
    )
    foreign_net_volume = func.coalesce(
        OrderFlowDaily.foreign_net_volume, ForeignTrading.net_volume
    )
    proven_buckets = (
        foreign_net_volume.is_not(None)
        & OrderFlowDaily.proprietary_net_volume.is_not(None)
        & total_net_volume
        & (OrderFlowDaily.coverage["scope"].as_string() == "full_session")
        & OrderFlowDaily.coverage["completed_session"].as_boolean().is_(True)
    )
    foreign_join = (
        (ForeignTrading.symbol == OrderFlowDaily.symbol)
        & (ForeignTrading.trade_date == OrderFlowDaily.trade_date)
    )
    stmt = (
        select(
            OrderFlowDaily.symbol,
            func.count(OrderFlowDaily.id).label("rows"),
        )
        .outerjoin(ForeignTrading, foreign_join)
        .where(OrderFlowDaily.trade_date >= cutoff, proven_buckets)
        .group_by(OrderFlowDaily.symbol)
        .order_by(func.count(OrderFlowDaily.id).desc())
    )

    rows = (await db.execute(stmt)).all()
    last_dt = (
        await db.execute(
            select(func.max(OrderFlowDaily.trade_date))
            .outerjoin(ForeignTrading, foreign_join)
            .where(OrderFlowDaily.trade_date >= cutoff, proven_buckets)
        )
    ).scalar_one_or_none()
    symbols_available = {row[0] for row in rows}
    symbols_with_flow = await db.scalar(
        select(func.count(func.distinct(OrderFlowDaily.symbol))).where(
            OrderFlowDaily.trade_date >= cutoff
        )
    )

    entries = [FlowCoverageEntry(symbol=row[0], days_with_buckets=int(row[1])) for row in rows]
    return FlowCoverageResponse(
        window_days=days,
        last_data_date=last_dt,
        count=len(entries),
        symbols_unavailable=max(0, int(symbols_with_flow or 0) - len(symbols_available)),
        data=entries,
    )

# ---------------------------------------------------------------------------
# Public data freshness endpoints (issue #305)
# ---------------------------------------------------------------------------
#
# Both routes are read-only views over existing rows. They never start a job,
# call a provider, or infer a source update from a parent job trigger. Legacy
# fields keep their original names and value vocabulary; every correction is
# an additive field so an older frontend keeps rendering.
#
# A source observation is not a completion receipt: a newer row may be
# unsettled, a receipt may cover only a gap day, and one recent write says
# nothing about universe coverage. The routes label exactly which evidence
# they found and leave the rest unknown.

# Each source carries its own clock and its own producer eligibility. The
# latter is a curated local description of the active producer, mirrored from
# the SDK-free producer worktree; it must not import provider code or assume
# that a scheduled parent job refreshes a retired child source.
VALUE_ICT_DATE = "ict_date"
VALUE_ICT_CLOCK = "ict_wall_clock"
VALUE_UTC = "utc_instant"

_UNIT_UTC = timedelta(hours=7)
# Explicit small clock skew allowance for writer/API races. It is never a
# promise that a future observation is credible.
FUTURE_TOLERANCE = timedelta(minutes=2)

# Every published age names the unit it was actually measured in: completed
# market sessions only when the published calendar certifies both ends of the
# interval, otherwise the plain Vietnam calendar-day fallback.
AGE_BASIS_MARKET_SESSIONS = "market_sessions"
AGE_BASIS_CALENDAR_DAYS = "calendar_days"
AgeBasis = Literal["market_sessions", "calendar_days"]


def _utcnow_naive() -> datetime:
    """Naive UTC clock matching the storage convention of existing rows."""
    return datetime.now(UTC).replace(tzinfo=None)


def _monotonic() -> float:
    """Monotonic seconds; the seam a test uses to simulate server read time."""
    return time.monotonic()


def _utc_naive(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value


def _market_clock(now: datetime) -> datetime:
    """Vietnam wall clock derived from the same naive UTC clock."""
    return now + _UNIT_UTC


def _market_today(now: datetime) -> date:
    return _market_clock(now).date()


def _session_day(value: datetime | date | None, basis: str) -> date | None:
    """Resolve a stored observation to its Vietnam session date."""
    if value is None:
        return None
    if isinstance(value, datetime):
        utc_value = _utc_naive(value)
        return (utc_value + _UNIT_UTC).date() if basis == VALUE_UTC else value.date()
    return value


def _public_age_days(
    value: datetime | date | None, now: datetime, basis: str
) -> tuple[float | None, AgeBasis | None, str | None]:
    """Age in whole Vietnam days for the value's own recorded basis;
    a future observation is never fresh.

    Date-only values stay session dates. Wall-clock publications are compared
    to the Vietnam clock; UTC storage instants are compared in UTC and then
    resolved to a session date. Tolerated skew is clamped to zero so a future
    value cannot become "today". A value too far ahead is invalid/unknown.
    Every measured age is a Vietnam calendar-day count, and says so; an
    unmeasured one carries no basis at all.
    """
    if value is None:
        return None, None, None
    if isinstance(value, datetime):
        if basis == VALUE_ICT_CLOCK:
            # A publication is Vietnam wall-clock text, not an instant, so it is
            # compared to the Vietnam clock in full: a same-day publication that
            # is still ahead of now by more than the tolerated skew is future-
            # dated, never "today". Whole days are then counted from that same
            # wall-clock date, so no second shift is applied.
            published = value.replace(tzinfo=None)
            if published - _market_clock(now) > FUTURE_TOLERANCE:
                return None, None, "future_observation"
            observed = published.date()
        else:
            instant = _utc_naive(value)
            if instant - now > FUTURE_TOLERANCE:
                return None, None, "future_observation"
            observed = (instant + _UNIT_UTC).date()
    else:
        observed = value
        if observed > _market_today(now):
            return None, None, "future_observation"
    if observed is None:
        return None, None, None
    return (
        float(max(0, (_market_today(now) - observed).days)),
        AGE_BASIS_CALENDAR_DAYS,
        None,
    )


def _session_age_days(
    observed: date | None, now: datetime
) -> tuple[float | None, AgeBasis | None]:
    """Age in completed market sessions, not in wall-clock calendar days.

    A Friday close stays current through the weekend. The published calendar
    is used only to skip known weekends/holidays; an uncertified year, or an
    interval crossing a venue closure absent from the shared calendar
    contract, stays conservative and falls back to calendar days. The returned
    basis is the unit actually used, so a fallback is never reported as
    sessions.
    """
    if observed is None:
        return None, None
    target = expected_market_session(now=now + _UNIT_UTC)
    if observed > _market_today(now):
        return None, None
    from vnibb.core.market_calendar import OFFICIAL_MARKET_HOLIDAYS, foreign_flow_calendar_verified

    if observed <= target and foreign_flow_calendar_verified(observed, target):
        holidays = set(OFFICIAL_MARKET_HOLIDAYS) | {
            date.fromisoformat(day) for day in settings.market_holiday_dates
        }
        sessions = 0
        cursor = observed
        while cursor < target:
            cursor += timedelta(days=1)
            if cursor.weekday() < 5 and cursor not in holidays:
                sessions += 1
        return float(sessions), AGE_BASIS_MARKET_SESSIONS
    return float(max(0, (target - observed).days)), AGE_BASIS_CALENDAR_DAYS


def _classify_age(days: Optional[float], stale_threshold: float, critical_threshold: float) -> str:
    if days is None:
        return "unknown"
    if days >= critical_threshold:
        return "critical"
    if days >= stale_threshold:
        return "stale"
    return "fresh"


def _format_utc_instant(value: datetime | None) -> str | None:
    """Serialize a naive UTC storage instant with an explicit UTC marker."""
    return _utc_naive(value).replace(tzinfo=UTC).isoformat().replace("+00:00", "Z") if value else None


def _iso_value(value: datetime | date | None) -> str | None:
    """Serialize date-only observations as dates and instants as UTC."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return _format_utc_instant(value)
    return value.isoformat()


def _legacy_last_updated(value: datetime | date | None) -> datetime | None:
    """Preserve the legacy payload shape: a date becomes midnight datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return _utc_naive(value)
    return datetime(value.year, value.month, value.day)


def _classify_status(
    age_days: float | None, thresholds: tuple[float, float], reason: str | None
) -> str:
    # A reason qualifies evidence; it does not erase the measured age. An
    # older validated receipt stays stale/critical even if a newer raw row
    # has not settled. Missing/future observations stay unknown.
    if reason in {"future_observation", "observation_unavailable"}:
        return "unknown"
    return _classify_age(age_days, stale_threshold=thresholds[0], critical_threshold=thresholds[1])


async def _load_market_news_freshness(
    db: AsyncSession,
) -> tuple[Optional[datetime], Optional[datetime]]:
    """Two independent dataset maxima: publication wall clock and crawl UTC."""
    from vnibb.models.market_news import MarketNews

    result = await db.execute(
        select(func.max(MarketNews.published_date), func.max(MarketNews.crawled_at))
    )
    published_at, fetched_at = result.one()
    return published_at, fetched_at


async def _load_foreign_public_observations(
    db: AsyncSession, completed_dates: list[date]
) -> dict[str, date | None]:
    """Raw / usable / validated maxima from one shared, typed query.

    Raw is unrestricted by net field values; usable requires a non-null net
    volume or net value; validated additionally requires a completed, error-
    free settlement receipt for that exact trade date. A gap in receipts never
    manufactures continuity or a "through" claim.
    """
    usable = ForeignTrading.net_volume.is_not(None) | ForeignTrading.net_value.is_not(None)
    # trade_date is declared Date on every supported backend; casting a Date
    # causes SQLite's CAST result processor to receive a date object and fail.
    raw_date_col = ForeignTrading.trade_date
    raw = (await db.execute(select(func.max(raw_date_col)))).scalar_one_or_none()
    usable_date = (
        await db.execute(select(func.max(raw_date_col)).where(usable))
    ).scalar_one_or_none()
    validated = None
    if completed_dates:
        validated = (
            await db.execute(
                select(func.max(raw_date_col)).where(
                    usable, ForeignTrading.trade_date.in_(completed_dates)
                )
            )
        ).scalar_one_or_none()
    return {"raw": raw, "usable": usable_date, "validated": validated}


# Public eligibility is local metadata describing the producers registered in
# this checkout's scheduler: every curated source still has a live producer on
# this baseline, so none is retired. `group` names the job whose *outcome* may
# be observed; it never promises that this source will be refreshed by it.
_SOURCE_PRODUCERS: dict[str, dict[str, Any]] = {
    "daily_prices": {"active": True, "group": "daily_sync"},
    "foreign_trading": {"active": True, "group": "daily_trading_sync"},
    "market_news": {"active": True, "group": "hourly_news"},
    "company_news": {"active": True, "group": "supplemental_company_sync"},
    "financial_ratios": {"active": True, "group": "financial_ratios_sync"},
    "rs_rating": {"active": True, "group": "rs_rating_sync"},
    "screener_snapshot": {"active": True, "group": "daily_sync"},
    "company_events": {"active": True, "group": "daily_sync"},
    "shareholders": {"active": True, "group": "supplemental_company_sync"},
}

# Worker heartbeat freshness matches the existing status logic (90 seconds).
SCHEDULER_HEARTBEAT_STALE_SECONDS = 90


async def _load_scheduler_rows(db: AsyncSession) -> dict[str, Any]:
    """Raw worker and job-group rows; no clock-dependent judgement here.

    Reading and judging are split so both routes can judge the evidence at the
    instant the response actually ships, after every query has returned,
    instead of at the instant the first query started.
    """
    from vnibb.models.scheduler_state import SchedulerJobState, SchedulerWorkerState

    fail = {"heartbeat_at": None, "running": None, "rows": {}}
    try:
        heartbeat = await db.get(SchedulerWorkerState, 1)
        job_rows = (await db.execute(
            select(SchedulerJobState.id, SchedulerJobState.next_run,
                   SchedulerJobState.last_at, SchedulerJobState.last_outcome)
        )).all()
    except Exception as error:
        logger.warning("public scheduler evidence unavailable: %s", type(error).__name__)
        try:
            await db.rollback()
        except Exception:  # pragma: no cover - dead session
            pass
        return fail

    if heartbeat is None:
        return fail
    return {
        "heartbeat_at": _utc_naive(heartbeat.heartbeat_at),
        "running": bool(heartbeat.running),
        "rows": {str(row[0]): row for row in job_rows},
    }


def _schedule_evidence(raw: dict[str, Any], now: datetime) -> dict[str, Any]:
    """Public-safe worker and job-group evidence judged at this clock."""
    fail = {"status": "unknown", "heartbeat_at": None, "heartbeat_age_seconds": None,
            "stopped_at": None, "rows": {}}
    heartbeat_at = raw.get("heartbeat_at")
    if heartbeat_at is None:
        return fail
    heartbeat_age = (now - heartbeat_at).total_seconds()
    if not raw.get("running"):
        # A recorded stop attests the present only while its own instant sits
        # inside the heartbeat window. An older instant is dated history under
        # an unknown status. Any future-dated instant — including one inside
        # the tolerated running skew — is not evidence that a stop already
        # happened, so it is withheld rather than promoted into a stop.
        if heartbeat_age < 0:
            return {**fail, "status": "unknown",
                    "heartbeat_at": _format_utc_instant(heartbeat_at),
                    "heartbeat_age_seconds": heartbeat_age}
        current = heartbeat_age <= SCHEDULER_HEARTBEAT_STALE_SECONDS
        return {**fail, "status": "stopped" if current else "unknown",
                "heartbeat_at": _format_utc_instant(heartbeat_at),
                "heartbeat_age_seconds": heartbeat_age,
                "stopped_at": _format_utc_instant(heartbeat_at)}
    if heartbeat_age > SCHEDULER_HEARTBEAT_STALE_SECONDS or heartbeat_age < -60:
        return {**fail, "status": "stale", "heartbeat_at": _format_utc_instant(heartbeat_at),
                "heartbeat_age_seconds": heartbeat_age}
    return {
        "status": "running", "heartbeat_at": _format_utc_instant(heartbeat_at),
        "heartbeat_age_seconds": heartbeat_age,
        "rows": raw.get("rows") or {},
    }


def _source_schedule_evidence(
    schedule: dict[str, Any], key: str, now: datetime
) -> dict[str, Any]:
    """Group schedule/outcome evidence; only an eligible group gets a run.

    A future `next_run` from the group row is a job-group trigger, not a
    source-level refresh promise. The trigger and the worker lease expire on
    their own clocks: `schedule_expires_at` is the heartbeat lease alone, while
    `scheduled_next_run_at` stands or lapses by its own instant. Suppressed
    entirely for a pending/unknown source. `last_at` is a job-group outcome (it
    can be skipped/failed/partial); it is never called a successful sync.
    """
    producer = _SOURCE_PRODUCERS.get(key, {})
    eligible = producer.get("active") is True
    status = schedule.get("status", "unknown")
    job_id = producer.get("group")
    evidence = {
        "schedule_status": status,
        "worker_heartbeat_at": schedule.get("heartbeat_at"),
        "scheduled_next_run_at": None,
        "scheduled_last_run_at": None,
        "last_job_outcome_at": None,
        "last_job_outcome": None,
        "job_group": job_id,
        "schedule_expires_at": None,
    }
    # A recorded stop is worker-level evidence, so every source row reports the
    # same instant whether its producer is active or pending. Only a stop the
    # backend still attests becomes a current observation; an expired instant
    # stays dated history under an unknown status, and a future-dated one is
    # withheld upstream rather than retained here. No stop branch ever names a
    # next run.
    stopped_at = schedule.get("stopped_at")
    if stopped_at is not None:
        evidence["stopped_at"] = stopped_at
        if status == "stopped":
            evidence["schedule_status"] = "last_observed_stopped"
    if not eligible:
        # A retired source must never advertise a refresh, even though its
        # parent job still fires. Group outcome evidence stays available.
        row = (schedule.get("rows") or {}).get(job_id) if job_id else None
        if row is not None:
            evidence["last_job_outcome_at"] = _format_utc_instant(row[2]) if row[2] else None
            evidence["last_job_outcome"] = row[3] or None
        return evidence
    if status != "running":
        return evidence
    row = (schedule.get("rows") or {}).get(job_id) if job_id else None
    if row is None:
        evidence["schedule_status"] = "group_unobserved"
        return evidence
    # The worker lease is the heartbeat that published this evidence. It is
    # independent of the trigger: a trigger coming due says nothing about the
    # worker, and a lapsed lease says nothing about when the group next runs.
    # Both instants are naive UTC here.
    expires = now + timedelta(
        seconds=max(0, SCHEDULER_HEARTBEAT_STALE_SECONDS - (schedule.get("heartbeat_age_seconds") or 0))
    )
    if expires > now:
        evidence["schedule_expires_at"] = _format_utc_instant(expires)
    stored_next = _utc_naive(row[1]) if row[1] else None
    if stored_next is not None and stored_next > now:
        # Judged against this evidence instant: a trigger already due at the
        # clock that measured the lease is not a future run.
        evidence["scheduled_next_run_at"] = _format_utc_instant(stored_next)
    evidence["scheduled_last_run_at"] = _format_utc_instant(row[2]) if row[2] else None
    evidence["last_job_outcome_at"] = evidence["scheduled_last_run_at"]
    evidence["last_job_outcome"] = row[3] or None
    return evidence


class FreshnessBucket(BaseModel):
    label: str
    timestamp_basis: str
    scope: str
    value_basis: str = VALUE_ICT_DATE
    fetched_at: datetime | None = None
    last_data_date: date | None = None
    # `raw_last_data_date` keeps the meaning every older client already read:
    # the latest row that carries a usable value. The unrestricted maximum is
    # additive, so a raw-only newer row cannot make an old banner claim
    # freshness against a stale usable date.
    raw_last_data_date: date | None = None
    latest_raw_data_date: date | None = None
    usable_last_data_date: date | None = None
    settled_last_data_date: date | None = None
    # Additive: an unrestricted maximum that lies past the validated receipt
    # (or past the absence of one). Null when the source cannot be judged at
    # all — unavailable or future-dated — so it never overrides the reason that
    # governs the date. A newer null-only row makes this true without activating
    # the legacy continuity reason.
    raw_ahead_of_validation: bool | None = None
    age_days: float | None = None
    age_basis: AgeBasis | None = None  # additive: unit of age_days, null when unmeasured
    status: str  # legacy vocabulary: fresh | stale | critical | unknown
    reason: str | None = None
    detail: str | None = None
    event_timing: str | None = None  # additive; not a health status


class FreshnessResponse(BaseModel):
    timestamp: datetime
    overall: str  # legacy vocabulary: fresh | stale | critical
    buckets: List[FreshnessBucket]


@router.get("/freshness", response_model=FreshnessResponse)
@cached(ttl=300, key_prefix="market_freshness")
async def get_market_freshness(
    db: AsyncSession = Depends(get_db),
) -> FreshnessResponse:
    # Every observation is read before the evidence clock is taken: the clock
    # that judges the payload is the response's own instant, never one that
    # predates the last query it describes.
    try:
        prices_dt = (await db.execute(
            select(func.max(StockPrice.time)).where(StockPrice.interval == "1D")
        )).scalar_one_or_none()
        prices_unavailable = False
    except Exception as error:
        logger.warning("public price observation unavailable: %s", type(error).__name__)
        await db.rollback()
        prices_dt, prices_unavailable = None, True

    try:
        completed = await _load_completed_foreign_settlement_dates(db, 100)
        foreign = await _load_foreign_public_observations(db, completed)
        foreign_unavailable = False
    except Exception as error:
        logger.warning("public foreign observation unavailable: %s", type(error).__name__)
        await db.rollback()
        foreign = {"raw": None, "usable": None, "validated": None}
        foreign_unavailable = True

    try:
        news_dt, news_crawled = await _load_market_news_freshness(db)
        news_unavailable = False
    except Exception as error:
        logger.warning("public news observation unavailable: %s", type(error).__name__)
        await db.rollback()
        news_dt, news_crawled = None, None
        news_unavailable = True

    now = _utcnow_naive()
    today = _market_today(now)

    prices_session = _session_day(prices_dt, VALUE_ICT_DATE)
    prices_age, prices_basis = _session_age_days(prices_session, now)
    prices_reason = None
    if prices_unavailable:
        prices_age, prices_basis, prices_reason = None, None, "observation_unavailable"
    elif prices_session is not None and prices_session > today:
        prices_age, prices_basis, prices_reason = None, None, "future_observation"
    prices_status = _classify_status(prices_age, (2, 7), prices_reason)

    foreign_age, foreign_basis = _session_age_days(foreign["validated"], now)
    foreign_reason = None
    if foreign_unavailable:
        foreign_age, foreign_basis, foreign_reason = None, None, "observation_unavailable"
    elif foreign["validated"] is not None and foreign["validated"] > today:
        foreign_age, foreign_basis, foreign_reason = None, None, "future_observation"
    # Legacy predicate, unchanged: the filtered MAX older clients read as
    # `raw_last_data_date` against the validated receipt. A null-only row that
    # moves the unrestricted maximum never activated this reason before, and it
    # does not activate it now.
    elif foreign["usable"] is not None and (
        foreign["validated"] is None or foreign["usable"] > foreign["validated"]
    ):
        foreign_reason = "latest_sync_unsettled"
    # A qualifier does not erase the validated receipt's own age.
    foreign_status = _classify_status(foreign_age, (2, 7), foreign_reason)
    # Additive: the raw-only condition the legacy reason deliberately omits.
    # Null when nothing lets it be judged — unavailable, future-dated, or no
    # unrestricted row at all — so it never overrides the reason that governs
    # the date and never turns an absent observation into evidence.
    raw_ahead_of_validation = (
        None if foreign_unavailable or foreign_reason == "future_observation"
        or foreign["raw"] is None
        else foreign["validated"] is None or foreign["raw"] > foreign["validated"]
    )
    # The receipt search is bounded, so the availability and future-dated
    # sentences keep precedence and every other sentence claims only what the
    # examined evidence supports — never a global absence of validation. When
    # there is no validated date at all, the legacy and additive paths share
    # the same no-validated sentence; neither claims a date to be "beyond".
    if foreign_reason == "observation_unavailable":
        foreign_detail = "Observation unavailable"
    elif foreign_reason == "future_observation":
        foreign_detail = "Future-dated observation; sync health unknown."
    elif foreign_reason == "latest_sync_unsettled" or raw_ahead_of_validation:
        foreign_detail = (
            "Newer raw rows were not validated by the evidence examined;"
            " no continuity is implied."
            if foreign["validated"] is not None
            else "No validated observation date was found in the evidence examined;"
                 " no continuity is implied."
        )
    else:
        foreign_detail = "Drives foreign-flow widget and the Transaction Flow buckets."

    news_age, news_basis, news_reason = _public_age_days(news_dt, now, VALUE_ICT_CLOCK)
    if news_unavailable:
        news_age, news_basis, news_reason = None, None, "observation_unavailable"
    news_status = _classify_status(news_age, (1, 3), news_reason)

    buckets = [
        FreshnessBucket(
            label="Daily prices", timestamp_basis="time", scope="daily_observations",
            value_basis=VALUE_ICT_DATE,
            last_data_date=prices_session,
            age_days=prices_age, age_basis=prices_basis, status=prices_status, reason=prices_reason,
            detail=("Observation unavailable" if prices_reason == "observation_unavailable"
                    else "Future-dated observation; sync health unknown."
                    if prices_reason == "future_observation"
                    else "Powers price charts, correlation matrix, beta 63D, and most quant widgets."),
        ),
        FreshnessBucket(
            label="Foreign trading", timestamp_basis="trade_date", scope="validated_trade_dates",
            value_basis=VALUE_ICT_DATE, last_data_date=foreign["validated"],
            raw_last_data_date=foreign["usable"], usable_last_data_date=foreign["usable"],
            latest_raw_data_date=foreign["raw"],
            raw_ahead_of_validation=raw_ahead_of_validation,
            settled_last_data_date=foreign["validated"], age_days=foreign_age,
            age_basis=foreign_basis,
            status=foreign_status, reason=foreign_reason, detail=foreign_detail,
        ),
        FreshnessBucket(
            label="Market news", timestamp_basis="published_date", scope="published_articles",
            value_basis=VALUE_ICT_CLOCK, fetched_at=news_crawled,
            last_data_date=_session_day(news_dt, VALUE_ICT_CLOCK), age_days=news_age,
            age_basis=news_basis,
            status=news_status, reason=news_reason,
            detail=("Observation unavailable" if news_reason == "observation_unavailable"
                    else "Future-dated publication; sync health unknown."
                    if news_reason == "future_observation"
                    else "Publication and crawl times are independent dataset maxima."
                    if news_crawled is not None else "Article timestamps in News & Events tab."),
        ),
    ]
    statuses = [bucket.status for bucket in buckets]
    overall = ("critical" if "critical" in statuses else
               "stale" if "stale" in statuses or "unknown" in statuses else "fresh")
    return FreshnessResponse(
        timestamp=now.replace(tzinfo=UTC), overall=overall, buckets=buckets
    )


class DataSourceEntry(BaseModel):
    key: str
    label: str
    description: str
    timestamp_basis: str
    scope: str
    value_basis: str = VALUE_ICT_DATE
    fetched_at: Optional[datetime] = None
    last_updated: datetime | None = None  # legacy shape/configured basis
    age_days: Optional[float] = None
    age_basis: AgeBasis | None = None  # additive: unit of age_days, null when unmeasured
    status: str  # legacy vocabulary: fresh | stale | critical | unknown
    next_sync: str | None = None  # informational configured cadence only
    # Additive evidence: absent means unknown, never a prediction.
    next_sync_label: str | None = None
    stale_after_days: float | None = None
    critical_after_days: float | None = None
    raw_last_updated: str | None = None
    usable_last_updated: str | None = None
    validated_last_updated: str | None = None
    crawler_last_seen: str | None = None
    publication_scope: str | None = None
    schedule_status: str | None = None
    worker_heartbeat_at: str | None = None
    schedule_expires_at: str | None = None
    stopped_at: str | None = None
    scheduled_next_run_at: str | None = None
    scheduled_last_run_at: str | None = None
    last_job_outcome_at: str | None = None
    last_job_outcome: str | None = None
    job_group: str | None = None
    source_eligibility: str | None = None
    reason: str | None = None
    event_timing: str | None = None
    # Corporate actions only: latest storage write instant (ISO UTC) or null.
    # Separate from `last_updated`, which carries the calendar date. A write
    # proves storage activity, never a successful sync or coverage.
    event_storage_last_written_at: str | None = None


class DataSourcesResponse(BaseModel):
    timestamp: datetime
    overall: str
    sources: List[DataSourceEntry]
    # Additive: the server's own monotonic elapsed milliseconds from handler
    # entry through the post-read evidence instant, floored and never negative.
    # The client already waited this long, so it must not charge that span
    # twice when it advances the evidence clock. Sampled once, at judgement.
    evidence_read_ms: int


# Curated public-safe sources. `next_sync` preserves the legacy operator
# string; it is never interpreted as a run prediction. The corrected cadence
# strings match the registered jobs for this checkout.
_PUBLIC_SOURCES: list[dict[str, Any]] = [
    {"key": "daily_prices", "label": "Daily prices",
     "description": "Powers price charts, correlation matrix, beta 63D, and most quant widgets.",
     "table": "stock_prices", "timestamp_column": "time", "value_basis": VALUE_ICT_DATE,
     "scope": "daily_observations", "filter": StockPrice.interval == "1D",
     "stale": 2, "critical": 7, "session_age": True,
     "next_sync": "Daily 09:00 UTC (16:00 VNT)"},
    {"key": "foreign_trading", "label": "Foreign trading",
     "description": "Foreign Flow widget and Transaction Flow buckets.",
     "table": "foreign_trading", "timestamp_column": "trade_date", "value_basis": VALUE_ICT_DATE,
     "scope": "raw_stored_rows", "stale": 2, "critical": 7, "session_age": True,
     # `daily_trading_sync` is the only scheduled `ForeignTrading` writer; the
     # intraday rotation writes ticks and order books, not this table.
     "next_sync": "Daily 09:20 UTC trading-flow sync"},
    {"key": "market_news", "label": "Market news",
     "description": "Vietnam market news feed (News & Events tab).",
     "table": "market_news", "timestamp_column": "published_date", "value_basis": VALUE_ICT_CLOCK,
     "scope": "published_articles", "stale": 1, "critical": 3,
     "next_sync": "Every hour at :00 UTC"},
    {"key": "company_news", "label": "Company news",
     "description": "Per-symbol news cards on Fundamentals tabs.",
     "table": "company_news", "timestamp_column": "published_date", "value_basis": VALUE_UTC,
     "scope": "published_articles", "stale": 2, "critical": 7,
     "next_sync": "Daily 10:30 UTC supplemental sync"},
    {"key": "financial_ratios", "label": "Financial ratios",
     "description": "P/E, ROE, valuation ratios used in screening, peer comparison, and risk dashboard.",
     "table": "financial_ratios", "timestamp_column": "updated_at", "value_basis": VALUE_UTC,
     "scope": "sync_storage_timestamps", "stale": 30, "critical": 90,
     "next_sync": "Daily 18:00 UTC (continuation; complete cycles reused 30 days)"},
    {"key": "rs_rating", "label": "RS rating",
     "description": "Relative-strength leaders/laggards rankings.",
     "table": "screener_snapshots", "timestamp_column": "snapshot_date", "value_basis": VALUE_ICT_DATE,
     "scope": "stored_snapshots", "filter": ScreenerSnapshot.rs_rating.is_not(None),
     "stale": 2, "critical": 7, "session_age": True, "next_sync": "Daily 09:10 UTC"},
    {"key": "screener_snapshot", "label": "Screener snapshot",
     "description": "Screening universe used for peer lookup and quant filters.",
     "table": "screener_snapshots", "timestamp_column": "snapshot_date", "value_basis": VALUE_ICT_DATE,
     "scope": "stored_snapshots", "stale": 2, "critical": 7, "session_age": True,
     "next_sync": "Daily 09:00 UTC"},
    {"key": "company_events", "label": "Corporate actions",
     "description": "Dividends, AGMs, and splits in Events Calendar.",
     "table": "company_events", "timestamp_column": "event_date", "value_basis": VALUE_ICT_DATE,
     "scope": "scheduled_events", "stale": 14, "critical": 60,
     "next_sync": "Daily 09:00 UTC daily sync (corporate-action stage)"},
    {"key": "shareholders", "label": "Shareholders",
     "description": "Major shareholder disclosures.",
     "table": "shareholders", "timestamp_column": "updated_at", "value_basis": VALUE_UTC,
     "scope": "sync_storage_timestamps", "stale": 30, "critical": 180,
     "next_sync": "Daily 10:30 UTC supplemental sync"},
]


def _source_max_column(spec: dict[str, Any]):
    from vnibb.models.company import Shareholder
    from vnibb.models.market_news import MarketNews
    from vnibb.models.news import CompanyEvent, CompanyNews

    columns = {
        "stock_prices": StockPrice.time,
        "company_news": CompanyNews.published_date,
        "financial_ratios": FinancialRatio.updated_at,
        "screener_snapshots": ScreenerSnapshot.snapshot_date,
        "company_events": CompanyEvent.event_date,
        "shareholders": Shareholder.updated_at,
    }
    column = columns.get(spec["table"])
    if column is None:  # pragma: no cover - guarded by _PUBLIC_SOURCES
        raise LookupError(f"no typed observation column for {spec['table']}")
    return MarketNews.published_date if spec["key"] == "market_news" else column


async def _probe_source_max(db: AsyncSession, spec: dict[str, Any]):
    """One typed aggregate; failures are isolated by the caller."""
    column = _source_max_column(spec)
    statement = select(func.max(column))
    if spec.get("filter") is not None:
        statement = statement.where(spec["filter"])
    value = (await db.execute(statement)).scalar_one_or_none()
    # SQLite can hand back a date/time string for an aggregate; interpret it in
    # the column's own declared type so the age helper always gets a typed value.
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            try:
                value = date.fromisoformat(value[:10])
            except ValueError:  # pragma: no cover - unparsable legacy value
                return None
        python_type = getattr(getattr(column, "type", None), "python_type", None)
        if python_type is date:
            return value.date() if isinstance(value, datetime) else value
    return value


async def _probe_event_storage_write(db: AsyncSession) -> datetime | None:
    """Latest corporate-action write instant, independent of the event date.

    `company_events.event_date` is calendar data; `updated_at` is when a row was
    last written. Storage activity is not a successful sync and says nothing
    about coverage, so the two are published separately.
    """
    from vnibb.models.news import CompanyEvent

    value = (await db.execute(select(func.max(CompanyEvent.updated_at)))).scalar_one_or_none()
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:  # pragma: no cover - unparsable legacy value
            return None
    return value


@router.get("/data-sources/freshness", response_model=DataSourcesResponse)
async def get_data_sources_freshness(
    db: AsyncSession = Depends(get_db),
) -> DataSourcesResponse:
    """Read-only Settings view. Refresh/re-fetch only; never starts a job."""
    # Entry instant on the same monotonic clock the response publishes, so the
    # client can discount the wait that already elapsed on this server.
    requested = _monotonic()
    # Phase 1 — every read. Nothing is judged here: the evidence clock is taken
    # after the last query returns, so no field describes an instant that
    # predates the data it summarises.
    schedule_rows = await _load_scheduler_rows(db)
    # Preloads are optional and independently guarded: one unavailable table
    # cannot take down the whole response.
    try:
        completed_dates = await _load_completed_foreign_settlement_dates(db, 100)
        foreign = await _load_foreign_public_observations(db, completed_dates)
        foreign_unavailable = False
    except Exception as error:
        logger.warning("public foreign observation unavailable: %s", type(error).__name__)
        await db.rollback()
        foreign = {"raw": None, "usable": None, "validated": None}
        foreign_unavailable = True
    try:
        news_published, news_crawled = await _load_market_news_freshness(db)
        news_unavailable = False
    except Exception as error:
        logger.warning("public news observation unavailable: %s", type(error).__name__)
        await db.rollback()
        news_published, news_crawled = None, None
        news_unavailable = True

    probes: dict[str, dict[str, Any]] = {}
    for spec in _PUBLIC_SOURCES:
        key = spec["key"]
        probe: dict[str, Any] = {"value": None, "fetched_at": None,
                                 "unavailable": False, "storage_written_at": None}
        try:
            if key == "market_news":
                probe["value"] = news_published
                probe["fetched_at"] = news_crawled
                probe["unavailable"] = news_unavailable
            elif key == "foreign_trading":
                probe["value"] = foreign["validated"]
                probe["unavailable"] = foreign_unavailable
            else:
                probe["value"] = await _probe_source_max(db, spec)
        except Exception as error:
            logger.warning("data-sources freshness probe failed for %s: %s",
                           spec["table"], type(error).__name__)
            await db.rollback()
            probe["unavailable"] = True
        if key == "company_events":
            # The calendar date and the ingestion write are separate evidence.
            # A freshly written calendar proves storage activity, never a
            # successful sync or coverage; a date alone proves neither.
            try:
                probe["storage_written_at"] = await _probe_event_storage_write(db)
            except Exception as error:
                logger.warning("corporate-action storage write unavailable: %s",
                               type(error).__name__)
                await db.rollback()
        probes[key] = probe

    # Phase 2 — evidence clock, then judgement, then the response built from it.
    # The monotonic span brackets the wall-clock sample itself: it covers every
    # read plus the instant it was stamped, and is measured once here so no
    # later recomputation can drift from the clock that judged these fields.
    now = _utcnow_naive()
    evidence_read_ms = max(0, int((_monotonic() - requested) * 1000))
    schedule = _schedule_evidence(schedule_rows, now)
    today = _market_today(now)

    sources: list[DataSourceEntry] = []
    health_statuses: list[str] = []

    for spec in _PUBLIC_SOURCES:
        key = spec["key"]
        probe = probes[key]
        last_value: datetime | date | None = probe["value"]
        fetched_at: Optional[datetime] = probe["fetched_at"]
        reason: str | None = "observation_unavailable" if probe["unavailable"] else None
        raw_updated = usable_updated = validated_updated = None
        event_timing: str | None = None
        if key == "foreign_trading":
            # The legacy field is the unrestricted raw maximum. Health is
            # judged on the validated date only; no "through" continuity.
            raw_updated = _iso_value(foreign["raw"])
            usable_updated = _iso_value(foreign["usable"])
            validated_updated = _iso_value(foreign["validated"])
            if reason is None:
                if foreign["raw"] is not None and foreign["validated"] is None:
                    reason = "awaiting_settlement_validation"
                elif (foreign["raw"] is not None and foreign["validated"] is not None
                      and foreign["raw"] > foreign["validated"]):
                    reason = "latest_sync_unsettled"

        age_days: Optional[float] = None
        age_basis: AgeBasis | None = None
        if key == "company_events" and isinstance(last_value, date) and not isinstance(last_value, datetime):
            # Calendar timing is additive information. It is not a sync age
            # unless the ingestion write itself can be measured.
            if last_value > today:
                event_timing = "upcoming"
                reason = "future_event_date"
            elif last_value == today:
                event_timing = "current"
                reason = "current_event_date"
            else:
                event_timing = "past"
                reason = "event_date_only"
        elif key == "company_events":
            # No event date to classify. Storage evidence, when present, is
            # published in its own separate field rather than merged here.
            event_timing = "unknown"
            reason = reason or "observation_unavailable"
        elif spec.get("session_age"):
            observed = _session_day(last_value, spec["value_basis"])
            age_days, age_basis = _session_age_days(observed, now)
            if observed is not None and observed > today:
                age_days, age_basis, reason = None, None, "future_observation"
        else:
            age_days, age_basis, future_reason = _public_age_days(
                last_value, now, spec["value_basis"]
            )
            if future_reason:
                reason = reason or future_reason

        status = _classify_status(age_days, (spec["stale"], spec["critical"]), reason)
        # A corporate-action calendar date is not ingestion evidence, so it
        # never decides the pipeline-wide health label.
        if key != "company_events":
            health_statuses.append(status)
        evidence = _source_schedule_evidence(schedule, key, now)
        producer = _SOURCE_PRODUCERS.get(key, {})

        sources.append(DataSourceEntry(
            key=key, label=spec["label"], description=spec["description"],
            timestamp_basis=spec["timestamp_column"], scope=spec["scope"],
            value_basis=spec["value_basis"], fetched_at=fetched_at,
            last_updated=_legacy_last_updated(
                foreign["raw"] if key == "foreign_trading" else last_value
            ),
            age_days=age_days, age_basis=age_basis, status=status, next_sync=spec.get("next_sync"),
            next_sync_label="Configured cadence" if spec.get("next_sync") else None,
            stale_after_days=float(spec["stale"]), critical_after_days=float(spec["critical"]),
            raw_last_updated=raw_updated, usable_last_updated=usable_updated,
            validated_last_updated=validated_updated,
            crawler_last_seen=_iso_value(fetched_at),
            publication_scope=("dataset_maxima" if key in {"market_news", "company_news"} else None),
            # Storage-write evidence belongs to the source that has two
            # independent clocks; every other row leaves it null.
            event_storage_last_written_at=(
                _iso_value(probe["storage_written_at"]) if key == "company_events" else None
            ),
            schedule_status=evidence["schedule_status"],
            worker_heartbeat_at=evidence["worker_heartbeat_at"],
            schedule_expires_at=evidence["schedule_expires_at"],
            stopped_at=evidence.get("stopped_at"),
            scheduled_next_run_at=evidence["scheduled_next_run_at"],
            scheduled_last_run_at=evidence["scheduled_last_run_at"],
            last_job_outcome_at=evidence["last_job_outcome_at"],
            last_job_outcome=evidence["last_job_outcome"],
            job_group=evidence["job_group"],
            source_eligibility=("active" if producer.get("active") is True
                                 else "pending" if producer.get("active") is False else "unknown"),
            reason=reason, event_timing=event_timing,
        ))

    overall = ("critical" if "critical" in health_statuses else
               "stale" if "stale" in health_statuses or "unknown" in health_statuses else "fresh")
    return DataSourcesResponse(
        timestamp=now.replace(tzinfo=UTC), overall=overall, sources=sources,
        evidence_read_ms=evidence_read_ms,
    )
