"""
VnStock Equity Historical Fetcher

Fetches historical OHLCV (Open, High, Low, Close, Volume) price data
for Vietnam-listed stocks using the vnstock library.
"""

import asyncio
import logging
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, List, Optional

from pydantic import BaseModel, Field, PrivateAttr, field_validator

from vnibb.core.config import settings
from vnibb.core.exceptions import (
    ProviderCredentialRefusedError,
    ProviderError,
    ProviderTimeoutError,
)
from vnibb.core.price_units import (
    PriceUnit,
    history_price_records,
    is_index_symbol,
    normalize_price_record,
)
from vnibb.providers.base import BaseFetcher
from vnibb.providers.vnstock.runtime import run_reference_provider, validate_source

logger = logging.getLogger(__name__)


class EquityHistoricalQueryParams(BaseModel):
    """
    Query parameters for historical price data.

    Matches OpenBB's EquityHistoricalQueryParams structure.
    """

    symbol: str = Field(
        ...,
        min_length=1,
        max_length=10,
        description="Stock ticker symbol (e.g., VNM, FPT, VIC)",
    )
    start_date: date = Field(
        default_factory=lambda: date.today() - timedelta(days=365),
        description="Start date for historical data (YYYY-MM-DD); defaults to one year ago",
    )
    end_date: date = Field(
        default_factory=date.today,
        description="End date for historical data (defaults to today)",
    )
    interval: str = Field(
        default="1D",
        pattern=r"^(1m|5m|15m|30m|1H|1D|1W|1M)$",
        description="Data interval: 1m, 5m, 15m, 30m, 1H, 1D, 1W, 1M",
    )
    source: str = Field(
        default="VCI",
        pattern=r"^VCI$",
        description="Data source: free VCI",
    )

    @field_validator("symbol")
    @classmethod
    def uppercase_symbol(cls, v: str) -> str:
        """Ensure symbol is uppercase."""
        return v.upper().strip()

    @field_validator("end_date")
    @classmethod
    def validate_date_range(cls, v: date, info) -> date:
        """Ensure end_date >= start_date."""
        start = info.data.get("start_date")
        if start and v < start:
            raise ValueError("end_date must be >= start_date")
        return v

    model_config = {
        "json_schema_extra": {
            "example": {
                "symbol": "VNM",
                "start_date": "2024-01-01",
                "end_date": "2024-12-31",
                "interval": "1D",
                "source": "VCI",
            }
        }
    }


class EquityHistoricalData(BaseModel):
    """
    Standardized OHLCV data response.

    Follows OpenBB's EquityHistoricalData structure.
    """

    symbol: str = Field(..., description="Stock ticker symbol")
    time: date = Field(..., description="Trading date")
    open: float = Field(..., description="Opening price")
    high: float = Field(..., description="Highest price")
    low: float = Field(..., description="Lowest price")
    close: float = Field(..., description="Closing price")
    volume: int | None = Field(None, description="Trading volume; null when unobserved or invalid")
    price_unit: PriceUnit = Field(default="unknown", description="Canonical price unit, independent of adjustment mode")
    price_source: Optional[str] = Field(
        None,
        description="OHLC source provenance (e.g. vnstock_vnd:KBS, vnstock_history:VCI, vietcap); never inferred from magnitude",
    )
    volume_source: str | None = Field(
        None,
        description="Source of borrowed volume; the resolving reader if no record source is known",
    )
    volume_resolution_source: str | None = Field(
        None,
        description="Reader that supplied borrowed volume, independent of the OHLC reader",
    )

    # Retained records can carry source lineage that is not exposed as price_source.
    _retained_volume_source: str | None = PrivateAttr(default=None)

    # Optional extended fields from vnstock
    value: Optional[float] = Field(None, description="Trading value in VND")
    raw_close: Optional[float] = Field(None, description="Raw unadjusted closing price")
    adjusted_close: Optional[float] = Field(
        None, description="Adjusted closing price when available"
    )
    adjustment_factor: Optional[float] = Field(
        None, description="Adjustment factor applied to OHLC values"
    )
    adjustment_mode: str = Field(default="raw", description="Requested adjustment mode")
    adjustment_applied: bool = Field(
        default=False, description="Whether adjusted OHLC values were applied"
    )

    @field_validator("volume", mode="before")
    @classmethod
    def validate_volume(cls, value: Any) -> int | None:
        # The browser must be able to represent the share count exactly.
        max_exact_volume = 2**53 - 1
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value if 0 <= value <= max_exact_volume else None
        try:
            volume = Decimal(str(value))
        except (InvalidOperation, ValueError):
            return None
        if not volume.is_finite() or not 0 <= volume <= max_exact_volume:
            return None
        return int(volume) if volume == volume.to_integral_value() else None

    model_config = {
        "json_schema_extra": {
            "example": {
                "symbol": "VNM",
                "time": "2024-06-15",
                "open": 75000.0,
                "high": 76500.0,
                "low": 74800.0,
                "close": 76200.0,
                "volume": 1234567,
                "value": 93000000000.0,
                "raw_close": 76200.0,
                "adjusted_close": 75840.0,
                "adjustment_factor": 0.9953,
                "adjustment_mode": "adjusted",
                "adjustment_applied": True,
            }
        }
    }


from vnibb.core.retry import circuit_breaker, vnstock_cb


class HistoricalProviderRows(list[EquityHistoricalData]):
    """Dated unit rejections survive conversion to usable OHLCV rows."""

    def __init__(self) -> None:
        super().__init__()
        self.unit_excluded_dates: list[date] = []


class VnstockEquityHistoricalFetcher(
    BaseFetcher[EquityHistoricalQueryParams, EquityHistoricalData]
):
    """
    Fetcher for historical equity prices via vnstock library.

    Primary data source for OHLCV data. Falls back to scraper
    if vnstock fails or returns empty data.
    """

    provider_name = "vnstock"
    requires_credentials = False

    @staticmethod
    def transform_query(params: EquityHistoricalQueryParams) -> dict[str, Any]:
        """
        Transform query params to vnstock-compatible format.

        vnstock.stock().quote.history() expects:
        - start: str (YYYY-MM-DD)
        - end: str (YYYY-MM-DD)
        - interval: str (1D, 1W, etc.)
        """
        return {
            "symbol": params.symbol.upper(),
            "start": params.start_date.isoformat(),
            "end": params.end_date.isoformat(),
            "interval": params.interval,
            "source": params.source,
        }

    @staticmethod
    @circuit_breaker(vnstock_cb)
    async def extract_data(
        query: dict[str, Any],
        credentials: Optional[dict[str, str]] = None,
    ) -> List[dict[str, Any]]:
        """
        Fetch historical data from vnstock.

        vnstock is synchronous, so we run it in a thread pool executor
        to avoid blocking the async event loop.
        """
        source = validate_source(query.get("source"))

        def _fetch_sync() -> List[dict[str, Any]]:
            """Synchronous fetch wrapped for executor."""
            try:
                from vnibb.providers.vnstock.runtime import get_quote_class

                quote = get_quote_class()(symbol=query["symbol"], source=source)
                df = quote.history(
                    start=query["start"],
                    end=query["end"],
                    interval=query["interval"],
                )

                if df is None or df.empty:
                    logger.warning(f"No data returned for {query['symbol']}")
                    return []

                return history_price_records(df, symbol=query["symbol"], source=source, provider=quote)

            except ProviderCredentialRefusedError:
                raise
            except Exception as e:
                logger.error(f"vnstock fetch error for {query['symbol']}: {e}")
                raise ProviderError(
                    message=str(e),
                    provider="vnstock",
                    details={"symbol": query["symbol"]},
                )

        try:
            return await run_reference_provider(
                _fetch_sync, settings.vnstock_timeout,
                key=("historical", source, tuple(sorted(query.items()))),
            )
        except asyncio.TimeoutError:
            raise ProviderTimeoutError(provider="vnstock", timeout_seconds=settings.vnstock_timeout)

    @staticmethod
    def transform_data(
        params: EquityHistoricalQueryParams,
        data: List[dict[str, Any]],
    ) -> HistoricalProviderRows:
        """
        Transform raw vnstock response to standardized EquityHistoricalData.

        vnstock returns columns: time, open, high, low, close, volume
        Some sources may also include: value, ticker
        """
        results = HistoricalProviderRows()
        symbol = params.symbol.upper()
        expected_unit = "index_points" if is_index_symbol(symbol) else "VND"

        for row in data:
            try:
                row = normalize_price_record(row, symbol=symbol, source=row.get("price_source") or f"vnstock5_history:{params.source.upper()}")
                # Handle different column names from different sources
                time_value = row.get("time") or row.get("date") or row.get("trading_date")

                # Parse date if it's a string
                if isinstance(time_value, str):
                    time_value = date.fromisoformat(time_value[:10])
                elif hasattr(time_value, "date"):
                    time_value = time_value.date()
                if (
                    row["price_unit"] != expected_unit
                    and isinstance(time_value, date)
                    and not isinstance(time_value, datetime)
                ):
                    results.unit_excluded_dates.append(time_value)

                results.append(
                    EquityHistoricalData(
                        symbol=symbol,
                        time=time_value,
                        price_unit=row["price_unit"],
                        price_source=row.get("price_source"),
                        open=float(row.get("open") or row.get("price") or 0),
                        high=float(row.get("high") or 0),
                        low=float(row.get("low") or 0),
                        close=float(row.get("close") or row.get("price") or 0),
                        volume=row.get("volume"),
                        value=float(row["value"]) if row.get("value") else None,
                        raw_close=float(row.get("raw_close") if row.get("raw_close") is not None else row.get("close") or row.get("price") or 0),
                        adjusted_close=float(row["adjusted_close"]) if row.get("adjusted_close") is not None else float(row["adj_close"]) if row.get("adj_close") is not None else None,
                    )
                )
            except (KeyError, ValueError, TypeError, OverflowError) as e:
                logger.warning(f"Skipping invalid row: {row}, error: {e}")
                continue

        return results
