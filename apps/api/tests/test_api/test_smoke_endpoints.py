import asyncio
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from vnibb.models.company import Company, Shareholder
from vnibb.models.comparison import StockComparison
from vnibb.models.financials import BalanceSheet, CashFlow, IncomeStatement
from vnibb.models.market_news import MarketNews
from vnibb.models.news import CompanyEvent, Dividend
from vnibb.models.screener import ScreenerSnapshot
from vnibb.models.stock import Stock, StockIndex, StockPrice
from vnibb.models.sync_status import SyncStatus
from vnibb.models.trading import FinancialRatio, ForeignTrading, OrderbookSnapshot, OrderFlowDaily
from vnibb.providers.vnstock.equity_historical import EquityHistoricalData
from vnibb.providers.vnstock.equity_profile import EquityProfileData
from vnibb.providers.vnstock.equity_screener import ScreenerData
from vnibb.providers.vnstock.financial_ratios import FinancialRatioData
from vnibb.providers.vnstock.financials import FinancialStatementData
from vnibb.providers.vnstock.foreign_trading import ForeignTradingData
from vnibb.providers.vnstock.intraday import IntradayTradeData
from vnibb.providers.vnstock.price_depth import OrderLevel, PriceDepthData
from vnibb.providers.vnstock.market_overview import MarketIndexData
from vnibb.providers.vnstock.stock_quote import StockQuoteData
from vnibb.providers.vnstock.trading_stats import TradingStatsData
from vnibb.services.sector_service import SectorPerformance, StockBrief


def annual_lineage(period: str, statement_type: str, fiscal_year: int, **metrics) -> dict:
    """A real persisted canonical envelope, as the writer stores it.

    Growth (and every other column reader) serves a row from `canonical_data`
    only, so a bare basis dictionary is not evidence: this helper builds the
    complete envelope the sync actually persists.
    """
    numeric = {"int", "float", "Optional[int]", "Optional[float]"}
    envelope = {
        name: 0.0
        for name, info in FinancialStatementData.model_fields.items()
        if str(info.annotation) in numeric or info.annotation in (int, float)
    }
    envelope.update(
        symbol="VNM",
        period=period,
        period_type="quarter" if "Q" in period else "year",
        statement_type=statement_type,
        fiscal_year=fiscal_year,
        fiscal_quarter=int(period[1]) if "Q" in period else None,
        source="vietcap",
        currency="VND",
        value_unit="VND",
        consolidation_basis="consolidated",
        flow_basis="annual",
        source_periods=[],
        unit_metadata={
            field: {
                "source_unit": "VND",
                "value_unit": "VND/share" if field in {"eps", "eps_diluted"} else "VND",
            }
            for field in metrics
        },
        **metrics,
    )
    envelope["raw_data"] = {}
    return {"_financial_lineage": {"canonical_data": envelope}}


@pytest.fixture
def quote_database(test_engine, monkeypatch):
    monkeypatch.setattr("vnibb.api.v1.equity.async_session_factory", async_sessionmaker(
        test_engine, expire_on_commit=False,
    ))



@pytest.mark.asyncio
async def test_live_health_endpoint_returns_200(client):
    response = await client.get("/live")
    assert response.status_code == 200
    payload = response.json()
    assert payload["alive"] is True
    assert response.headers["X-API-Version"]
    assert response.headers["X-Data-Source"] == "postgres"


@pytest.mark.asyncio
async def test_ready_health_endpoint_returns_200(client):
    response = await client.get("/ready")
    assert response.status_code == 200
    payload = response.json()
    assert payload["ready"] is True


@pytest.mark.asyncio
async def test_admin_sync_status_alias_returns_freshness_payload(admin_client):
    response = await admin_client.get("/api/v1/admin/sync-status")

    assert response.status_code == 200
    payload = response.json()
    assert "data_freshness" in payload


@pytest.mark.asyncio
async def test_admin_sync_status_returns_recent_sync_jobs(admin_client, test_db):
    test_db.add(
        SyncStatus(
            sync_type="full_market",
            started_at=datetime(2026, 3, 20, 10, 0, 0),
            completed_at=datetime(2026, 3, 20, 10, 30, 0),
            success_count=25,
            error_count=1,
            status="completed",
            additional_data={"job_id": "full-market-1"},
        )
    )
    await test_db.commit()

    response = await admin_client.get("/api/v1/admin/sync-status")

    assert response.status_code == 200
    payload = response.json()
    assert len(payload["sync_jobs"]) == 1
    assert payload["sync_jobs"][0]["sync_type"] == "full_market"
    assert payload["last_successful_sync"] == "2026-03-20T10:30:00"


@pytest.mark.asyncio
async def test_income_statement_endpoint_orders_oldest_first_and_enrichs_missing_fields(
    client, test_db, monkeypatch
):
    test_db.add_all(
        [
            IncomeStatement(
                id=100,
                symbol="VNM",
                period="2024",
                period_type="year",
                fiscal_year=2024,
                revenue=1000.0,
                operating_income=200.0,
                net_income=150.0,
                raw_data={"_financial_lineage": {"value_unit": "VND", "canonical_data": {
                    "symbol": "VNM", "period": "2024", "fiscal_year": 2024, "statement_type": "income", "source": "fixture",
                    "currency": "VND", "value_unit": "VND", "consolidation_basis": "Consolidated", "flow_basis": "annual",
                    "unit_metadata": {field: {"unit": "VND", "source_unit": "VND"} for field in
                                      ("revenue", "operating_income", "net_income", "selling_general_admin")},
                    "revenue": 1000, "operating_income": 200, "net_income": 150, "selling_general_admin": -100}}},
            ),
            IncomeStatement(
                id=101,
                symbol="VNM",
                period="2023",
                period_type="year",
                fiscal_year=2023,
                revenue=900.0,
                operating_income=180.0,
                net_income=130.0,
                raw_data={"_financial_lineage": {"value_unit": "VND", "canonical_data": {
                    "symbol": "VNM", "period": "2023", "fiscal_year": 2023, "statement_type": "income", "source": "fixture",
                    "currency": "VND", "value_unit": "VND", "consolidation_basis": "Consolidated", "flow_basis": "annual",
                    "unit_metadata": {field: {"unit": "VND", "source_unit": "VND"} for field in
                                      ("revenue", "operating_income", "net_income", "selling_general_admin")},
                    "revenue": 900, "operating_income": 180, "net_income": 130, "selling_general_admin": -80}}},
            ),
            CashFlow(
                id=100,
                symbol="VNM",
                period="2024",
                period_type="year",
                fiscal_year=2024,
                depreciation=30.0,
                operating_cash_flow=150.0,
                capital_expenditure=-40.0,
                raw_data={"_financial_lineage": {"value_unit": "VND", "canonical_data": {
                    "symbol": "VNM", "period": "2024", "fiscal_year": 2024, "statement_type": "cashflow", "source": "fixture",
                    "currency": "VND", "value_unit": "VND", "consolidation_basis": "Consolidated", "flow_basis": "annual",
                    "unit_metadata": {field: {"unit": "VND", "source_unit": "VND"} for field in
                                      ("depreciation", "operating_cash_flow", "capex")},
                    "depreciation": 30, "operating_cash_flow": 150, "capex": -40}}},
            ),
            CashFlow(
                id=101,
                symbol="VNM",
                period="2023",
                period_type="year",
                fiscal_year=2023,
                depreciation=25.0,
                operating_cash_flow=120.0,
                capital_expenditure=-35.0,
                raw_data={"_financial_lineage": {"value_unit": "VND", "canonical_data": {
                    "symbol": "VNM", "period": "2023", "fiscal_year": 2023, "statement_type": "cashflow", "source": "fixture",
                    "currency": "VND", "value_unit": "VND", "consolidation_basis": "Consolidated", "flow_basis": "annual",
                    "unit_metadata": {field: {"unit": "VND", "source_unit": "VND"} for field in
                                      ("depreciation", "operating_cash_flow", "capex")},
                    "depreciation": 25, "operating_cash_flow": 120, "capex": -35}}},
            ),
        ]
    )
    await test_db.commit()

    async def fake_get_financials_with_ttm(*args, **kwargs):
        return []

    monkeypatch.setattr("vnibb.api.v1.equity.get_financials_with_ttm", fake_get_financials_with_ttm)

    response = await client.get("/api/v1/equity/VNM/income-statement?period=FY&limit=5")

    assert response.status_code == 200
    payload = response.json()
    periods = [row["period"] for row in payload["data"]]
    assert periods == ["2023", "2024"]
    latest = payload["data"][-1]
    assert latest["selling_general_admin"] == -100.0
    assert latest["depreciation"] == 30.0
    assert latest["ebitda"] == 230.0


@pytest.mark.asyncio
async def test_balance_and_cash_flow_endpoints_enrich_fields_and_order_oldest_first(
    client, test_db, monkeypatch
):
    test_db.add_all(
        [
            BalanceSheet(
                id=200,
                symbol="VNM",
                period="2024",
                period_type="year",
                fiscal_year=2024,
                total_assets=2000.0,
                total_liabilities=900.0,
                total_equity=1100.0,
                raw_data={
                    "n_1.short_term_trade_accounts_payable": 85.0,
                    "Good will (Bn. VND)": 12.0,
                    "n_3.intangible_fixed_assets": 18.0,
                    "_financial_lineage": {"value_unit": "VND", "canonical_data": {
                        "symbol": "VNM", "period": "2024", "fiscal_year": 2024, "statement_type": "balance", "source": "fixture",
                        "currency": "VND", "value_unit": "VND", "consolidation_basis": "Consolidated", "flow_basis": "instant",
                        "unit_metadata": {field: {"unit": "VND", "source_unit": "VND"} for field in
                                          ("total_assets", "total_liabilities", "total_equity", "accounts_payable", "goodwill", "intangible_assets")},
                        "total_assets": 2000, "total_liabilities": 900, "total_equity": 1100,
                        "accounts_payable": 85, "goodwill": 12, "intangible_assets": 18}},
                },
            ),
            BalanceSheet(
                id=201,
                symbol="VNM",
                period="2023",
                period_type="year",
                fiscal_year=2023,
                total_assets=1800.0,
                total_liabilities=800.0,
                total_equity=1000.0,
                raw_data={
                    "n_1.short_term_trade_accounts_payable": 80.0,
                    "_financial_lineage": {"value_unit": "VND", "canonical_data": {
                        "symbol": "VNM", "period": "2023", "fiscal_year": 2023, "statement_type": "balance", "source": "fixture",
                        "currency": "VND", "value_unit": "VND", "consolidation_basis": "Consolidated", "flow_basis": "instant",
                        "unit_metadata": {field: {"unit": "VND", "source_unit": "VND"} for field in
                                          ("total_assets", "total_liabilities", "total_equity", "accounts_payable")},
                        "total_assets": 1800, "total_liabilities": 800, "total_equity": 1000, "accounts_payable": 80}},
                },
            ),
            CashFlow(
                id=200,
                symbol="VNM",
                period="2024",
                period_type="year",
                fiscal_year=2024,
                operating_cash_flow=200.0,
                capital_expenditure=-50.0,
                free_cash_flow=None,
                raw_data={"_financial_lineage": {"value_unit": "VND", "canonical_data": {
                    "symbol": "VNM", "period": "2024", "fiscal_year": 2024, "statement_type": "cashflow", "source": "fixture",
                    "currency": "VND", "value_unit": "VND", "consolidation_basis": "Consolidated", "flow_basis": "annual",
                    "unit_metadata": {field: {"unit": "VND", "source_unit": "VND"} for field in
                                      ("operating_cash_flow", "capex")},
                    "operating_cash_flow": 200, "capex": -50}}},
            ),
            CashFlow(
                id=201,
                symbol="VNM",
                period="2023",
                period_type="year",
                fiscal_year=2023,
                operating_cash_flow=170.0,
                capital_expenditure=-40.0,
                free_cash_flow=None,
                raw_data={"_financial_lineage": {"value_unit": "VND", "canonical_data": {
                    "symbol": "VNM", "period": "2023", "fiscal_year": 2023, "statement_type": "cashflow", "source": "fixture",
                    "currency": "VND", "value_unit": "VND", "consolidation_basis": "Consolidated", "flow_basis": "annual",
                    "unit_metadata": {field: {"unit": "VND", "source_unit": "VND"} for field in
                                      ("operating_cash_flow", "capex")},
                    "operating_cash_flow": 170, "capex": -40}}},
            ),
        ]
    )
    await test_db.commit()

    async def fake_get_financials_with_ttm(*args, **kwargs):
        return []

    monkeypatch.setattr("vnibb.api.v1.equity.get_financials_with_ttm", fake_get_financials_with_ttm)

    balance_response = await client.get("/api/v1/equity/VNM/balance-sheet?period=FY&limit=5")
    cash_response = await client.get("/api/v1/equity/VNM/cash-flow?period=FY&limit=5")

    assert balance_response.status_code == 200
    assert cash_response.status_code == 200

    balance_payload = balance_response.json()
    cash_payload = cash_response.json()

    assert [row["period"] for row in balance_payload["data"]] == ["2023", "2024"]
    assert [row["period"] for row in cash_payload["data"]] == ["2023", "2024"]
    assert balance_payload["data"][-1]["accounts_payable"] == 85.0
    assert balance_payload["data"][-1]["goodwill"] == 12.0
    assert balance_payload["data"][-1]["intangible_assets"] == 18.0
    assert cash_payload["data"][-1]["free_cash_flow"] == 150.0


@pytest.mark.asyncio
async def test_income_statement_endpoint_supports_sequential_quarter_alias(
    client, test_db, monkeypatch
):
    test_db.add_all(
        [
            IncomeStatement(
                id=300,
                symbol="VNM",
                period="2024-Q1",
                period_type="quarter",
                fiscal_year=2024,
                fiscal_quarter=1,
                revenue=100.0,
            ),
            IncomeStatement(
                id=301,
                symbol="VNM",
                period="2024-Q2",
                period_type="quarter",
                fiscal_year=2024,
                fiscal_quarter=2,
                revenue=110.0,
            ),
            IncomeStatement(
                id=302,
                symbol="VNM",
                period="2024-Q3",
                period_type="quarter",
                fiscal_year=2024,
                fiscal_quarter=3,
                revenue=120.0,
            ),
            IncomeStatement(
                id=303,
                symbol="VNM",
                period="2024-Q4",
                period_type="quarter",
                fiscal_year=2024,
                fiscal_quarter=4,
                revenue=130.0,
            ),
            IncomeStatement(
                id=304,
                symbol="VNM",
                period="2025-Q1",
                period_type="quarter",
                fiscal_year=2025,
                fiscal_quarter=1,
                revenue=140.0,
            ),
            IncomeStatement(
                id=305,
                symbol="VNM",
                period="2025-Q2",
                period_type="quarter",
                fiscal_year=2025,
                fiscal_quarter=2,
                revenue=150.0,
            ),
        ]
    )
    await test_db.commit()

    async def fake_get_financials_with_ttm(*args, **kwargs):
        return []

    monkeypatch.setattr("vnibb.api.v1.equity.get_financials_with_ttm", fake_get_financials_with_ttm)

    response = await client.get("/api/v1/equity/VNM/income-statement?period=Q&limit=8")

    assert response.status_code == 200
    payload = response.json()
    assert [row["period"] for row in payload["data"]] == [
        "Q1-2024",
        "Q2-2024",
        "Q3-2024",
        "Q4-2024",
        "Q1-2025",
        "Q2-2025",
    ]


@pytest.mark.asyncio
async def test_screener_smoke_returns_data(client, monkeypatch):
    async def fake_screener_fetch(_params):
        return [
            ScreenerData(
                symbol="VNM",
                organ_name="Vinamilk",
                exchange="HOSE",
                industry_name="Food",
                price=75000,
                price_unit="VND",
                market_cap=150000000000,
                updated_at=datetime(2026, 3, 14, 15, 0, 0),
            )
        ]

    monkeypatch.setattr(
        "vnibb.api.v1.screener.VnstockScreenerFetcher.fetch",
        fake_screener_fetch,
    )

    response = await client.get("/api/v1/screener/?limit=1&use_cache=false")
    assert response.status_code == 200
    payload = response.json()
    assert "data" in payload
    assert len(payload["data"]) == 1
    assert payload["data"][0]["symbol"] == "VNM"
    assert payload["meta"]["last_data_date"].startswith("2026-03-14T15:00:00")


@pytest.mark.asyncio
async def test_screener_smoke_without_trailing_slash_returns_data(client, monkeypatch):
    async def fake_screener_fetch(_params):
        return [
            ScreenerData(
                symbol="VNM",
                organ_name="Vinamilk",
                exchange="HOSE",
                industry_name="Food",
                price=75000,
                price_unit="VND",
                market_cap=150000000000,
            )
        ]

    monkeypatch.setattr(
        "vnibb.api.v1.screener.VnstockScreenerFetcher.fetch",
        fake_screener_fetch,
    )

    response = await client.get("/api/v1/screener?limit=1&use_cache=false")
    assert response.status_code == 200
    payload = response.json()
    assert len(payload["data"]) == 1
    assert payload["data"][0]["symbol"] == "VNM"


@pytest.mark.asyncio
async def test_comparison_path_alias_returns_data(client, monkeypatch):
    async def fake_get_comparison_data(symbol_list, period):
        assert symbol_list == ["VNM", "FPT", "VCB"]
        assert period == "FY"
        return [
            StockComparison(
                symbol="VNM",
                company_name="Vinamilk",
                metrics={"pe_ratio": 12.3},
            )
        ]

    monkeypatch.setattr(
        "vnibb.api.v1.comparison.get_comparison_data",
        fake_get_comparison_data,
    )

    response = await client.get("/api/v1/comparison/VNM,FPT,VCB?period=FY")
    assert response.status_code == 200
    payload = response.json()
    assert payload["period"] == "FY"
    assert payload["stocks"][0]["symbol"] == "VNM"


@pytest.mark.asyncio
async def test_profile_smoke_returns_data(client, monkeypatch):
    async def fake_profile_fetch(_params):
        return [
            EquityProfileData(
                symbol="VNM",
                company_name="Vinamilk",
                short_name="VNM",
                exchange="HOSE",
                industry="Food",
            )
        ]

    monkeypatch.setattr(
        "vnibb.api.v1.equity.VnstockEquityProfileFetcher.fetch",
        fake_profile_fetch,
    )

    response = await client.get("/api/v1/equity/VNM/profile?refresh=true")
    assert response.status_code == 200
    payload = response.json()
    assert payload["data"]["symbol"] == "VNM"
    assert payload["data"]["exchange"] == "HOSE"


@pytest.mark.asyncio
async def test_profile_refresh_timeout_reports_explicit_unavailable(client, monkeypatch):
    provider = AsyncMock(side_effect=TimeoutError())
    monkeypatch.setattr("vnibb.api.v1.equity.VnstockEquityProfileFetcher.fetch", provider)

    response = await client.get("/api/v1/equity/VCI/profile?refresh=true")

    assert response.status_code == 200
    assert response.json() == {
        "data": None, "meta": None, "error": "Profile unavailable: deadline exceeded",
    }
    provider.assert_awaited_once()


@pytest.mark.asyncio
async def test_profile_cache_backfills_sector_without_guessing_share_or_cap_scale(client, test_db):
    test_db.add(
        Stock(
            id=1,
            symbol="VCI",
            company_name="Vietcap",
            exchange="HOSE",
            industry="Chung khoan",
            listing_date=date(2017, 7, 7),
        )
    )
    test_db.add(
        Company(
            symbol="VCI",
            company_name="Vietcap",
            exchange="HOSE",
            industry="Chung khoan",
            sector=None,
            outstanding_shares=850.1,
            listed_shares=850.1,
            updated_at=datetime(2026, 3, 14, 9, 30, 0),
        )
    )
    test_db.add(
        StockPrice(
            id=1,
            stock_id=1,
            symbol="VCI",
            time=date(2026, 3, 14),
            open=36.0,
            high=36.8,
            low=35.7,
            close=36.5,
            volume=1_050_000,
            interval="1D",
            source="KBS",
        )
    )
    await test_db.commit()

    response = await client.get("/api/v1/equity/VCI/profile")

    assert response.status_code == 200
    payload = response.json()
    # #207: the cached row carries no sector-level field, so the profile reports
    # the sector as unavailable instead of restating the industry as one.
    assert payload["data"]["sector"] is None
    assert payload["data"]["outstanding_shares"] == pytest.approx(850.1)
    assert payload["data"]["listed_shares"] == pytest.approx(850.1)
    assert payload["data"]["market_cap"] is None
    assert payload["data"]["market_cap_provenance"]["status"] == "unavailable"
    assert payload["data"]["market_cap_provenance"]["observations"][0]["shares"] == 850.1
    assert payload["meta"]["last_data_date"].startswith("2026-03-14T09:30:00")


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback_model", [Dividend, CompanyEvent])
async def test_dividends_serve_qualified_retained_rows_not_unverified_event_values(client, test_db, fallback_model):
    if fallback_model is Dividend:
        fallback_row = Dividend(
            id=1,
            symbol="VNM",
            exercise_date=date(2025, 9, 15),
            cash_year=2025,
            dividend_value=4300.0,
            dividend_rate=43.0,
            issue_method="cash",
            record_date=date(2025, 9, 16),
            payment_date=date(2025, 10, 5),
        )
    else:
        fallback_row = CompanyEvent(
            id=1,
            symbol="VNM",
            event_type="dividend",
            ex_date=date(2025, 9, 15),
            record_date=date(2025, 9, 16),
            payment_date=date(2025, 10, 5),
            value=4300.0,
            raw_data={"dividend_ratio": 43.0, "fiscal_year": 2025},
        )
    test_db.add(fallback_row)
    await test_db.commit()

    # Both branches are retained reads; no provider or price fixture is needed.

    response = await client.get("/api/v1/equity/VNM/dividends?limit=5")

    assert response.status_code == 200
    payload = response.json()
    assert payload["meta"]["last_data_date"] is None
    coverage = payload["meta"]["coverage"]
    if fallback_model is Dividend:
        row, = payload["data"]
        assert row["cash_dividend"] == 4300.0
        assert row["dividend_ratio"] == 43.0  # percent of par, not yield
        assert row["type"] == "cash" and row["fiscal_year"] == 2025
        assert row["annual_dps"] is None and row["dividend_yield"] is None
        assert coverage["latest_covered_date"] == "2025-10-05"
    else:
        assert payload["data"] == []
        assert coverage["status"] == "unavailable"
        assert coverage["discrepancies"][0]["code"] == "unverified_event"
    assert payload["error"] is None


@pytest.mark.asyncio
async def test_dividends_endpoint_propagates_store_cancellation(test_db, monkeypatch):
    from vnibb.api.v1 import equity

    read_rows = AsyncMock(side_effect=asyncio.CancelledError())
    monkeypatch.setattr(test_db, "scalars", read_rows)

    with pytest.raises(asyncio.CancelledError):
        await equity.get_dividends(symbol="VNM", limit=5, db=test_db)

    read_rows.assert_awaited_once()
    assert not test_db.in_transaction()


@pytest.mark.asyncio
async def test_quote_smoke_returns_data(client, monkeypatch, quote_database):
    async def fake_quote_fetch(*, symbol: str, source: str):
        quote = StockQuoteData(
            symbol=symbol,
            price=75000,
            price_unit="VND",
            open=74000,
            high=76000,
            low=73500,
            change=1000,
            change_pct=1.35,
            volume=1000000,
            updated_at=datetime.utcnow(),
        )
        return quote, {"source": source}

    monkeypatch.setattr(
        "vnibb.api.v1.equity.VnstockStockQuoteFetcher.fetch",
        fake_quote_fetch,
    )

    response = await client.get("/api/v1/equity/VNM/quote?refresh=true")
    assert response.status_code == 200
    payload = response.json()
    assert payload["data"]["symbol"] == "VNM"
    assert payload["data"]["price"] == 75000
    assert payload["data"]["price_unit"] == "VND"
    assert response.headers["X-API-Version"]
    assert response.headers["X-Data-Source"] == "postgres"


@pytest.mark.asyncio
async def test_quote_prefers_fresher_screener_snapshot_when_price_history_is_stale(
    client, test_db, quote_database,
):
    test_db.add(Stock(id=1, symbol="FPT", exchange="HOSE", company_name="FPT"))
    test_db.add_all(
        [
            StockPrice(
                id=1,
                stock_id=1,
                symbol="FPT",
                time=date(2026, 2, 27),
                open=91.0,
                high=93.5,
                low=90.3,
                close=92.9,
                volume=1_200_000,
                interval="1D",
                source="KBS",
            ),
            StockPrice(
                id=2,
                stock_id=1,
                symbol="FPT",
                time=date(2026, 2, 26),
                open=90.0,
                high=92.2,
                low=89.9,
                close=90.5,
                volume=1_100_000,
                interval="1D",
                source="KBS",
            ),
            ScreenerSnapshot(
                id=1,
                symbol="FPT",
                snapshot_date=date(2026, 3, 14),
                price=77.0,
                volume=9_026_000,
                source="vnstock",
                extended_metrics={"updated_at": "2026-03-14T13:18:00", "price_unit": "THOUSAND_VND"},
            ),
        ]
    )
    await test_db.commit()

    response = await client.get("/api/v1/equity/FPT/quote")
    assert response.status_code == 200
    payload = response.json()
    assert payload["data"]["symbol"] == "FPT"
    assert payload["data"]["price"] == 77_000.0
    assert payload["data"]["price_unit"] == "VND"
    assert payload["data"]["high"] is None
    assert payload["data"]["low"] is None
    assert payload["data"]["volume"] == 9026000
    assert payload["data"]["updated_at"].startswith("2026-03-14T13:18:00")


@pytest.mark.parametrize(
    "snapshot_day,latest_day,previous_day,latest_unit",
    [(7, 6, 5, "vnstock_vnd:KBS"), (7, 5, 2, "vnstock_vnd:KBS"),
     (7, 6, 5, "unknown"), (5, 2, 1, "vnstock_vnd:KBS")],
)
def test_snapshot_daily_change_uses_its_prior_session(
    snapshot_day, latest_day, previous_day, latest_unit
):
    from vnibb.api.v1 import equity

    snapshot = SimpleNamespace(
        symbol="FPT", snapshot_date=date(2026, 10, snapshot_day), price=110,
        volume=1000, source="vnstock_vnd:KBS",
        extended_metrics={"price_unit": "VND", "change_pct": 10},
    )
    latest = SimpleNamespace(
        symbol="FPT", time=date(2026, 10, latest_day), close=100, source=latest_unit
    )
    previous = SimpleNamespace(
        symbol="FPT", time=date(2026, 10, previous_day), close=90, source="vnstock_vnd:KBS"
    )

    quote = equity._build_quote_from_screener_snapshot(snapshot, latest, previous)

    assert quote.price == 110
    assert quote.prev_close == pytest.approx(100)
    assert quote.change == pytest.approx(10)
    assert quote.change_pct == 10


@pytest.mark.asyncio
async def test_quote_prev_close_sourced_from_settled_price_after_hours(client, test_db, quote_database):
    """RC-3: PREV CLOSE must be populated from the prior settled close even when the
    snapshot carries no live change_pct (after-market-hours), instead of being null."""
    test_db.add(Stock(id=2, symbol="VCI", exchange="HOSE", company_name="VCI"))
    test_db.add_all(
        [
            StockPrice(
                id=11,
                stock_id=2,
                symbol="VCI",
                time=date(2026, 3, 14),
                open=24.5,
                high=24.8,
                low=24.2,
                close=24.5,
                volume=5_000_000,
                interval="1D",
                source="KBS",
            ),
            StockPrice(
                id=12,
                stock_id=2,
                symbol="VCI",
                time=date(2026, 3, 13),
                open=24.7,
                high=24.9,
                low=24.6,
                close=24.7,
                volume=4_800_000,
                interval="1D",
                source="KBS",
            ),
            # Snapshot is same-day-fresh but has no live change metric (after close).
            ScreenerSnapshot(
                id=2,
                symbol="VCI",
                snapshot_date=date(2026, 3, 14),
                price=24.5,
                volume=5_000_000,
                source="vnstock_ratio",
                extended_metrics={"updated_at": "2026-03-14T15:30:00", "price_unit": "THOUSAND_VND"},
            ),
        ]
    )
    await test_db.commit()

    response = await client.get("/api/v1/equity/VCI/quote")
    assert response.status_code == 200
    payload = response.json()
    assert payload["data"]["symbol"] == "VCI"
    # PREV CLOSE must come from the prior settled close in canonical VND.
    assert payload["data"]["prevClose"] == 24_700
    assert payload["data"]["price_unit"] == "VND"


@pytest.mark.asyncio
async def test_trading_stats_backfills_52_week_range_from_price_history(
    client, test_db, monkeypatch
):
    test_db.add(Stock(id=10, symbol="VCI", exchange="HOSE", company_name="VCI"))
    test_db.add_all(
        [
            StockPrice(
                id=10,
                stock_id=10,
                symbol="VCI",
                time=date(2026, 3, 3),
                open=24.0,
                high=28.5,
                low=23.8,
                close=27.9,
                volume=1_000_000,
                interval="1D",
                source="KBS",
            ),
            StockPrice(
                id=11,
                stock_id=10,
                symbol="VCI",
                time=date(2026, 3, 4),
                open=27.9,
                high=31.25,
                low=27.1,
                close=30.7,
                volume=1_200_000,
                interval="1D",
                source="KBS",
            ),
            StockPrice(
                id=12,
                stock_id=10,
                symbol="VCI",
                time=date(2026, 3, 5),
                open=30.7,
                high=30.9,
                low=22.45,
                close=26.7,
                volume=1_400_000,
                interval="1D",
                source="KBS",
            ),
        ]
    )
    await test_db.commit()

    async def fake_trading_stats_fetch(symbol: str):
        return TradingStatsData(symbol=symbol)

    monkeypatch.setattr(
        "vnibb.api.v1.equity.VnstockTradingStatsFetcher.fetch",
        fake_trading_stats_fetch,
    )

    response = await client.get("/api/v1/equity/VCI/trading-stats")
    assert response.status_code == 200
    payload = response.json()
    assert payload["data"]["high52w"] == pytest.approx(31_250)
    assert payload["data"]["low52w"] == pytest.approx(22_450)


@pytest.mark.asyncio
async def test_ratios_smoke_returns_data(client, monkeypatch):
    async def fake_ratio_fetch(_params):
        return [
            FinancialRatioData(
                symbol="AAA",
                period="2024-Q1",
                pe=15.2,
                pb=2.7,
                roe=18.4,
            )
        ]

    monkeypatch.setattr(
        "vnibb.api.v1.equity.VnstockFinancialRatiosFetcher.fetch",
        fake_ratio_fetch,
    )

    response = await client.get("/api/v1/equity/AAA/ratios?period=quarter")
    assert response.status_code == 200
    payload = response.json()
    assert payload.get("error") is None, payload
    assert payload["meta"]["count"] == 1
    assert payload["data"][0]["period"] == "Q1-2024"
    assert payload["data"][0]["pe"] == 15.2


@pytest.mark.asyncio
async def test_historical_smoke_returns_data(client, monkeypatch):
    async def fake_historical_fetch(_params):
        return [
            EquityHistoricalData(
                symbol="VNM",
                time=date(2025, 1, 1),
                open=73000,
                high=74000,
                low=72500,
                close=73500,
                price_unit="VND",
                volume=1250000,
            )
        ]

    monkeypatch.setattr(
        "vnibb.api.v1.equity.VnstockEquityHistoricalFetcher.fetch",
        fake_historical_fetch,
    )

    response = await client.get(
        "/api/v1/equity/historical?symbol=VNM&start_date=2025-01-01&end_date=2025-01-10"
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["meta"]["count"] == 1
    assert payload["data"][0]["symbol"] == "VNM"
    assert payload["data"][0]["close"] == 73_500
    assert payload["data"][0]["price_unit"] == "VND"


@pytest.mark.asyncio
async def test_income_statement_smoke_returns_data(client, monkeypatch):
    async def fake_get_financials_with_ttm(
        *, symbol: str, statement_type: str, period: str, limit: int
    ):
        return [
            FinancialStatementData(
                symbol=symbol,
                period="2024",
                statement_type=statement_type,
                revenue=1000,
                cost_of_revenue=600,
                pre_tax_profit=300,
                profit_before_tax=300,
                tax_expense=50,
                net_income=250,
                source="vnstock",
                currency="VND",
                value_unit="VND",
                consolidation_basis="consolidated",
                flow_basis="annual",
                unit_metadata={
                    field: {"source_unit": "VND", "value_unit": "VND"}
                    for field in (
                        "revenue", "cost_of_revenue", "pre_tax_profit",
                        "profit_before_tax", "tax_expense", "net_income",
                    )
                },
            )
        ][:limit]

    monkeypatch.setattr(
        "vnibb.api.v1.equity.get_financials_with_ttm",
        fake_get_financials_with_ttm,
    )

    response = await client.get("/api/v1/equity/VNM/income-statement?period=year&limit=1")
    assert response.status_code == 200
    payload = response.json()
    assert payload["meta"]["count"] == 1
    assert payload["data"][0]["revenue"] == 1000
    assert payload["data"][0]["cost_of_revenue"] == 600
    assert payload["data"][0]["pre_tax_profit"] == 300
    assert payload["data"][0]["profit_before_tax"] == 300


@pytest.mark.asyncio
async def test_income_statement_withholds_unsourced_eps_from_ratio_db(client, test_db, monkeypatch):
    test_db.add(
        FinancialRatio(
            id=1,
            symbol="VNM",
            period="2024",
            period_type="year",
            fiscal_year=2024,
            fiscal_quarter=None,
            eps=4200.0,
            source="vnstock",
        )
    )
    await test_db.commit()

    async def fake_get_financials_with_ttm(
        *, symbol: str, statement_type: str, period: str, limit: int
    ):
        return [
            FinancialStatementData(
                symbol=symbol,
                period="2024",
                statement_type=statement_type,
                revenue=1000,
                eps=None,
            )
        ][:limit]

    monkeypatch.setattr(
        "vnibb.api.v1.equity.get_financials_with_ttm",
        fake_get_financials_with_ttm,
    )

    response = await client.get("/api/v1/equity/VNM/income-statement?period=year&limit=1")
    assert response.status_code == 200
    payload = response.json()
    assert payload["meta"]["count"] == 1
    assert payload["data"][0]["eps"] is None


def _iq_eps_ratio(year, *, value=4200, consolidation="consolidated", unit="VND/share"):
    raw = {
        "symbol": "VCI", "dataset": "finance.ratio", "datasetVariant": "finance.ratio.year",
        "source": "vietcap", "comTypeCode": "CT", "recordKey": f"VCI:finance.ratio.year:{year}",
        "raw": {"year": year, "quarter": 5, "ratioType": "RATIO_YEAR",
                "reported_eps": value, "consolidationBasis": consolidation},
        "descriptors": [{"field": "reported_eps", "parent": None,
                         "fullTitleEn": "EPS basic (VND)", "unit": unit}],
        "descriptorEvidence": {"symbol": "VCI", "section": "RATIO", "comTypeCode": "CT",
            "source": "vietcap", "endpoint": "/v1/company/VCI/financial-statement/metrics",
            "receivedAt": "2026-10-13T01:00:00Z"},
    }
    return FinancialRatio(id=year, symbol="VCI", period=str(year), period_type="year", fiscal_year=year,
                          eps=value, source="vietcap", raw_data=raw)


@pytest.mark.asyncio
async def test_income_statement_vci_does_not_admit_ratio_eps_without_statement_basis(client, test_db, monkeypatch):
    test_db.add_all([_iq_eps_ratio(year) for year in range(2022, 2026)])
    await test_db.commit()

    async def statements(**kwargs):
        return [FinancialStatementData(symbol="VCI", period=str(year), fiscal_year=year,
                    statement_type="income", source="VCI") for year in range(2022, 2026)]

    monkeypatch.setattr("vnibb.api.v1.equity.get_financials_with_ttm", statements)
    monkeypatch.setattr("vnibb.api.v1.equity._load_financial_statement_fallback", AsyncMock(return_value=[]))
    monkeypatch.setattr("vnibb.api.v1.equity._cross_fill_income_statement_rows",
                        AsyncMock(side_effect=lambda **kwargs: kwargs["rows"]))
    response = await client.get("/api/v1/equity/VCI/income-statement?period=year&limit=4")
    assert response.status_code == 200
    assert [row["period"] for row in response.json()["data"]] == ["2022", "2023", "2024", "2025"]
    assert all(row["eps"] is None for row in response.json()["data"])


@pytest.mark.asyncio
@pytest.mark.parametrize("change, expected", [
    ("valid", 4200), ("zero", 0), ("bad_unit", None), ("bad_basis", None),
    ("bad_period", None), ("bad_value", None), ("rejected", None),
])
async def test_ratio_eps_fill_requires_matching_sourced_basis(test_db, change, expected):
    from vnibb.api.v1.equity import _enrich_income_eps_from_ratios

    ratio = _iq_eps_ratio(2025, value=0 if change == "zero" else 4200,
                          unit="USD/share" if change == "bad_unit" else "VND/share",
                          consolidation="separate" if change == "bad_basis" else "consolidated")
    if change == "bad_period":
        ratio.raw_data["raw"]["year"] = 2024
    if change == "bad_value":
        ratio.eps = 4300
    test_db.add(ratio)
    await test_db.commit()
    row = FinancialStatementData(symbol="VCI", period="2025", fiscal_year=2025,
        statement_type="income", source="VCI", currency="VND", value_unit="VND",
        consolidation_basis="consolidated", flow_basis="annual",
        unit_metadata={"eps": {"unavailable_reason": "unit_unverified"}} if change == "rejected" else {})
    result = await _enrich_income_eps_from_ratios("VCI", "year", [row], test_db)
    assert result[0].eps == expected
    if expected is not None:
        evidence = result[0].unit_metadata["eps"]
        assert evidence["unit"] == "VND/share"
        assert evidence["source"] == "vietcap"
        assert evidence["recordKey"] == "VCI:finance.ratio.year:2025"
        assert evidence["descriptors"][0]["field"] == "reported_eps"


@pytest.mark.asyncio
async def test_quarter_eps_never_falls_back_to_a_different_quarter(test_db):
    from vnibb.api.v1.equity import _enrich_income_eps_from_ratios

    ratio = _iq_eps_ratio(2025)
    ratio.period = "Q1-2025"
    ratio.period_type = "quarter"
    ratio.fiscal_quarter = 1
    ratio.raw_data["datasetVariant"] = "finance.ratio.quarter"
    ratio.raw_data["raw"].update({"quarter": 1, "ratioType": None, "quarterBasis": "single_quarter"})
    test_db.add(ratio)
    await test_db.commit()
    rows = [FinancialStatementData(symbol="VCI", period=period, fiscal_year=2025,
        fiscal_quarter=quarter, statement_type="income", source="VCI", currency="VND", value_unit="VND",
        consolidation_basis="consolidated", flow_basis="single_quarter") for period, quarter in (
            ("Q1-2025", None), ("Q1-2025", 1), ("Q1-2025", 2), ("Q2-2025", 2),
        )]
    result = await _enrich_income_eps_from_ratios("VCI", "quarter", rows, test_db)
    assert [row.eps for row in result] == [4200, 4200, None, None]


@pytest.mark.asyncio
async def test_income_statement_withholds_unsourced_statement_eps(client, monkeypatch):
    async def statements(**kwargs):
        return [FinancialStatementData(symbol="VCI", period="2025", fiscal_year=2025,
            statement_type="income", source="VCI", eps=4200, eps_diluted=4000)]

    monkeypatch.setattr("vnibb.api.v1.equity.get_financials_with_ttm", statements)
    monkeypatch.setattr("vnibb.api.v1.equity._load_financial_statement_fallback", AsyncMock(return_value=[]))
    monkeypatch.setattr("vnibb.api.v1.equity._cross_fill_income_statement_rows",
                        AsyncMock(side_effect=lambda **kwargs: kwargs["rows"]))
    response = await client.get("/api/v1/equity/VCI/income-statement?period=FY&limit=1")
    assert response.status_code == 200
    row = response.json()["data"][0]
    assert row["eps"] is None and row["eps_diluted"] is None
    assert row["unit_metadata"]["eps"]["unavailable_reason"] == "unverified_statement_currency_or_unit"


@pytest.mark.asyncio
async def test_income_statement_preserves_certified_statement_eps(client, monkeypatch):
    async def statements(**kwargs):
        return [FinancialStatementData(symbol="VNM", period="2025", fiscal_year=2025,
            statement_type="income", source="VCI", currency="VND", value_unit="VND",
            consolidation_basis="consolidated", flow_basis="annual", eps=0,
            unit_metadata={"eps": {"source_unit": "VND/share", "value_unit": "VND/share"}})]

    monkeypatch.setattr("vnibb.api.v1.equity.get_financials_with_ttm", statements)
    monkeypatch.setattr("vnibb.api.v1.equity._load_financial_statement_fallback", AsyncMock(return_value=[]))
    monkeypatch.setattr("vnibb.api.v1.equity._cross_fill_income_statement_rows",
                        AsyncMock(side_effect=lambda **kwargs: kwargs["rows"]))
    response = await client.get("/api/v1/equity/VNM/income-statement?period=FY&limit=1")
    assert response.status_code == 200
    assert response.json()["data"][0]["eps"] == 0
    assert response.json()["data"][0]["unit_metadata"]["eps"]["source_unit"] == "VND/share"


@pytest.mark.asyncio
async def test_income_statement_falls_back_to_db_on_timeout(client, test_db, monkeypatch):
    test_db.add(
        IncomeStatement(
            id=1,
            symbol="VNM",
            period="2024",
            period_type="year",
            fiscal_year=2024,
            fiscal_quarter=None,
            revenue=1500,
            net_income=320,
            source="vnstock",
            updated_at=datetime(2026, 3, 12, 8, 15, 0),
            raw_data={"_financial_lineage": {"value_unit": "VND", "canonical_data": {
                "symbol": "VNM", "period": "2024", "fiscal_year": 2024, "statement_type": "income", "source": "fixture",
                "currency": "VND", "value_unit": "VND", "consolidation_basis": "Consolidated", "flow_basis": "annual",
                "unit_metadata": {field: {"unit": "VND", "source_unit": "VND"} for field in ("revenue", "net_income")},
                "revenue": 1500, "net_income": 320}}},
        )
    )
    await test_db.commit()

    async def fake_get_financials_with_ttm(
        *, symbol: str, statement_type: str, period: str, limit: int
    ):
        raise TimeoutError("provider timed out")

    monkeypatch.setattr(
        "vnibb.api.v1.equity.get_financials_with_ttm",
        fake_get_financials_with_ttm,
    )

    response = await client.get("/api/v1/equity/VNM/income-statement?period=year&limit=1")
    assert response.status_code == 200
    payload = response.json()
    assert payload["meta"]["count"] == 1
    assert payload["meta"]["last_data_date"].startswith("2026-03-12T08:15:00")
    assert payload["data"][0]["revenue"] == 1500
    assert payload["data"][0]["net_income"] == 320


@pytest.mark.asyncio
async def test_income_statement_withholds_enriched_sga_without_admitted_units(
    client, test_db, monkeypatch
):
    """#206: SG&A filled after admission must not reach the REST payload.

    Production FPT/VNM/HPG FY2025 rows published `selling_general_admin` with
    `currency=null`, `value_unit=null` and `legacy_unit_basis_unconfirmed`.
    The value only exists after `_enrich_financial_statement_rows` adds it, so
    the endpoint's own returned rows - not the admission helper - are the
    contract under test. Delete the final `admit_statement_rows` in
    `get_income_statement` and this test fails with the production number.
    """
    test_db.add(
        IncomeStatement(
            id=2,
            symbol="FPT",
            period="2025",
            period_type="year",
            fiscal_year=2025,
            fiscal_quarter=None,
            revenue=None,
            net_income=None,
            source="vnstock",
            updated_at=datetime(2026, 5, 20, 15, 48, 45),
            # No canonical lineage: the row admits nothing, so SG&A only
            # appears from the post-admission enrichment pass.
            raw_data={"selling_expenses": -14899986038258.0},
        )
    )
    await test_db.commit()

    async def no_provider_rows(*, symbol: str, statement_type: str, period: str, limit: int):
        return []

    monkeypatch.setattr(
        "vnibb.api.v1.equity.get_financials_with_ttm", no_provider_rows
    )

    response = await client.get("/api/v1/equity/FPT/income-statement?period=FY&limit=5")
    assert response.status_code == 200
    payload = response.json()
    row = payload["data"][0]

    assert row["selling_general_admin"] is None
    assert row["unit_metadata"]["selling_general_admin"]["unavailable_reason"]

@pytest.mark.asyncio
async def test_income_statement_does_not_republish_basis_rejected_operating_expenses(
    client, test_db, monkeypatch
):
    """#206: a rejected currency/unit basis must also hold for enriched metrics."""
    # Legacy row: no lineage, so the whole row's basis is unconfirmed. SG&A is
    # absent from the table, so it can only arrive through raw enrichment under a
    # basis this row never certified.
    test_db.add(
        IncomeStatement(
            id=300, symbol="FPT", period="2025", period_type="year", fiscal_year=2025,
            revenue=1000.0, net_income=150.0, source="vnstock",
            raw_data={"chi_phi_ban_hang": -90.0, "chi_phi_quan_ly_dn": -60.0},
        )
    )
    await test_db.commit()

    async def no_provider_rows(**kwargs):
        return []

    monkeypatch.setattr("vnibb.api.v1.equity.get_financials_with_ttm", no_provider_rows)
    monkeypatch.setattr("vnibb.api.v1.equity._cross_fill_income_statement_rows",
                        AsyncMock(side_effect=lambda **kwargs: kwargs["rows"]))
    response = await client.get("/api/v1/equity/FPT/income-statement?period=FY&limit=1")

    assert response.status_code == 200
    row = response.json()["data"][0]
    assert row["currency"] is None and row["value_unit"] is None
    assert row["selling_general_admin"] is None
    assert row["research_development"] is None and row["ebitda"] is None
    # Main moved the row-level `basis` marker to a per-metric reason that keeps
    # each key; the basis refusal is the same, it is just stated per metric.
    assert row["unit_metadata"]["selling_general_admin"]["unavailable_reason"] == (
        "unverified_statement_currency_or_unit"
    )


@pytest.mark.asyncio
async def test_income_statement_withholds_initially_null_sga_filled_from_raw_lineage(
    client, monkeypatch
):
    """#206: a metric absent at admission must not regrow from a raw lookup.

    The row's currency and unit are certified, but SG&A itself carries no unit
    evidence, so the value enrichment spells out from `selling_expenses` stays
    withheld instead of publishing an uncertified number.
    """
    async def statements(**_kwargs):
        return [FinancialStatementData(
            symbol="FPT", period="2025", fiscal_year=2025,
            statement_type="income",
            source="vnstock", currency="VND", value_unit="VND",
            consolidation_basis="consolidated", flow_basis="annual",
            revenue=1_000.0, selling_general_admin=None,
            raw_data={"selling_expenses": -90.0},
            unit_metadata={"revenue": {"unit": "VND", "source_unit": "VND"}},
        )]

    monkeypatch.setattr("vnibb.api.v1.equity.get_financials_with_ttm", statements)
    monkeypatch.setattr(
        "vnibb.api.v1.equity._load_financial_statement_fallback",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        "vnibb.api.v1.equity._cross_fill_income_statement_rows",
        AsyncMock(side_effect=lambda **kwargs: kwargs["rows"]),
    )

    response = await client.get("/api/v1/equity/FPT/income-statement?period=FY&limit=1")

    row = response.json()["data"][0]
    assert row["revenue"] == 1_000.0
    assert row["selling_general_admin"] is None
    assert row["unit_metadata"]["selling_general_admin"]["unavailable_reason"] == "unverified_monetary_unit"

@pytest.mark.asyncio
async def test_income_statement_does_not_crossfill_rejected_cashflow_depreciation(
    client, test_db, monkeypatch
):
    unit = {"unit": "VND", "source_unit": "VND"}
    common = {
        "symbol": "FPT", "period": "2025", "fiscal_year": 2025,
        "source": "VCI", "currency": "VND", "value_unit": "VND",
        "consolidation_basis": "consolidated", "flow_basis": "annual",
    }
    income = FinancialStatementData(
        **common, statement_type="income", operating_income=100,
        unit_metadata={"operating_income": unit},
    )
    cashflow = FinancialStatementData(
        **common, statement_type="cashflow", depreciation=10,
        unit_metadata={"depreciation": {**unit, "unavailable_reason": "conflicting_metric_rows"}},
    )
    test_db.add(CashFlow(
        id=701, symbol="FPT", period="2025", period_type="year", fiscal_year=2025,
        source="VCI", depreciation=10,
        raw_data={"_financial_lineage": {"canonical_data": cashflow.model_dump(mode="json")}},
    ))
    await test_db.commit()

    async def statements(**_kwargs):
        return [income]

    monkeypatch.setattr("vnibb.api.v1.equity.get_financials_with_ttm", statements)
    response = await client.get("/api/v1/equity/FPT/income-statement?period=FY&limit=1")

    assert response.status_code == 200
    row = response.json()["data"][0]
    assert row["operating_income"] == 100
    assert row["depreciation"] is None
    assert row["ebitda"] is None



@pytest.mark.asyncio
async def test_shareholders_falls_back_to_db_on_timeout_with_unverified_ownership(client, test_db, monkeypatch):
    test_db.add(
        Company(
            id=1,
            symbol="VNM",
            company_name="Vinamilk",
            exchange="HOSE",
        )
    )
    test_db.add(
        Shareholder(
            id=1,
            company_id=1,
            symbol="VNM",
            name="SCIC",
            shareholder_type="State",
            shares_held=725_000_000,
            ownership_pct=36.0,
            as_of_date=date(2026, 3, 14),
        )
    )
    await test_db.commit()

    async def fake_shareholders_fetch(_params):
        raise TimeoutError("provider timed out")

    monkeypatch.setattr(
        "vnibb.api.v1.equity.VnstockShareholdersFetcher.fetch",
        fake_shareholders_fetch,
    )

    response = await client.get("/api/v1/equity/VNM/shareholders")
    assert response.status_code == 200
    payload = response.json()
    assert payload["meta"]["count"] == 1
    assert payload["data"][0]["shareholder_name"] == "SCIC"
    assert payload["data"][0]["shares_owned"] == 725_000_000
    assert payload["data"][0]["ownership_pct"] is None
    assert payload["data"][0]["ownership_unit_status"] == "unverified"
    assert payload["data"][0]["raw_data"]["ownership_pct"] == 36.0
    assert payload["error"] == "provider timed out"


@pytest.mark.asyncio
async def test_profile_endpoint_preserves_distinct_unscaled_share_counts(
    client, test_db
):
    test_db.add(
        Company(
            symbol="VCI",
            company_name="Vietcap",
            exchange="HOSE",
            industry="Chung khoan",
            sector="Chung khoan",
            outstanding_shares=850.1,
            listed_shares=850.0,
            updated_at=datetime(2026, 3, 18, 8, 0, 0),
        )
    )
    test_db.add(
        Stock(
            symbol="VCI",
            company_name="Vietcap",
            exchange="HOSE",
            industry="Chung khoan",
            sector="Chung khoan",
        )
    )
    await test_db.commit()

    response = await client.get("/api/v1/equity/VCI/profile")
    assert response.status_code == 200
    payload = response.json()
    assert payload["data"]["listed_shares"] == pytest.approx(850.0)
    assert payload["data"]["outstanding_shares"] == pytest.approx(850.1)
    assert payload["data"]["market_cap"] is None


@pytest.mark.asyncio
async def test_profile_never_publishes_legal_form_as_industry_or_sector(client, test_db):
    # #207: "Công ty cổ phần" is a legal form, not a taxonomy value. It reaches
    # the profile through stored Stock/Company columns, so both the cache path
    # and the DB fallback must treat it as unavailable instead of publishing it.
    test_db.add(
        Stock(
            symbol="FPT",
            company_name="Công ty Cổ phần FPT",
            exchange="HOSE",
            industry="Công ty cổ phần",
            sector="Công ty cổ phần",
        )
    )
    test_db.add(
        Company(
            symbol="FPT",
            company_name="Công ty Cổ phần FPT",
            exchange="HOSE",
            industry="Công ty cổ phần",
            sector="Công ty cổ phần",
            updated_at=datetime(2026, 11, 2, 7, 14, 56),
        )
    )
    await test_db.commit()

    cached = await client.get("/api/v1/equity/FPT/profile")
    assert cached.status_code == 200
    assert cached.json()["data"]["industry"] is None
    assert cached.json()["data"]["sector"] is None

    await test_db.delete(await test_db.get(Company, 1))
    await test_db.commit()

    fallback = await client.get("/api/v1/equity/FPT/profile")
    assert fallback.status_code == 200
    assert fallback.json()["data"]["industry"] is None
    assert fallback.json()["data"]["sector"] is None


@pytest.mark.asyncio
async def test_profile_falls_through_a_legal_form_company_row_to_the_stock_taxonomy(
    client, test_db, monkeypatch
):
    # #207 production shape: the `companies` write path stored the legal form
    # for 11 symbols while `stocks` carried the real classification. The profile
    # must skip that row, not publish "unavailable", or the sourced labels the
    # ticket asks for are lost by omission.
    async def no_refresh(*_args, **_kwargs):
        return None

    monkeypatch.setattr("vnibb.api.v1.equity._schedule_refresh", no_refresh)
    test_db.add(
        Stock(
            symbol="FPT",
            company_name="Công ty Cổ phần FPT",
            exchange="HOSE",
            industry="Phần mềm",
            sector="Công nghệ Thông tin",
        )
    )
    test_db.add(
        Company(
            symbol="FPT",
            company_name="Công ty Cổ phần FPT",
            exchange="HOSE",
            industry="Công ty cổ phần",
            sector="Công ty cổ phần",
            updated_at=datetime(2026, 11, 2, 7, 14, 56),
        )
    )
    await test_db.commit()

    response = await client.get("/api/v1/equity/FPT/profile")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["industry"] == "Phần mềm"
    assert data["sector"] == "Công nghệ Thông tin"


@pytest.mark.asyncio
@pytest.mark.parametrize("cached", [True, False])
async def test_profile_keeps_sector_unavailable_rather_than_restating_industry(
    client, test_db, monkeypatch, cached
):
    # #207: sector and industry are different taxonomy levels. No stored or
    # provider sector-level field is present, and a keyword/symbol grouping is
    # not a sourced classification, so FPT's `Phần mềm` industry yields no sector.
    # The stock-only path schedules a real refresh; keep it offline.
    async def no_refresh(*_args, **_kwargs):
        return None

    monkeypatch.setattr("vnibb.api.v1.equity._schedule_refresh", no_refresh)
    test_db.add(
        Stock(
            symbol="FPT",
            company_name="Công ty Cổ phần FPT",
            exchange="HOSE",
            industry="Phần mềm",
            sector=None,
        )
    )
    if cached:
        test_db.add(
            Company(
                symbol="FPT",
                company_name="Công ty Cổ phần FPT",
                exchange="HOSE",
                industry="Phần mềm",
                sector=None,
                updated_at=datetime(2026, 11, 2, 7, 14, 56),
            )
        )
    await test_db.commit()

    response = await client.get("/api/v1/equity/FPT/profile")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["industry"] == "Phần mềm"
    assert data["sector"] is None


@pytest.mark.asyncio
async def test_refresh_falls_through_a_legal_form_provider_row_to_the_stock_taxonomy(
    client, test_db, monkeypatch
):
    # #207: the `?refresh=true` path is a separate taxonomy chain from the
    # cached Company chain (equity.py:4809-4821 vs 4590-4605). A provider that
    # answers with the legal form must still land on the sourced Stock labels
    # rather than publishing the legal form or dropping to unavailable.
    async def no_schedule(*_args, **_kwargs):
        return None

    monkeypatch.setattr("vnibb.api.v1.equity._schedule_refresh", no_schedule)
    test_db.add(
        Stock(
            symbol="FPT",
            company_name="Công ty Cổ phần FPT",
            exchange="HOSE",
            industry="Phần mềm",
            sector="Công nghệ Thông tin",
        )
    )
    await test_db.commit()
    monkeypatch.setattr(
        "vnibb.api.v1.equity.VnstockEquityProfileFetcher.fetch",
        AsyncMock(return_value=[EquityProfileData(
            symbol="FPT",
            company_name="Công ty Cổ phần FPT",
            industry="Công ty cổ phần",
            sector="Công ty cổ phần",
            exchange="HOSE",
        )]),
    )

    response = await client.get("/api/v1/equity/FPT/profile?refresh=true")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["industry"] == "Phần mềm"
    assert data["sector"] == "Công nghệ Thông tin"


@pytest.mark.asyncio
async def test_historical_endpoint_uses_recent_price_cache(client, monkeypatch):
    async def fake_cache_lookup(*args, **kwargs):
        return SimpleNamespace(hit=False, data=None)

    async def fake_get_json(key):
        if key.endswith(":price:recent:VNM"):
            return [
                {
                    "time": "2026-03-10T00:00:00",
                    "open": 100.0,
                    "high": 101.0,
                    "low": 99.5,
                    "close": 100.8,
                    "volume": 1200,
                    "price_unit": "VND",
                    "price_source": "vnstock_history:VCI",
                },
                {
                    "time": "2026-03-11T00:00:00",
                    "open": 101.0,
                    "high": 102.0,
                    "low": 100.0,
                    "close": 101.5,
                    "volume": 1500,
                    "price_unit": "VND",
                    "price_source": "vnstock_history:VCI",
                },
                {
                    # Unconfirmed unit must be excluded from the consumer payload.
                    "time": "2026-03-10T00:00:00",
                    "open": 500.0,
                    "high": 500.0,
                    "low": 500.0,
                    "close": 500.0,
                    "volume": 100,
                },
            ]
        return None
    monkeypatch.setattr(
        "vnibb.api.v1.equity.CacheManager.get_historical_prices",
        fake_cache_lookup,
    )
    monkeypatch.setattr("vnibb.api.v1.equity.redis_client.get_json", fake_get_json)

    response = await client.get(
        "/api/v1/equity/historical?symbol=VNM&start_date=2026-03-10&end_date=2026-03-11"
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["meta"]["count"] == 2
    assert [row["time"] for row in payload["data"]] == ["2026-03-10", "2026-03-11"]
    assert payload["data"][1]["close"] == 101.5
    assert all(row["price_unit"] == "VND" for row in payload["data"])
    assert 500.0 not in {row["close"] for row in payload["data"]}


@pytest.mark.asyncio
async def test_income_statement_merges_db_values_when_provider_payload_missing(
    client, test_db, monkeypatch
):
    test_db.add(
        IncomeStatement(
            id=101,
            symbol="VCI",
            period="2025",
            period_type="year",
            fiscal_year=2025,
            revenue=1500,
            cost_of_revenue=-600,
            operating_income=500,
            income_before_tax=520,
            income_tax=-100,
            net_income=420,
            source="vnstock",
            raw_data={"_financial_lineage": {"value_unit": "VND", "canonical_data": {
                "symbol": "VCI", "period": "2025", "fiscal_year": 2025, "statement_type": "income", "source": "fixture",
                "currency": "VND", "value_unit": "VND", "consolidation_basis": "Consolidated", "flow_basis": "annual",
                "unit_metadata": {field: {"unit": "VND", "source_unit": "VND"} for field in
                                  ("revenue", "cost_of_revenue", "operating_income", "pre_tax_profit", "tax_expense", "net_income")},
                "revenue": 1500, "cost_of_revenue": -600, "operating_income": 500,
                "pre_tax_profit": 520, "tax_expense": -100, "net_income": 420}}},
        )
    )
    await test_db.commit()

    async def fake_get_financials_with_ttm(
        *, symbol: str, statement_type: str, period: str, limit: int
    ):
        return [
            FinancialStatementData(
                symbol=symbol,
                period="2025",
                statement_type=statement_type,
                fiscal_year=2025,
                source="fixture", currency="VND", value_unit="VND", consolidation_basis="Consolidated", flow_basis="annual",
                unit_metadata={field: {"unit": "VND", "source_unit": "VND"} for field in ("revenue", "net_income")},
                revenue=1500,
                cost_of_revenue=None,
                operating_income=None,
                pre_tax_profit=None,
                tax_expense=None,
                net_income=420,
            )
        ]

    monkeypatch.setattr(
        "vnibb.api.v1.equity.get_financials_with_ttm",
        fake_get_financials_with_ttm,
    )

    response = await client.get("/api/v1/equity/VCI/income-statement?period=year&limit=1")
    assert response.status_code == 200
    payload = response.json()
    row = payload["data"][0]
    assert row["operating_income"] == 500
    assert row["cost_of_revenue"] == -600
    assert row["pre_tax_profit"] == 520
    assert row["tax_expense"] == -100


@pytest.mark.asyncio
async def test_cash_flow_merges_db_values_when_provider_payload_missing(
    client, test_db, monkeypatch
):
    test_db.add(
        CashFlow(
            id=201,
            symbol="VCI",
            period="2025",
            period_type="year",
            fiscal_year=2025,
            operating_cash_flow=-3550,
            capital_expenditure=-238,
            dividends_paid=0,
            depreciation=38,
            investing_cash_flow=-215,
            source="vnstock",
            raw_data={"_financial_lineage": {"value_unit": "VND", "canonical_data": {
                "symbol": "VCI", "period": "2025", "fiscal_year": 2025, "statement_type": "cashflow", "source": "fixture",
                "currency": "VND", "value_unit": "VND", "consolidation_basis": "Consolidated", "flow_basis": "annual",
                "unit_metadata": {field: {"unit": "VND", "source_unit": "VND"} for field in
                                  ("operating_cash_flow", "capex", "dividends_paid", "depreciation", "investing_cash_flow")},
                "operating_cash_flow": -3550, "capex": -238, "dividends_paid": 0, "depreciation": 38, "investing_cash_flow": -215}}},
        )
    )
    await test_db.commit()

    async def fake_get_financials_with_ttm(
        *, symbol: str, statement_type: str, period: str, limit: int
    ):
        return [
            FinancialStatementData(
                symbol=symbol,
                period="2025",
                statement_type=statement_type,
                fiscal_year=2025,
                source="fixture", currency="VND", value_unit="VND", consolidation_basis="Consolidated", flow_basis="annual",
                unit_metadata={"investing_cash_flow": {"unit": "VND", "source_unit": "VND"}},
                operating_cash_flow=None,
                capital_expenditure=None,
                dividends_paid=None,
                depreciation=None,
                investing_cash_flow=-215,
            )
        ]

    monkeypatch.setattr(
        "vnibb.api.v1.equity.get_financials_with_ttm",
        fake_get_financials_with_ttm,
    )

    response = await client.get("/api/v1/equity/VCI/cash-flow?period=year&limit=1")
    assert response.status_code == 200
    payload = response.json()
    row = payload["data"][0]
    assert row["operating_cash_flow"] == -3550
    assert row["capex"] == -238
    assert row["dividends_paid"] == 0
    assert row["depreciation"] == 38


@pytest.mark.asyncio
async def test_equity_peers_endpoint_returns_data(client, monkeypatch):
    class _Peers:
        def model_dump(self, mode: str = "json"):
            return {
                "symbol": "VNM",
                "industry": "Food",
                "count": 2,
                "peers": [
                    {"symbol": "MSN", "name": "Masan", "market_cap": 1_000_000_000},
                    {"symbol": "SAB", "name": "Sabeco", "market_cap": 900_000_000},
                ],
            }

    async def fake_get_peers(symbol: str, limit: int):
        assert symbol == "VNM"
        assert limit == 10
        return _Peers()

    monkeypatch.setattr(
        "vnibb.api.v1.equity.comparison_service.get_peers",
        fake_get_peers,
    )

    response = await client.get("/api/v1/equity/VNM/peers")
    assert response.status_code == 200
    payload = response.json()
    assert payload["symbol"] == "VNM"
    assert payload["count"] == 2
    assert payload["peers"][0]["symbol"] == "MSN"


@pytest.mark.asyncio
async def test_ttm_endpoint_returns_statement_bundle(client, monkeypatch):
    async def fake_get_financials_with_ttm(
        *, symbol: str, statement_type: str, period: str, limit: int
    ):
        assert period == "TTM"
        return [
            FinancialStatementData(
                symbol=symbol,
                period="TTM",
                statement_type=statement_type,
                revenue=1234,
            )
        ]

    monkeypatch.setattr(
        "vnibb.api.v1.equity.get_financials_with_ttm",
        fake_get_financials_with_ttm,
    )

    response = await client.get("/api/v1/equity/VNM/ttm")
    assert response.status_code == 200
    payload = response.json()
    assert payload["data"]["symbol"] == "VNM"
    assert payload["data"]["income"]["period"] == "TTM"
    assert payload["data"]["balance"]["period"] == "TTM"
    assert payload["data"]["cash_flow"]["period"] == "TTM"


@pytest.mark.asyncio
async def test_growth_endpoint_returns_yoy_metrics(client, test_db):
    test_db.add_all(
        [
            IncomeStatement(
                id=1,
                symbol="VNM",
                period="2024",
                period_type="year",
                fiscal_year=2024,
                revenue=1000,
                net_income=200,
                eps=2.0,
                ebitda=300,
                raw_data=annual_lineage("2024", "income", 2024, revenue=1000, net_income=200, eps=2.0, ebitda=300),
            ),
            IncomeStatement(
                id=2,
                symbol="VNM",
                period="2023",
                period_type="year",
                fiscal_year=2023,
                revenue=800,
                net_income=160,
                eps=1.6,
                ebitda=240,
                raw_data=annual_lineage("2023", "income", 2023, revenue=800, net_income=160, eps=1.6, ebitda=240),
            ),
            BalanceSheet(
                id=1,
                symbol="VNM",
                period="2024",
                period_type="year",
                fiscal_year=2024,
                total_assets=5000,
                raw_data=annual_lineage("2024", "balance", 2024, total_assets=5000),
            ),
            BalanceSheet(
                id=2,
                symbol="VNM",
                period="2023",
                period_type="year",
                fiscal_year=2023,
                total_assets=4000,
                raw_data=annual_lineage("2023", "balance", 2023, total_assets=4000),
            ),
        ]
    )
    await test_db.commit()

    response = await client.get("/api/v1/equity/VNM/growth")
    assert response.status_code == 200
    payload = response.json()
    assert payload["data"]["symbol"] == "VNM"
    assert payload["data"]["yoy"]["revenue_growth"] == pytest.approx(25.0)
    assert payload["data"]["yoy"]["eps_growth"] == pytest.approx(25.0)
    assert payload["data"]["yoy"]["asset_growth"] == pytest.approx(25.0)
    assert payload["data"]["growth_convention"] == "absolute_prior_denominator"
    assert payload["data"]["quarter_comparison"] == "same_quarter_previous_year"


@pytest.mark.asyncio
async def test_growth_endpoint_msr_negative_base_keeps_reported_earnings(client, test_db):
    test_db.add_all([
        IncomeStatement(id=91, symbol="MSR", period="2024", period_type="year", fiscal_year=2024,
                        net_income=-1_638_456_685_000,
                        raw_data=annual_lineage("2024", "income", 2024, net_income=-1_638_456_685_000)),
        IncomeStatement(id=92, symbol="MSR", period="2025", period_type="year", fiscal_year=2025,
                        net_income=11_292_963_000,
                        raw_data=annual_lineage("2025", "income", 2025, net_income=11_292_963_000)),
    ])
    await test_db.commit()
    response = await client.get("/api/v1/equity/MSR/growth")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["yoy"]["earnings_growth"] == pytest.approx(100.68924391492229)
    detail = data["comparisons"]["yoy"]["earnings_growth"]
    assert detail["previous"] == -1_638_456_685_000
    assert detail["current"] == 11_292_963_000
    assert detail["negative_base"] is True
    assert detail["transition"] == "loss_to_profit"
    assert detail["basis_status"] == "confirmed"


@pytest.mark.asyncio
async def test_intraday_smoke_returns_data(client, monkeypatch):
    async def fake_intraday_fetch(_params):
        return [
            IntradayTradeData(
                symbol="VNM",
                time="14:30:15",
                price=75800,
                volume=1000,
                match_type="BU",
            )
        ]

    monkeypatch.setattr(
        "vnibb.api.v1.equity.VnstockIntradayFetcher.fetch",
        fake_intraday_fetch,
    )

    response = await client.get("/api/v1/equity/VNM/intraday?limit=1")
    assert response.status_code == 200
    payload = response.json()
    assert payload["meta"]["count"] == 1
    assert payload["data"][0]["match_type"] == "BU"


@pytest.mark.asyncio
async def test_foreign_trading_smoke_returns_data(client, monkeypatch):
    async def fake_foreign_trading_fetch(_params):
        return [
            ForeignTradingData(
                symbol="VNM",
                date="2026-02-13",
                buy_volume=120000,
                sell_volume=80000,
                net_volume=40000,
            )
        ]

    monkeypatch.setattr(
        "vnibb.api.v1.equity.VnstockForeignTradingFetcher.fetch",
        fake_foreign_trading_fetch,
    )

    response = await client.get("/api/v1/equity/VNM/foreign-trading?limit=1")
    assert response.status_code == 200
    payload = response.json()
    assert payload["meta"]["count"] == 1
    assert payload["meta"]["last_data_date"] == "2026-02-13"
    assert payload["data"][0]["net_volume"] == 40000


@pytest.mark.asyncio
async def test_transaction_flow_endpoint_returns_derived_domestic_flow(client, test_db):
    test_db.add(Stock(id=1, symbol="VCI", exchange="HOSE"))
    test_db.add(
        StockPrice(
            id=900,
            stock_id=1,
            symbol="VCI",
            time=date(2026, 3, 20),
            open=35.0,
            high=36.0,
            low=34.8,
            close=35.7,
            volume=1_000_000,
            interval="1D",
            source="vnstock_vnd:KBS",
        )
    )
    test_db.add(
        OrderFlowDaily(
            id=900,
            symbol="VCI",
            trade_date=date(2026, 3, 20),
            coverage={"scope": "full_session", "completed_session": True},
            buy_volume=1_200_000,
            sell_volume=900_000,
            buy_value=42_840_000.0,
            sell_value=32_130_000.0,
            net_volume=300_000,
            net_value=10_710_000.0,
            foreign_net_volume=100_000,
            proprietary_net_volume=50_000,
            big_order_count=3,
            block_trade_count=1,
        )
    )
    test_db.add(
        ForeignTrading(
            id=900,
            symbol="VCI",
            trade_date=date(2026, 3, 20),
            buy_volume=220_000,
            sell_volume=120_000,
            net_volume=100_000,
            net_value=3_570_000.0,
        )
    )
    await test_db.commit()

    response = await client.get("/api/v1/equity/VCI/transaction-flow?days=30")

    assert response.status_code == 200
    payload = response.json()
    assert payload["meta"]["count"] == 1
    assert payload["data"]["symbol"] == "VCI"
    assert payload["data"]["scopes"] == ["total", "domestic", "foreign", "proprietary"]
    row = payload["data"]["data"][0]
    assert row["price"] == 35.7
    assert row["foreign_net_value"] == 3_570_000.0
    assert row["proprietary_net_value"] == pytest.approx(50_000 * 35.7)
    assert row["domestic_net_volume"] == 150_000
    assert row["domestic_net_value"] == pytest.approx(10_710_000.0 - 3_570_000.0 - (50_000 * 35.7))


@pytest.mark.asyncio
async def test_price_depth_smoke_returns_entries(client, monkeypatch):
    async def fake_price_depth_fetch(*, symbol: str, source: str):
        return PriceDepthData(
            symbol=symbol,
            bid_1=OrderLevel(price=75000, volume=12000),
            ask_1=OrderLevel(price=75100, volume=9000),
        )

    monkeypatch.setattr(
        "vnibb.api.v1.equity.VnstockPriceDepthFetcher.fetch",
        fake_price_depth_fetch,
    )

    response = await client.get("/api/v1/equity/VNM/price-depth")
    assert response.status_code == 200
    payload = response.json()
    assert payload["meta"]["count"] == 1
    assert payload["data"]["entries"][0]["bid_vol"] == 12000


@pytest.mark.asyncio
async def test_transaction_flow_derives_missing_net_fields_from_buy_sell(client, test_db):
    test_db.add(
        Stock(
            id=901,
            symbol="FPT",
            exchange="HOSE",
            company_name="FPT Corp",
        )
    )
    test_db.add(
        StockPrice(
            id=901,
            stock_id=901,
            symbol="FPT",
            time=date(2026, 3, 21),
            open=120.0,
            high=121.0,
            low=119.5,
            close=120.5,
            volume=2_000_000,
            interval="1D",
            source="vnstock_vnd:KBS",
        )
    )
    test_db.add(
        OrderFlowDaily(
            id=901,
            symbol="FPT",
            trade_date=date(2026, 3, 21),
            coverage={"scope": "full_session", "completed_session": True},
            buy_volume=1_500_000,
            sell_volume=1_200_000,
            buy_value=180_750_000.0,
            sell_value=144_600_000.0,
            net_volume=None,
            net_value=None,
            foreign_net_volume=None,
            proprietary_net_volume=None,
            big_order_count=4,
            block_trade_count=0,
        )
    )
    test_db.add(
        ForeignTrading(
            id=901,
            symbol="FPT",
            trade_date=date(2026, 3, 21),
            net_volume=50_000,
            net_value=6_025_000.0,
        )
    )
    await test_db.commit()

    response = await client.get("/api/v1/equity/FPT/transaction-flow?days=30")

    assert response.status_code == 200
    row = response.json()["data"]["data"][0]
    assert row["total_net_volume"] == 300_000
    assert row["total_net_value"] == pytest.approx(36_150_000.0)
    assert row["domestic_net_volume"] is None
    assert row["domestic_net_value"] is None


@pytest.mark.asyncio
async def test_transaction_flow_preserves_zero_bucket_inputs_for_domestic_derivation(client, test_db):
    trade_date = date(2026, 3, 22)
    test_db.add_all(
        [
            Stock(id=902, symbol="ZERO", exchange="HOSE"),
            StockPrice(
                id=902,
                stock_id=902,
                symbol="ZERO",
                time=trade_date,
                open=10.0,
                high=10.0,
                low=10.0,
                close=10.0,
                volume=1_000,
                interval="1D",
                source="vnstock_vnd:KBS",
            ),
            OrderFlowDaily(
                id=902,
                symbol="ZERO",
                trade_date=trade_date,
                coverage={"scope": "full_session", "completed_session": True},
                net_volume=100,
                net_value=1_000.0,
                foreign_net_volume=0,
                proprietary_net_volume=0,
            ),
            ForeignTrading(
                id=902,
                symbol="ZERO",
                trade_date=trade_date,
                net_volume=0,
                net_value=0.0,
            ),
        ]
    )
    await test_db.commit()

    response = await client.get("/api/v1/equity/ZERO/transaction-flow?days=30")

    assert response.status_code == 200
    row = response.json()["data"]["data"][0]
    assert row["foreign_net_volume"] == 0
    assert row["proprietary_net_volume"] == 0
    assert row["domestic_net_volume"] == 100
    assert row["domestic_net_value"] == pytest.approx(1_000.0)


@pytest.mark.asyncio
async def test_orderbook_endpoint_uses_cached_payload_before_provider(client, monkeypatch):
    async def fake_get_json(key):
        if key.endswith(":orderbook:latest:VNM"):
            return {
                "symbol": "VNM",
                "snapshot_time": "2026-03-17T14:45:00",
                "entries": [
                    {
                        "level": 1,
                        "price": 75000,
                        "bid_vol": 12000,
                        "ask_vol": 9000,
                    }
                ],
                "total_bid_volume": 12000,
                "total_ask_volume": 9000,
                "last_price": 75050,
            }
        return None

    async def fail_price_depth_fetch(*args, **kwargs):
        raise AssertionError("provider fetch should not run when orderbook cache is warm")

    monkeypatch.setattr("vnibb.api.v1.equity.redis_client.get_json", fake_get_json)
    monkeypatch.setattr(
        "vnibb.api.v1.equity.VnstockPriceDepthFetcher.fetch",
        fail_price_depth_fetch,
    )

    response = await client.get("/api/v1/equity/VNM/orderbook")
    assert response.status_code == 200
    payload = response.json()
    assert payload["meta"]["count"] == 1
    assert payload["meta"]["last_data_date"] is None
    assert payload["meta"]["feed"]["snapshot_at"] == "2026-03-17T14:45:00+00:00"
    assert payload["meta"]["feed"]["delivery"] == "cache"
    assert payload["data"]["entries"][0]["bid_vol"] == 12000


@pytest.mark.asyncio
async def test_orderbook_endpoint_falls_back_when_live_has_volume_without_prices(client, test_db, monkeypatch):
    test_db.add(
        OrderbookSnapshot(
            id=901,
            symbol="VCI",
            snapshot_time=datetime(2026, 5, 28, 14, 45, 0),
            price_depth={
                "symbol": "VCI",
                "entries": [
                    {"level": 1, "price": 25.0, "bid_vol": 12000, "ask_vol": 9000},
                ],
                "last_price": 25.0,
                "total_bid_volume": 12000,
                "total_ask_volume": 9000,
            },
            bid1_price=25.0,
            bid1_volume=12000,
            ask1_price=25.1,
            ask1_volume=9000,
            total_bid_volume=12000,
            total_ask_volume=9000,
        )
    )
    await test_db.commit()

    async def fake_price_depth_fetch(*, symbol: str, source: str):
        return PriceDepthData(
            symbol=symbol,
            raw_levels=[{"buyVol": 12345, "sellVol": 67890}],
            total_bid_volume=12345,
            total_ask_volume=67890,
        )

    monkeypatch.setattr("vnibb.api.v1.equity.redis_client.get_json", lambda _key: None)
    monkeypatch.setattr("vnibb.api.v1.equity.redis_client.set_json", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        "vnibb.api.v1.equity.VnstockPriceDepthFetcher.fetch",
        fake_price_depth_fetch,
    )

    response = await client.get("/api/v1/equity/VCI/orderbook")

    assert response.status_code == 200
    payload = response.json()
    assert payload["data"]["is_stale"] is True
    assert payload["data"]["market_status"] == payload["meta"]["market_session"]["state"]
    assert payload["meta"]["feed"]["status"] == "unusable"
    assert payload["meta"]["feed"]["delivery"] == "retained"
    assert payload["data"]["entries"][0]["price"] == 25.0
    assert payload["data"]["last_price"] == 25.0


@pytest.mark.asyncio
async def test_orderbook_endpoint_uses_latest_close_when_no_priced_snapshot(client, test_db, monkeypatch):
    test_db.add(Stock(id=902, symbol="VCI", exchange="HOSE", company_name="Vietcap"))
    test_db.add(
        StockPrice(
            id=902,
            stock_id=902,
            symbol="VCI",
            time=date(2026, 5, 28),
            open=25.1,
            high=25.2,
            low=24.8,
            close=25.0,
            volume=1_000_000,
            interval="1D",
            source="vnstock_vnd:KBS",
        )
    )
    await test_db.commit()

    async def fake_price_depth_fetch(*, symbol: str, source: str):
        return PriceDepthData(
            symbol=symbol,
            raw_levels=[{"buyVol": 12345, "sellVol": 67890}],
            total_bid_volume=12345,
            total_ask_volume=67890,
        )

    monkeypatch.setattr("vnibb.api.v1.equity.redis_client.get_json", lambda _key: None)
    monkeypatch.setattr(
        "vnibb.api.v1.equity.VnstockPriceDepthFetcher.fetch",
        fake_price_depth_fetch,
    )

    response = await client.get("/api/v1/equity/VCI/orderbook")

    assert response.status_code == 200
    payload = response.json()
    assert payload["data"]["is_stale"] is True
    assert payload["data"]["market_status"] == payload["meta"]["market_session"]["state"]
    assert payload["meta"]["feed"]["status"] == "unusable"
    assert payload["meta"]["feed"]["delivery"] == "reference"
    assert payload["meta"]["feed"]["source_as_of"] is None
    assert payload["data"]["price_source"] == "latest_price"
    assert payload["data"]["entries"][0]["price"] == 25.0
    assert payload["data"]["entries"][0]["price_status"] == "reference"
    assert payload["data"]["last_price"] == 25.0


@pytest.mark.asyncio
async def test_orderbook_endpoint_exposes_current_depth_receipt_from_cache(client, monkeypatch):
    receipt = {
        "scope": "current_batch",
        "status": "current_batch",
        "rows": 5,
        "observed_at": "2026-10-13T02:30:00",
        "timestamp_meaning": "observed",
        "price_unit": "VND",
        "volume_unit": "shares",
    }

    async def fake_get_json(key):
        if key.endswith(":orderbook:latest:VNM"):
            return {
                "symbol": "VNM",
                "snapshot_time": "2026-10-13T02:31:00",
                "entries": [{"level": 1, "price": 75000, "bid_vol": 12000, "ask_vol": 9000}],
                "last_price": 75050,
                "current_depth": receipt,
                "latest_session_status": "current_batch",
                "observed_at": "2026-10-13T02:30:00",
                "timestamp_meaning": "observed",
                "price_unit": "VND",
                "volume_unit": "shares",
            }
        return None

    async def fail_price_depth_fetch(*args, **kwargs):
        raise AssertionError("provider fetch should not run for a warm orderbook cache")

    monkeypatch.setattr("vnibb.api.v1.equity.redis_client.get_json", fake_get_json)
    monkeypatch.setattr(
        "vnibb.api.v1.equity.VnstockPriceDepthFetcher.fetch",
        fail_price_depth_fetch,
    )

    response = await client.get("/api/v1/equity/VNM/orderbook")

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["current_depth"] == receipt
    assert data["latest_session_status"] == "current_batch"
    assert data["observed_at"] == "2026-10-13T02:30:00"
    assert data["timestamp_meaning"] == "observed"
    assert data["price_unit"] == "VND"
    assert data["volume_unit"] == "shares"
    assert "sql_depth" not in data
    assert "mongo_depth" not in data


@pytest.mark.asyncio
async def test_orderbook_endpoint_explicit_empty_cache_batch_is_authoritative(client, monkeypatch):
    receipt = {"scope": "current_batch", "status": "empty", "rows": 0, "observed_at": None}

    async def fake_get_json(key):
        if key.endswith(":orderbook:latest:VNM"):
            return {
                "symbol": "VNM",
                "snapshot_time": "2026-10-13T02:31:00",
                "entries": [],
                "raw_levels": [],
                "current_depth": receipt,
                "latest_session_status": "empty",
            }
        return None

    async def fail_price_depth_fetch(*args, **kwargs):
        raise AssertionError("explicit empty batch must not be re-fetched")

    monkeypatch.setattr("vnibb.api.v1.equity.redis_client.get_json", fake_get_json)
    monkeypatch.setattr(
        "vnibb.api.v1.equity.VnstockPriceDepthFetcher.fetch",
        fail_price_depth_fetch,
    )

    response = await client.get("/api/v1/equity/VNM/orderbook")

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["entries"] == []
    assert data["current_depth"] == receipt
    assert data["latest_session_status"] == "empty"


@pytest.mark.asyncio
async def test_orderbook_endpoint_empty_latest_batch_beats_older_priced_snapshot(
    client, test_db, monkeypatch
):
    empty_receipt = {"scope": "current_batch", "status": "empty", "rows": 0}
    test_db.add_all(
        [
            OrderbookSnapshot(
                id=910,
                symbol="VCI",
                snapshot_time=datetime(2026, 5, 28, 14, 45, 0),
                price_depth={
                    "symbol": "VCI",
                    "entries": [{"level": 1, "price": 25.0, "bid_vol": 12000, "ask_vol": 9000}],
                    "last_price": 25.0,
                },
                bid1_price=25.0,
                bid1_volume=12000,
            ),
            OrderbookSnapshot(
                id=911,
                symbol="VCI",
                snapshot_time=datetime(2026, 5, 29, 9, 15, 0),
                price_depth={
                    "symbol": "VCI",
                    "raw_levels": [],
                    "current_depth": empty_receipt,
                    "latest_session_status": "empty",
                },
            ),
        ]
    )
    await test_db.commit()

    async def failing_price_depth_fetch(*args, **kwargs):
        raise RuntimeError("depth provider unavailable")

    monkeypatch.setattr("vnibb.api.v1.equity.redis_client.get_json", lambda _key: None)
    monkeypatch.setattr(
        "vnibb.api.v1.equity.VnstockPriceDepthFetcher.fetch",
        failing_price_depth_fetch,
    )

    response = await client.get("/api/v1/equity/VCI/orderbook")

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["entries"] == []
    assert data["current_depth"] == empty_receipt
    assert data["latest_session_status"] == "empty"
    assert data["is_stale"] is True


@pytest.mark.asyncio
async def test_market_indices_slow_provider_settles_for_concurrent_users(client, monkeypatch):
    from vnibb.api.v1 import market

    release = asyncio.Event()
    provider_task = None
    calls = 0
    observed_at = "2026-03-20T00:00:00"

    async def stored_rows(_db):
        return [{"index_name": "VNINDEX", "current_value": 1340.0, "time": observed_at}]

    async def slow_provider(_params):
        nonlocal calls, provider_task
        provider_task = asyncio.current_task()
        calls += 1
        await release.wait()
        return []

    monkeypatch.setattr(market, "_market_provider_jobs", {})
    monkeypatch.setattr(market, "MARKET_PROVIDER_TIMEOUT_SECONDS", 0.02)
    monkeypatch.setattr(market, "_load_latest_market_indices_from_db", stored_rows)
    monkeypatch.setattr(market, "_fetch_yahoo_market_indices", lambda: asyncio.sleep(0, result=[]))
    monkeypatch.setattr(market.VnstockMarketOverviewFetcher, "fetch", slow_provider)
    try:
        async with asyncio.timeout(0.75):
            responses = await asyncio.gather(*(
                client.get("/api/v1/market/indices?limit=2") for _ in range(20)
            ))
            retry = await client.get("/api/v1/market/indices?limit=2")
        for response in [*responses, retry]:
            assert response.status_code == 200
            payload = response.json()
            assert payload["source"] == "db_fallback"
            assert payload["data"][0]["current_value"] == 1340.0
            assert payload["updated_at"] == observed_at
            assert "timed out" in payload["error"].lower()
        assert calls == 1
    finally:
        release.set()
        if provider_task is not None:
            await provider_task
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_market_indices_complete_storage_skips_cold_providers(client, monkeypatch):
    from vnibb.api.v1 import market

    async def stored_rows(_db):
        return [{
            "index_name": "VNINDEX", "current_value": 1340.0,
            "time": "2026-03-20T00:00:00",
        }]

    async def must_not_acquire(*_args):
        pytest.fail("Complete stored indices must not wait for upstream acquisition")

    monkeypatch.setattr(market, "_load_latest_market_indices_from_db", stored_rows)
    monkeypatch.setattr(market, "_fetch_yahoo_market_indices", must_not_acquire)
    monkeypatch.setattr(market.VnstockMarketOverviewFetcher, "fetch", must_not_acquire)
    async with asyncio.timeout(0.75):
        response = await client.get("/api/v1/market/indices?limit=1")
    assert response.status_code == 200
    payload = response.json()
    assert payload["source"] == "db_fallback"
    assert payload["updated_at"] == "2026-03-20T00:00:00"
    assert payload["data"][0]["current_value"] == 1340.0


@pytest.mark.asyncio
async def test_market_indices_preserves_borrowed_pending_rows(client, test_db, monkeypatch):
    from vnibb.api.v1 import market

    test_db.add(StockIndex(
        id=9191, index_code="VNINDEX", time=date(2026, 3, 20),
        open=1330.0, high=1345.0, low=1325.0, close=1340.0, volume=1_000_000,
    ))
    monkeypatch.setattr(market, "_fetch_yahoo_market_indices", lambda: asyncio.sleep(0, result=[]))
    monkeypatch.setattr(
        market.VnstockMarketOverviewFetcher, "fetch", lambda _p: asyncio.sleep(0, result=[])
    )
    for _ in range(2):
        response = await client.get("/api/v1/market/indices?limit=1")
        assert response.status_code == 200
        assert response.json()["data"][0]["current_value"] == 1340.0


@pytest.mark.asyncio
async def test_market_indices_database_deadline_is_explicit_unavailability(client, monkeypatch):
    from vnibb.api.v1 import market

    async def stalled_database(_db):
        await asyncio.Event().wait()

    monkeypatch.setattr(market, "MARKET_ROUTE_TIMEOUT_SECONDS", 0.02)
    monkeypatch.setattr(market, "_load_latest_market_indices_from_db", stalled_database)
    async with asyncio.timeout(0.75):
        response = await client.get("/api/v1/market/indices")
    assert response.status_code == 503
    assert response.json()["error"] == "http_error"
    assert response.json()["details"]["status_code"] == 503


@pytest.mark.asyncio
async def test_market_indices_smoke_returns_data(client, monkeypatch):
    async def fake_market_overview_fetch(_params):
        return [
            {
                "index_name": "VN-INDEX",
                "current_value": 1250.5,
                "change_pct": 0.8,
                "time": "2026-03-14T15:05:00",
            }
        ]

    monkeypatch.setattr(
        "vnibb.api.v1.market.VnstockMarketOverviewFetcher.fetch",
        fake_market_overview_fetch,
    )
    monkeypatch.setattr(
        "vnibb.api.v1.market._fetch_yahoo_market_indices", lambda: asyncio.sleep(0, result=[])
    )

    response = await client.get("/api/v1/market/indices?limit=1")
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 1
    assert payload["data"][0]["index_name"] == "VNINDEX"
    assert payload["updated_at"].startswith("2026-03-14T15:05:00")


@pytest.mark.asyncio
async def test_market_indices_withhold_a_contradictory_percentage(
    client, test_db, monkeypatch
):
    """#205: a reconciling base does not license a contradictory percentage.

    Level 1829.04, retained base 1817.0 and change 12.04 agree, but the stored
    percentage is -1. Nothing measured -1, so the endpoint withholds the
    percentage instead of publishing it beside a base and change it contradicts.
    """
    test_db.add_all(
        [
            StockIndex(
                id=1,
                index_code="VNINDEX",
                time=date(2026, 1, 30),
                open=1820.0,
                high=1835.0,
                low=1810.0,
                close=1829.04,
                volume=1_000_000,
                change=12.04,
                change_pct=-1.0,
            ),
            StockIndex(
                id=2,
                index_code="VNINDEX",
                time=date(2026, 1, 29),
                open=1810.0,
                high=1825.0,
                low=1802.0,
                close=1817.0,
                volume=900_000,
                change=5.0,
                change_pct=0.28,
            ),
        ]
    )
    await test_db.commit()

    response = await client.get("/api/v1/market/indices?limit=1")

    assert response.status_code == 200
    row = response.json()["data"][0]
    assert row["current_value"] == pytest.approx(1829.04)
    assert row["change"] == pytest.approx(12.04)
    assert row["previous_close"] == pytest.approx(1817.0)
    assert row["change_pct"] is None
    assert row["change_pct_status"] == "inconsistent_with_retained_change"


@pytest.mark.asyncio
async def test_market_indices_withhold_a_provider_base_that_contradicts_change(
    client, monkeypatch
):
    """#205: a provider-only row must reconcile its base against its change.

    No DB row exists, so the merge guard never runs. The provider asserts
    level 252.74, base 259.86 and change -3.87; that base belongs to another
    session (252.74 - 259.86 = -7.12), so it is withheld.
    """
    from vnibb.api.v1 import market

    async def fake_yahoo_fetch():
        return [
            {
                "index_name": "HNX",
                "current_value": 252.74,
                "change": -3.87,
                "previous_close": 259.86,
                "time": "2026-10-30T08:15:00",
                "source": "yahoo_finance",
            }
        ]

    monkeypatch.setattr(market, "_fetch_yahoo_market_indices", fake_yahoo_fetch)

    response = await client.get("/api/v1/market/indices?limit=1")

    assert response.status_code == 200
    row = response.json()["data"][0]
    assert row["current_value"] == pytest.approx(252.74)
    assert row["change"] == pytest.approx(-3.87)
    assert "previous_close" not in row
    # The withheld base names its own reason, and no alias spelling survives.
    assert row["previous_close_status"] == "inconsistent_with_retained_change"
    for alias in ("prev_close", "ref_price"):
        assert alias not in row
    # With no admitted base the percentage comes from the base the change
    # implies (252.74 + 3.87).
    assert row["change_pct"] == pytest.approx(-3.87 / 256.61 * 100, rel=1e-9)


def test_contradictory_base_aliases_cannot_resurrect_after_normalization():
    """#205: repeated normalization never rebuilds a withheld base from aliases.

    Every base spelling is dropped on the first pass and the withholding reason
    is preserved, so a second pass cannot read the base back and publish it.
    """
    from vnibb.api.v1 import market

    once = market._normalize_market_index_metrics(
        {
            "index_name": "HNX",
            "current_value": 252.74,
            "change": -3.87,
            "previous_close": 259.86,
            "prev_close": 259.86,
            "ref_price": 259.86,
        }
    )
    assert once["previous_close_status"] == "inconsistent_with_retained_change"

    twice = market._normalize_market_index_metrics(once)
    assert "previous_close" not in twice
    assert "prev_close" not in twice
    assert "ref_price" not in twice
    assert twice["previous_close_status"] == "inconsistent_with_retained_change"
    assert twice["change"] == pytest.approx(-3.87)
    assert twice["change_pct"] == pytest.approx(-3.87 / 256.61 * 100, rel=1e-9)


@pytest.mark.parametrize(
    "withheld_reason",
    ["previous_session_unconfirmed", "previous_session_not_retained"],
)
def test_an_incoming_withholding_reason_blocks_alias_reconstruction(withheld_reason):
    """#205: a refused base is never rebuilt from an alias spelling.

    A row that already records why its base was withheld must not publish a
    base again just because a `prev_close`/`ref_price` alias arrived beside the
    reason. Only a canonical admitted replacement may reconsider it.
    """
    from vnibb.api.v1 import market

    for alias in ("prev_close", "ref_price"):
        row = market._normalize_market_index_metrics(
            {
                "index_name": "HNX",
                "current_value": 252.74,
                "change": -3.87,
                alias: 256.61,
                "previous_close_status": withheld_reason,
            }
        )
        assert "previous_close" not in row
        for spelling in ("previous_close", "prev_close", "ref_price"):
            assert spelling not in row
        assert row["previous_close_status"] == withheld_reason

    # A canonical base that reconciles is an admitted replacement and clears it.
    replaced = market._normalize_market_index_metrics(
        {
            "index_name": "HNX",
            "current_value": 252.74,
            "change": -3.87,
            "previous_close": 256.61,
            "previous_close_status": "previous_session_not_retained",
        }
    )
    assert replaced["previous_close"] == pytest.approx(256.61)
    assert "previous_close_status" not in replaced


@pytest.mark.asyncio
async def test_market_indices_use_yahoo_fast_path_when_available(client, monkeypatch):
    async def fake_yahoo_fetch():
        return [
            {
                "index_name": "VNINDEX",
                "current_value": 1345.2,
                "change": 8.4,
                "change_pct": 0.63,
                "high": 1349.1,
                "low": 1338.0,
                "volume": 1_200_000,
                "time": "2026-03-21T08:15:00",
                "source": "yahoo_finance",
            }
        ]

    monkeypatch.setattr("vnibb.api.v1.market._fetch_yahoo_market_indices", fake_yahoo_fetch)

    response = await client.get("/api/v1/market/indices?limit=1")
    assert response.status_code == 200
    payload = response.json()
    assert payload["source"] == "yahoo_finance+db_fallback"
    assert payload["data"][0]["current_value"] == pytest.approx(1345.2)


@pytest.mark.asyncio
async def test_market_indices_use_vnstock_fallback_for_missing_yahoo_codes_even_with_db_rows(
    client, test_db, monkeypatch
):
    test_db.add_all(
        [
            StockIndex(
                id=21,
                index_code="VN30",
                time=date(2026, 3, 20),
                open=1338.0,
                high=1344.0,
                low=1332.0,
                close=1340.0,
                volume=880_000,
                change=4.0,
                change_pct=0.3,
            ),
            StockIndex(
                id=22,
                index_code="VN30",
                time=date(2026, 3, 19),
                open=1330.0,
                high=1338.0,
                low=1324.0,
                close=1336.0,
                volume=820_000,
                change=6.0,
                change_pct=0.45,
            ),
        ]
    )
    await test_db.commit()

    async def fake_yahoo_fetch():
        return [
            {
                "index_name": "VNINDEX",
                "current_value": 1345.2,
                "change": 8.4,
                "change_pct": 0.63,
                "high": 1349.1,
                "low": 1338.0,
                "volume": 1_200_000,
                "time": "2026-03-21T08:15:00",
                "source": "yahoo_finance",
            }
        ]

    async def fake_market_overview_fetch(_params):
        return [
            {
                "index_name": "VN30",
                "current_value": 1355.4,
                "change": 7.8,
                "change_pct": 0.58,
                "high": 1358.1,
                "low": 1348.0,
                "volume": 910_000,
                "time": "2026-03-21T08:15:00",
            }
        ]

    monkeypatch.setattr("vnibb.api.v1.market._fetch_yahoo_market_indices", fake_yahoo_fetch)
    monkeypatch.setattr(
        "vnibb.api.v1.market.VnstockMarketOverviewFetcher.fetch",
        fake_market_overview_fetch,
    )

    response = await client.get("/api/v1/market/indices?limit=2")
    assert response.status_code == 200
    payload = response.json()
    assert payload["source"] == "yahoo_finance+vnstock_fallback"
    assert payload["data"][0]["index_name"] == "VNINDEX"
    assert payload["data"][1]["index_name"] == "VN30"
    assert payload["data"][1]["current_value"] == pytest.approx(1355.4)


@pytest.mark.asyncio
async def test_market_indices_prefer_db_rows_over_scaled_provider_payload(
    client, test_db, monkeypatch
):
    test_db.add_all(
        [
            StockIndex(
                id=1,
                index_code="VNINDEX",
                time=date(2026, 1, 30),
                open=1820.0,
                high=1835.0,
                low=1810.0,
                close=1829.04,
                volume=1_000_000,
                change=12.04,
                change_pct=0.66,
            ),
            StockIndex(
                id=2,
                index_code="VNINDEX",
                time=date(2026, 1, 29),
                open=1810.0,
                high=1825.0,
                low=1802.0,
                close=1817.0,
                volume=900_000,
                change=5.0,
                change_pct=0.28,
            ),
            StockIndex(
                id=3,
                index_code="VN30",
                time=date(2026, 1, 30),
                open=2020.0,
                high=2035.0,
                low=2010.0,
                close=2029.81,
                volume=800_000,
                change=9.81,
                change_pct=0.49,
            ),
            StockIndex(
                id=4,
                index_code="VN30",
                time=date(2026, 1, 29),
                open=2015.0,
                high=2022.0,
                low=2005.0,
                close=2020.0,
                volume=750_000,
                change=4.0,
                change_pct=0.2,
            ),
        ]
    )
    await test_db.commit()

    async def fake_market_overview_fetch(_params):
        return [
            {"index_name": "VNINDEX", "current_value": 1.7, "change": -0.01, "change_pct": -0.58},
            {"index_name": "VN30", "current_value": 1.85, "change": -0.01, "change_pct": -0.54},
        ]

    monkeypatch.setattr(
        "vnibb.api.v1.market.VnstockMarketOverviewFetcher.fetch",
        fake_market_overview_fetch,
    )
    monkeypatch.setattr(
        "vnibb.api.v1.market._fetch_yahoo_market_indices", lambda: asyncio.sleep(0, result=[])
    )

    response = await client.get("/api/v1/market/indices?limit=2")
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 2
    assert payload["data"][0]["index_name"] == "VNINDEX"
    assert payload["data"][0]["current_value"] == pytest.approx(1829.04)
    assert payload["data"][1]["index_name"] == "VN30"
    assert payload["data"][1]["current_value"] == pytest.approx(2029.81)


@pytest.mark.asyncio
async def test_market_indices_recompute_zero_change_pct_from_db_history(
    client, test_db, monkeypatch
):
    test_db.add_all(
        [
            StockIndex(
                id=101,
                index_code="VNINDEX",
                time=date(2026, 3, 20),
                open=1320.0,
                high=1338.0,
                low=1318.0,
                close=1334.0,
                volume=1_500_000,
                change=14.0,
                change_pct=0.0,
            ),
            StockIndex(
                id=102,
                index_code="VNINDEX",
                time=date(2026, 3, 19),
                open=1310.0,
                high=1325.0,
                low=1308.0,
                close=1320.0,
                volume=1_450_000,
                change=6.0,
                change_pct=0.46,
            ),
        ]
    )
    await test_db.commit()

    async def fake_market_overview_fetch(_params):
        return [
            {"index_name": "VNINDEX", "current_value": 1334.0, "change": 14.0, "change_pct": 0.0}
        ]

    monkeypatch.setattr(
        "vnibb.api.v1.market.VnstockMarketOverviewFetcher.fetch",
        fake_market_overview_fetch,
    )
    monkeypatch.setattr(
        "vnibb.api.v1.market._fetch_yahoo_market_indices", lambda: asyncio.sleep(0, result=[])
    )

    response = await client.get("/api/v1/market/indices?limit=1")
    assert response.status_code == 200
    payload = response.json()
    assert payload["data"][0]["change_pct"] == pytest.approx((14.0 / 1320.0) * 100)


def test_market_overview_rejects_compact_index_payloads():
    from vnibb.providers.vnstock.market_overview import (
        MarketOverviewQueryParams,
        VnstockMarketOverviewFetcher,
    )

    rows = VnstockMarketOverviewFetcher.transform_data(
        MarketOverviewQueryParams(),
        [
            {"index_name": "VNINDEX", "close": 1.7, "change": -0.01, "time": "2026-03-15T07:00:00"},
            {
                "index_name": "VN30",
                "close": 1853.6,
                "change": -6.2,
                "change_pct": -0.33,
                "time": "2026-03-15T00:00:00",
            },
        ],
    )

    assert len(rows) == 1
    assert rows[0].index_name == "VN30"
    assert rows[0].current_value == pytest.approx(1853.6)


def _certified_market_cap(value):
    return {
        "market_cap": value, "market_cap_source": "issuer:cap", "market_cap_unit": "VND",
        "market_cap_currency": "VND", "market_cap_as_of": "2026-10-23",
        "outstanding_shares": 100, "shares_unit": "shares", "share_basis": "outstanding",
        "shares_as_of": "2026-10-23", "shares_source": "issuer:shares",
    }


@pytest.mark.asyncio
async def test_industry_bubble_returns_sector_points(client, test_db, monkeypatch):
    async def fake_get_screener_data(*args, **kwargs):
        return SimpleNamespace(
            data=[
                {
                    "symbol": "VCI",
                    "organ_name": "Vietcap",
                    "exchange": "HOSE",
                    "industry_name": "Chung khoan",
                    "price": 35.7,
                    "volume": 1_000_000,
                    **_certified_market_cap(30_000_000_000.0),
                    "pe": 18.0,
                    "pb": 1.5,
                    "price_change_1d_pct": 1.5,
                    "snapshot_date": "2026-03-21",
                },
                {
                    "symbol": "SSI",
                    "organ_name": "SSI Securities",
                    "exchange": "HOSE",
                    "industry_name": "Chung khoan",
                    "price": 28.5,
                    "volume": 900_000,
                    **_certified_market_cap(25_000_000_000.0),
                    "pe": 16.0,
                    "pb": 1.3,
                    "price_change_1d_pct": 0.8,
                    "snapshot_date": "2026-03-21",
                },
                {
                    "symbol": "FPT",
                    "organ_name": "FPT",
                    "exchange": "HOSE",
                    "industry_name": "Cong nghe va thong tin",
                    "price": 120.0,
                    "volume": 800_000,
                    **_certified_market_cap(100_000_000_000.0),
                    "pe": 20.0,
                    "pb": 4.0,
                    "price_change_1d_pct": 1.0,
                    "snapshot_date": "2026-03-21",
                },
            ],
            is_fresh=True,
        )

    monkeypatch.setattr(
        "vnibb.api.v1.market.CacheManager.get_screener_data",
        fake_get_screener_data,
    )

    async def fake_load_stock_metadata(_symbols):
        return {
            "VCI": {"exchange": "HOSE", "industry": "chung khoan", "sector": "securities"},
            "SSI": {"exchange": "HOSE", "industry": "chung khoan", "sector": "securities"},
            "FPT": {
                "exchange": "HOSE",
                "industry": "cong nghe va thong tin",
                "sector": "technology",
            },
        }

    async def fake_change_pct_map(_symbols):
        return {}

    async def fake_ratio_metrics(_symbols):
        return {
            "VCI": {"pe_ratio": 18.0, "pb_ratio": 1.5, "roe": 12.0},
            "SSI": {"pe_ratio": 16.0, "pb_ratio": 1.3, "roe": 11.0},
        }

    async def fake_income_revenue(_symbols):
        return {"VCI": 5_000_000_000.0, "SSI": 4_000_000_000.0}

    monkeypatch.setattr(
        "vnibb.api.v1.market._load_stock_metadata",
        fake_load_stock_metadata,
    )
    monkeypatch.setattr("vnibb.api.v1.market._load_change_pct_map", fake_change_pct_map)
    monkeypatch.setattr("vnibb.api.v1.market._load_latest_ratio_metrics", fake_ratio_metrics)
    monkeypatch.setattr("vnibb.api.v1.market._load_latest_income_revenue", fake_income_revenue)

    test_db.add_all(
        [
            Stock(
                id=601, symbol="VCI", exchange="HOSE", industry="Chung khoan", sector="securities"
            ),
            Stock(
                id=602, symbol="SSI", exchange="HOSE", industry="Chung khoan", sector="securities"
            ),
            FinancialRatio(
                id=601,
                symbol="VCI",
                period="2025",
                period_type="year",
                fiscal_year=2025,
                pe_ratio=18.0,
                pb_ratio=1.5,
                roe=12.0,
                updated_at=datetime.utcnow(),
            ),
            FinancialRatio(
                id=602,
                symbol="SSI",
                period="2025",
                period_type="year",
                fiscal_year=2025,
                pe_ratio=16.0,
                pb_ratio=1.3,
                roe=11.0,
                updated_at=datetime.utcnow(),
            ),
        ]
    )
    await test_db.commit()

    response = await client.get(
        "/api/v1/market/industry-bubble?symbol=VCI&x_metric=pb_ratio&y_metric=pe_ratio&top_n=5"
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["reference_symbol"] == "VCI"
    assert len(payload["data"]) == 2
    assert any(point["is_reference"] for point in payload["data"])
    assert payload["sector_average"]["x"] == pytest.approx((1.5 + 1.3) / 2)


@pytest.mark.asyncio
async def test_industry_bubble_average_includes_omitted_sector_peer(client, monkeypatch):
    rows = [
        {
            "symbol": symbol,
            "organ_name": symbol,
            "exchange": "HOSE",
            "industry_name": "Chung khoan",
            "price": 10.0,
            "volume": 1000,
            **_certified_market_cap(float(index)),
            "pb": float(index),
            "pe": float(index * 10),
        }
        for index, symbol in enumerate(["P1", "P2", "P3", "P4", "P5", "VCI"], start=1)
    ]

    async def fake_get_screener_data(*args, **kwargs):
        return SimpleNamespace(data=rows, is_fresh=True)

    async def fake_metadata(symbols):
        return {symbol: {"sector": "securities"} for symbol in symbols}

    async def fake_metrics(symbols):
        return {
            symbol: {"pb_ratio": float(index), "pe_ratio": float(index * 10)}
            for index, symbol in enumerate(["P1", "P2", "P3", "P4", "P5", "VCI"], start=1)
        }

    async def empty_map(*args):
        return {}

    monkeypatch.setattr("vnibb.api.v1.market.CacheManager.get_screener_data", fake_get_screener_data)
    monkeypatch.setattr("vnibb.api.v1.market._load_stock_metadata", fake_metadata)
    monkeypatch.setattr("vnibb.api.v1.market._load_change_pct_map", empty_map)
    monkeypatch.setattr("vnibb.api.v1.market._load_latest_ratio_metrics", fake_metrics)
    monkeypatch.setattr("vnibb.api.v1.market._load_latest_income_revenue", empty_map)

    response = await client.get(
        "/api/v1/market/industry-bubble?symbol=VCI&x_metric=pb_ratio&y_metric=pe_ratio&top_n=5"
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["sector_point_count"] == 6
    assert payload["displayed_point_count"] == 5
    assert {point["symbol"] for point in payload["data"]} == {"P2", "P3", "P4", "P5", "VCI"}
    assert payload["sector_average"] == {"x": 3.5, "y": 35.0}


@pytest.mark.asyncio
async def test_industry_bubble_excludes_non_finite_metrics(client, monkeypatch):
    rows = [
        {"symbol": "VCI", "industry_name": "Chung khoan", **_certified_market_cap(100.0), "pb": 1.0, "pe": 10.0},
        {"symbol": "SSI", "industry_name": "Chung khoan", **_certified_market_cap(200.0), "pb": 2.0, "pe": 20.0},
        {"symbol": "HCM", "industry_name": "Chung khoan", "market_cap": float("inf"), "pb": float("nan"), "pe": float("inf")},
    ]

    async def fake_get_screener_data(*args, **kwargs):
        return SimpleNamespace(data=rows, is_fresh=True)

    async def fake_metadata(symbols):
        return {symbol: {"sector": "securities"} for symbol in symbols}

    async def fake_metrics(symbols):
        return {
            "VCI": {"pb_ratio": 1.0, "pe_ratio": 10.0},
            "SSI": {"pb_ratio": 2.0, "pe_ratio": 20.0},
            "HCM": {"pb_ratio": float("nan"), "pe_ratio": float("inf")},
        }

    async def empty_map(*args):
        return {}

    monkeypatch.setattr("vnibb.api.v1.market.CacheManager.get_screener_data", fake_get_screener_data)
    monkeypatch.setattr("vnibb.api.v1.market._load_stock_metadata", fake_metadata)
    monkeypatch.setattr("vnibb.api.v1.market._load_change_pct_map", empty_map)
    monkeypatch.setattr("vnibb.api.v1.market._load_latest_ratio_metrics", fake_metrics)
    monkeypatch.setattr("vnibb.api.v1.market._load_latest_income_revenue", empty_map)

    response = await client.get(
        "/api/v1/market/industry-bubble?symbol=VCI&x_metric=pb_ratio&y_metric=pe_ratio&top_n=5"
    )

    assert response.status_code == 200
    payload = response.json()
    assert {point["symbol"] for point in payload["data"]} == {"VCI", "SSI"}
    assert payload["sector_point_count"] == 2
    assert payload["sector_average"] == {"x": 1.5, "y": 15.0}
    assert "NaN" not in response.text
    assert "Infinity" not in response.text


@pytest.mark.asyncio
async def test_sector_board_returns_grouped_sector_columns(client, monkeypatch):
    async def fake_get_screener_data(*args, **kwargs):
        return SimpleNamespace(
            data=[
                {
                    "symbol": "VCI",
                    "organ_name": "Vietcap",
                    "exchange": "HOSE",
                    "industry_name": "Chung khoan",
                    "price": 35.7,
                    "volume": 1_000_000,
                    "market_cap": 30_000_000_000.0,
                    "price_change_1d_pct": 1.5,
                },
                {
                    "symbol": "SSI",
                    "organ_name": "SSI Securities",
                    "exchange": "HOSE",
                    "industry_name": "Chung khoan",
                    "price": 28.5,
                    "volume": 900_000,
                    "market_cap": 25_000_000_000.0,
                    "price_change_1d_pct": 0.8,
                },
                {
                    "symbol": "FPT",
                    "organ_name": "FPT",
                    "exchange": "HOSE",
                    "industry_name": "Cong nghe va thong tin",
                    "price": 120.0,
                    "volume": 800_000,
                    "market_cap": 100_000_000_000.0,
                    "price_change_1d_pct": -0.5,
                },
            ],
            is_fresh=True,
        )

    async def fake_load_stock_metadata(_symbols):
        return {
            "VCI": {"exchange": "HOSE", "industry": "chung khoan", "sector": "securities"},
            "SSI": {"exchange": "HOSE", "industry": "chung khoan", "sector": "securities"},
            "FPT": {
                "exchange": "HOSE",
                "industry": "cong nghe va thong tin",
                "sector": "technology",
            },
        }

    async def fake_change_pct_map(_symbols):
        return {}

    async def fake_load_market_indices_from_db(_db):
        return [
            {
                "index_name": "VNINDEX",
                "current_value": 1647.81,
                "change_pct": -3.02,
                "time": date(2026, 3, 20),
            },
            {
                "index_name": "VN30",
                "current_value": 1797.99,
                "change_pct": -3.03,
                "time": date(2026, 3, 20),
            },
        ]

    monkeypatch.setattr(
        "vnibb.api.v1.market.CacheManager.get_screener_data", fake_get_screener_data
    )
    monkeypatch.setattr("vnibb.api.v1.market._load_stock_metadata", fake_load_stock_metadata)
    monkeypatch.setattr("vnibb.api.v1.market._load_change_pct_map", fake_change_pct_map)
    monkeypatch.setattr(
        "vnibb.api.v1.market._load_latest_market_indices_from_db",
        fake_load_market_indices_from_db,
    )

    response = await client.get("/api/v1/market/sector-board?limit_per_sector=5")

    assert response.status_code == 200
    payload = response.json()
    assert payload["limit_per_sector"] == 5
    assert payload["market_summary"]["VNINDEX"]["value"] == pytest.approx(1647.81)
    assert len(payload["sectors"]) == 2
    assert payload["sectors"][0]["name"] in {"Công nghệ", "Công nghệ - Truyền thông", "Chứng khoán"}
    first_stock = payload["sectors"][0]["stocks"][0]
    assert first_stock["color"] in {"green", "red", "yellow", "blue", "purple"}


@pytest.mark.asyncio
async def test_sector_board_aggregate_includes_omitted_constituent(client, monkeypatch):
    rows = [
        {
            "symbol": symbol,
            "exchange": "HOSE",
            "industry_name": "Chung khoan",
            "price": 10.0,
            "volume": float(index),
            **_certified_market_cap(float(index)),
            "price_change_1d_pct": change_pct,
        }
        for index, (symbol, change_pct) in enumerate(
            [("P1", 100.0), ("P2", 0.0), ("P3", 0.0), ("P4", 0.0), ("P5", 0.0), ("P6", 0.0)],
            start=1,
        )
    ]

    async def fake_get_screener_data(*args, **kwargs):
        return SimpleNamespace(data=rows, is_fresh=True)

    async def fake_metadata(symbols):
        return {symbol: {"sector": "securities"} for symbol in symbols}

    async def empty_map(*args):
        return {}

    monkeypatch.setattr("vnibb.api.v1.market.CacheManager.get_screener_data", fake_get_screener_data)
    monkeypatch.setattr("vnibb.api.v1.market._load_stock_metadata", fake_metadata)
    monkeypatch.setattr("vnibb.api.v1.market._load_change_pct_map", empty_map)
    monkeypatch.setattr(
        "vnibb.api.v1.market._load_latest_market_indices_from_db", lambda _db: asyncio.sleep(0, result=[])
    )

    response = await client.get("/api/v1/market/sector-board?limit_per_sector=5&sort_by=market_cap")

    assert response.status_code == 200
    sector = response.json()["sectors"][0]
    assert {stock["symbol"] for stock in sector["stocks"]} == {"P2", "P3", "P4", "P5", "P6"}
    assert sector["constituent_count"] == 6
    assert sector["displayed_count"] == 5
    assert sector["change_pct"] == pytest.approx(100 / 21)


@pytest.mark.asyncio
async def test_sector_board_excludes_non_finite_values_from_aggregates(client, monkeypatch):
    rows = [
        {"symbol": "VCI", "industry_name": "Chung khoan", "price": 10.0, "volume": 100.0, "market_cap": 100.0, "price_change_1d_pct": 2.0},
        {"symbol": "SSI", "industry_name": "Chung khoan", "price": float("inf"), "volume": float("nan"), "market_cap": float("inf"), "price_change_1d_pct": float("nan")},
    ]

    async def fake_get_screener_data(*args, **kwargs):
        return SimpleNamespace(data=rows, is_fresh=True)

    async def fake_metadata(symbols):
        return {symbol: {"sector": "securities"} for symbol in symbols}

    async def empty_map(*args):
        return {}

    monkeypatch.setattr("vnibb.api.v1.market.CacheManager.get_screener_data", fake_get_screener_data)
    monkeypatch.setattr("vnibb.api.v1.market._load_stock_metadata", fake_metadata)
    monkeypatch.setattr("vnibb.api.v1.market._load_change_pct_map", empty_map)
    monkeypatch.setattr(
        "vnibb.api.v1.market._load_latest_market_indices_from_db", lambda _db: asyncio.sleep(0, result=[])
    )

    response = await client.get("/api/v1/market/sector-board?limit_per_sector=5")

    assert response.status_code == 200
    payload = response.json()
    sector = payload["sectors"][0]
    stocks = {stock["symbol"]: stock for stock in sector["stocks"]}
    assert sector["change_pct"] == 2.0
    assert sector["constituent_count"] == 1
    assert stocks["SSI"]["price"] is None
    assert stocks["SSI"]["volume"] is None
    assert stocks["SSI"]["market_cap"] is None
    assert "NaN" not in response.text
    assert "Infinity" not in response.text


@pytest.mark.asyncio
async def test_money_flow_trend_default_universe_returns_available_data(client, test_db, monkeypatch):
    async def fake_screener_data(*_args, **_kwargs):
        return SimpleNamespace(data=[])

    async def fake_screener_rows(*_args, **_kwargs):
        return [{"symbol": "FPT", "name": "FPT", "price": 100.0}]

    async def fake_metadata(*_args, **_kwargs):
        return {}

    async def fake_change_pct(*_args, **_kwargs):
        return {}

    monkeypatch.setattr("vnibb.api.v1.market.CacheManager.get_screener_data", fake_screener_data)
    monkeypatch.setattr("vnibb.api.v1.market._load_latest_screener_rows_from_db", fake_screener_rows)
    monkeypatch.setattr("vnibb.api.v1.market._load_stock_metadata", fake_metadata)
    monkeypatch.setattr("vnibb.api.v1.market._load_change_pct_map", fake_change_pct)
    base_dates = [date.today() - timedelta(days=149 - offset) for offset in range(150)]
    for index, trade_date in enumerate(base_dates, start=1):
        test_db.add(
            StockIndex(
                id=2000 + index,
                index_code="VNINDEX",
                time=trade_date,
                open=1000 + index,
                high=1002 + index,
                low=998 + index,
                close=1000 + index,
                volume=1_000_000,
            )
        )
        test_db.add(
            StockPrice(
                id=3000 + index,
                stock_id=1,
                symbol="FPT",
                time=trade_date,
                open=20 + index * 0.4,
                high=20.2 + index * 0.4,
                low=19.8 + index * 0.4,
                close=20 + index * 0.4,
                volume=1_000_000,
                interval="1D",
                source="KBS",
            )
        )
    await test_db.commit()

    response = await client.get("/api/v1/market/money-flow-trend")

    assert response.status_code == 200
    assert response.json()["stocks"][0]["symbol"] == "FPT"


@pytest.mark.asyncio
async def test_money_flow_trend_returns_rrg_like_points(client, test_db):
    base_dates = [date.today() - timedelta(days=49 - offset) for offset in range(50)]
    for index, trade_date in enumerate(base_dates, start=1):
        test_db.add(
            StockIndex(
                id=3000 + index,
                index_code="VNINDEX",
                time=trade_date,
                open=1000 + index * 2,
                high=1002 + index * 2,
                low=998 + index * 2,
                close=1000 + index * 2,
                volume=1_000_000,
            )
        )
        test_db.add(
            StockPrice(
                id=4000 + index,
                stock_id=1,
                symbol="VCI",
                time=trade_date,
                open=20 + index * 0.4,
                high=20.2 + index * 0.4,
                low=19.8 + index * 0.4,
                close=20 + index * 0.4,
                volume=1_000_000,
                interval="1D",
                source="KBS",
            )
        )
        test_db.add(
            StockPrice(
                id=5000 + index,
                stock_id=2,
                symbol="SSI",
                time=trade_date,
                open=15 + index * 0.25,
                high=15.2 + index * 0.25,
                low=14.8 + index * 0.25,
                close=15 + index * 0.25,
                volume=900_000,
                interval="1D",
                source="KBS",
            )
        )
    await test_db.commit()

    response = await client.get(
        "/api/v1/market/money-flow-trend?symbols=VCI,SSI&timeframe=short&trail_length=5"
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["timeframe"] == "short"
    assert payload["center"] == [100, 100]
    assert len(payload["stocks"]) == 2
    assert payload["stocks"][0]["symbol"] in {"VCI", "SSI"}
    assert len(payload["stocks"][0]["trail"]) >= 3


@pytest.mark.asyncio
async def test_correlation_matrix_returns_peer_matrix(client, test_db, monkeypatch):
    async def fake_get_peers(symbol: str, limit: int = 10):
        return SimpleNamespace(
            symbol=symbol,
            industry="Chung khoan",
            count=2,
            peers=[SimpleNamespace(symbol="SSI"), SimpleNamespace(symbol="HCM")],
        )

    monkeypatch.setattr("vnibb.api.v1.equity.comparison_service.get_peers", fake_get_peers)

    base_dates = [date.today() - timedelta(days=49 - offset) for offset in range(50)]
    closes = {"VCI": 20.0, "SSI": 18.0, "HCM": 22.0}
    for index, trade_date in enumerate(base_dates, start=1):
        daily_return = 0.01 if index % 2 else -0.005
        for stock_id, ticker in [(1, "VCI"), (2, "SSI"), (3, "HCM")]:
            closes[ticker] *= 1 + (daily_return if ticker != "HCM" else -daily_return)
            close = closes[ticker]
            test_db.add(
                StockPrice(
                    id=8000 + stock_id * 100 + index,
                    stock_id=stock_id,
                    symbol=ticker,
                    time=trade_date,
                    open=close,
                    high=close + 0.2,
                    low=close - 0.2,
                    close=close,
                    volume=1_000_000,
                    interval="1D",
                    source="KBS",
                )
            )
    await test_db.commit()

    response = await client.get("/api/v1/equity/VCI/correlation-matrix?days=40&top_n=5")

    assert response.status_code == 200
    payload = response.json()
    assert payload["data"]["symbol"] == "VCI"
    assert payload["data"]["symbols"] == ["VCI", "SSI", "HCM"]
    assert payload["data"]["returns_count"] == 40
    matrix = payload["data"]["matrix"]
    assert len(matrix) == 9
    correlations = {(cell["x"], cell["y"]): cell["value"] for cell in matrix}
    assert correlations[("VCI", "VCI")] == pytest.approx(1.0)
    assert correlations[("VCI", "SSI")] == pytest.approx(1.0)
    assert correlations[("VCI", "HCM")] == pytest.approx(-1.0)
    assert payload["data"]["as_of_date"] == str(base_dates[-1])
    assert payload["data"]["symbol_last_data_dates"]["SSI"] == str(base_dates[-1])
    assert payload["data"]["overlap_counts"]["VCI:SSI"] == 40


@pytest.mark.asyncio
async def test_correlation_matrix_excludes_fabricated_stale_peer_returns(client, test_db, monkeypatch):
    async def fake_get_peers(symbol: str, limit: int = 10):
        return SimpleNamespace(
            symbol=symbol,
            industry="Chung khoan",
            count=1,
            peers=[SimpleNamespace(symbol="SSI")],
        )

    monkeypatch.setattr("vnibb.api.v1.equity.comparison_service.get_peers", fake_get_peers)
    anchor_dates = [date.today() - timedelta(days=20 - offset) for offset in range(21)]
    stale_dates = [date.today() - timedelta(days=40 - offset) for offset in range(11)]
    for stock_id, ticker, dates in [(1, "VCI", anchor_dates), (2, "SSI", stale_dates)]:
        close = 20.0
        for index, trade_date in enumerate(dates, start=1):
            close *= 1.01
            test_db.add(
                StockPrice(
                    id=9000 + stock_id * 100 + index,
                    stock_id=stock_id,
                    symbol=ticker,
                    time=trade_date,
                    open=close,
                    high=close,
                    low=close,
                    close=close,
                    volume=1_000_000,
                    interval="1D",
                    source="KBS",
                )
            )
    await test_db.commit()

    response = await client.get("/api/v1/equity/VCI/correlation-matrix?days=20&top_n=5")

    assert response.status_code == 200
    payload = response.json()
    data = payload["data"]
    assert data["symbols"] == ["VCI", "SSI"]
    assert data["returns_count"] == 20
    assert data["as_of_date"] == str(anchor_dates[-1])
    assert data["symbol_last_data_dates"] == {
        "VCI": str(anchor_dates[-1]),
        "SSI": str(stale_dates[-1]),
    }
    assert data["overlap_counts"]["VCI:SSI"] == 0
    assert {(cell["x"], cell["y"]): cell["value"] for cell in data["matrix"]}[("VCI", "SSI")] is None
    assert payload["meta"]["last_data_date"] == str(anchor_dates[-1])


@pytest.mark.asyncio
async def test_correlation_matrix_excludes_non_finite_close_before_returns(client, test_db, monkeypatch):
    async def fake_get_peers(symbol: str, limit: int = 10):
        return SimpleNamespace(
            symbol=symbol,
            industry="Chung khoan",
            count=1,
            peers=[SimpleNamespace(symbol="SSI")],
        )

    monkeypatch.setattr("vnibb.api.v1.equity.comparison_service.get_peers", fake_get_peers)
    base_dates = [date.today() - timedelta(days=20 - offset) for offset in range(21)]
    for index, trade_date in enumerate(base_dates, start=1):
        close = 20.0 + index
        test_db.add(
            StockPrice(
                id=10100 + index,
                stock_id=1,
                symbol="VCI",
                time=trade_date,
                open=close,
                high=close,
                low=close,
                close=close,
                volume=1_000_000,
                interval="1D",
                source="KBS",
            )
        )
    for index, trade_date in enumerate(base_dates, start=1):
        close = float("inf") if index % 2 else 30.0 + index
        test_db.add(
            StockPrice(
                id=10200 + index,
                stock_id=2,
                symbol="SSI",
                time=trade_date,
                open=close,
                high=close,
                low=close,
                close=close,
                volume=1_000_000,
                interval="1D",
                source="KBS",
            )
        )
    await test_db.commit()

    response = await client.get("/api/v1/equity/VCI/correlation-matrix?days=20&top_n=5")

    assert response.status_code == 200
    data = response.json()["data"]
    correlations = {(cell["x"], cell["y"]): cell["value"] for cell in data["matrix"]}
    assert data["symbols"] == ["VCI"]
    assert ("VCI", "SSI") not in correlations
    assert data["overlap_counts"].get("VCI:SSI") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("unknown_session", [True, False])
async def test_correlation_returns_do_not_cross_unresolved_sessions(monkeypatch, unknown_session):
    from vnibb.api.v1 import equity

    dates = [date(2026, 9, 7) + timedelta(days=offset) for offset in range(8)]
    dates += [date(2026, 9, 18), date(2026, 9, 21)]
    rows = [
        SimpleNamespace(
            symbol="FPT", time=day, close=100 if index < 8 else 110,
            source="unknown" if unknown_session and index == 8 else "vnstock_vnd:KBS",
        )
        for index, day in enumerate(dates)
    ]
    monkeypatch.setattr(
        equity.comparison_service, "get_peers",
        AsyncMock(return_value=SimpleNamespace(peers=[], industry="Technology")),
    )
    db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: rows)
    )))

    response = await equity.get_correlation_matrix("FPT", days=20, top_n=5, db=db)

    assert response.data.returns_count == (7 if unknown_session else 9)
    assert response.data.symbol_last_data_dates["FPT"] == dates[-1]


@pytest.mark.asyncio
async def test_market_top_movers_smoke_returns_data(client, monkeypatch):
    async def fake_top_movers_fetch(*, type: str, index: str, limit: int):
        return [
            {
                "symbol": "VNM",
                "index": index,
                "last_price": 75000,
                "price_change_pct": 1.5,
                "updated_at": "2026-03-14T15:10:00",
            }
        ][:limit]

    async def fake_change_pct_map(_symbols):
        return {}

    async def fake_snapshot_metrics(_symbols):
        return {}

    monkeypatch.setattr(
        "vnibb.api.v1.market.VnstockTopMoversFetcher.fetch",
        fake_top_movers_fetch,
    )
    monkeypatch.setattr("vnibb.api.v1.market._load_change_pct_map", fake_change_pct_map)
    monkeypatch.setattr("vnibb.api.v1.market._load_latest_snapshot_metrics", fake_snapshot_metrics)

    response = await client.get("/api/v1/market/top-movers?type=gainer&index=VNINDEX&limit=1")
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 1
    assert payload["data"][0]["symbol"] == "VNM"
    assert payload["updated_at"].startswith("2026-03-14T15:10:00")


@pytest.mark.asyncio
async def test_market_top_movers_mode_alias_overrides_type(client, monkeypatch):
    async def fake_top_movers_fetch(*, type: str, index: str, limit: int):
        if type == "loser":
            return [
                {
                    "symbol": "VNM",
                    "index": index,
                    "last_price": 70000,
                    "price_change": -1000,
                    "price_change_pct": -1.4,
                }
            ][:limit]
        return []

    async def fake_change_pct_map(_symbols):
        return {}

    async def fake_snapshot_metrics(_symbols):
        return {}

    monkeypatch.setattr(
        "vnibb.api.v1.market.VnstockTopMoversFetcher.fetch",
        fake_top_movers_fetch,
    )
    monkeypatch.setattr("vnibb.api.v1.market._load_change_pct_map", fake_change_pct_map)
    monkeypatch.setattr("vnibb.api.v1.market._load_latest_snapshot_metrics", fake_snapshot_metrics)

    response = await client.get(
        "/api/v1/market/top-movers?type=gainer&mode=losers&index=VNINDEX&limit=1"
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["type"] == "loser"
    assert payload["count"] == 1
    assert payload["data"][0]["symbol"] == "VNM"


@pytest.mark.asyncio
async def test_market_top_movers_gainers_and_losers_diverge_from_same_source_payload(
    client, monkeypatch
):
    async def fake_top_movers_fetch(*, type: str, index: str, limit: int):
        _ = type, index, limit
        return [
            {
                "symbol": "AAA",
                "last_price": 12.0,
                "price_change": 1.2,
                "price_change_pct": 11.0,
            },
            {
                "symbol": "BBB",
                "last_price": 8.5,
                "price_change": -0.9,
                "price_change_pct": -9.6,
            },
            {
                "symbol": "CCC",
                "last_price": 15.0,
                "price_change": 0.3,
                "price_change_pct": 2.0,
            },
        ]

    async def fake_change_pct_map(_symbols):
        return {}

    async def fake_snapshot_metrics(_symbols):
        return {}

    monkeypatch.setattr(
        "vnibb.api.v1.market.VnstockTopMoversFetcher.fetch",
        fake_top_movers_fetch,
    )
    monkeypatch.setattr("vnibb.api.v1.market._load_change_pct_map", fake_change_pct_map)
    monkeypatch.setattr("vnibb.api.v1.market._load_latest_snapshot_metrics", fake_snapshot_metrics)

    gainers_response = await client.get(
        "/api/v1/market/top-movers?type=gainer&index=VNINDEX&limit=2"
    )
    losers_response = await client.get("/api/v1/market/top-movers?type=loser&index=VNINDEX&limit=2")

    assert gainers_response.status_code == 200
    assert losers_response.status_code == 200

    gainers_payload = gainers_response.json()
    losers_payload = losers_response.json()

    assert gainers_payload["data"][0]["symbol"] == "AAA"
    assert losers_payload["data"][0]["symbol"] == "BBB"
    assert gainers_payload["data"][0]["symbol"] != losers_payload["data"][0]["symbol"]
    assert gainers_payload["data"][0]["price_change_pct"] > 0
    assert losers_payload["data"][0]["price_change_pct"] < 0


@pytest.mark.asyncio
async def test_market_breadth_endpoint_returns_dma_and_52_week_stats(client, monkeypatch):
    async def fake_market_rows(limit=1500):
        _ = limit
        return [
            {
                "symbol": "AAA",
                "exchange": "HOSE",
                "price": 10.0,
                "change_pct": 1.1,
                "updated_at": "2026-03-30T15:20:00",
            },
            {
                "symbol": "BBB",
                "exchange": "HOSE",
                "price": 8.0,
                "change_pct": -2.2,
                "updated_at": "2026-03-30T15:20:00",
            },
            {
                "symbol": "CCC",
                "exchange": "HOSE",
                "price": 5.0,
                "change_pct": 0.0,
                "updated_at": "2026-03-30T15:20:00",
            },
            {
                "symbol": "DDD",
                "exchange": "HNX",
                "price": 14.0,
                "change_pct": 0.9,
                "updated_at": "2026-03-30T15:20:00",
            },
        ]

    async def fake_technical_map(_symbols):
        return {
            "AAA": {"sma_20": 9.0, "sma_50": 8.0, "calc_date": "2026-03-30"},
            "BBB": {"sma_20": 10.0, "sma_50": 9.0, "calc_date": "2026-03-30"},
            "CCC": {"sma_20": 4.0, "sma_50": 6.0, "calc_date": "2026-03-30"},
            "DDD": {"sma_20": 12.0, "sma_50": 11.0, "calc_date": "2026-03-30"},
        }

    async def fake_range_map(_symbols):
        return {
            "AAA": {"high_52w": 10.0, "low_52w": 6.5},
            "BBB": {"high_52w": 11.5, "low_52w": 8.0},
            "CCC": {"high_52w": 6.0, "low_52w": 4.5},
            "DDD": {"high_52w": 14.0, "low_52w": 9.0},
        }

    monkeypatch.setattr("vnibb.api.v1.market._fetch_market_screener_rows", fake_market_rows)
    monkeypatch.setattr(
        "vnibb.api.v1.market._load_latest_technical_indicator_map",
        fake_technical_map,
    )
    monkeypatch.setattr("vnibb.api.v1.market._load_52_week_range_map", fake_range_map)

    response = await client.get("/api/v1/market/breadth")
    assert response.status_code == 200
    payload = response.json()

    hose_row = next(item for item in payload["data"] if item["exchange"] == "HOSE")
    hnx_row = next(item for item in payload["data"] if item["exchange"] == "HNX")

    assert hose_row["advancers"] == 1
    assert hose_row["decliners"] == 1
    assert hose_row["unchanged"] == 1
    assert hose_row["ad_ratio"] == 1.0
    assert hose_row["pct_above_sma20"] == pytest.approx(66.7)
    assert hose_row["pct_above_sma50"] == pytest.approx(33.3)
    assert hose_row["new_highs_52w"] == 1
    assert hose_row["new_lows_52w"] == 1

    assert hnx_row["advancers"] == 1
    assert hnx_row["pct_above_sma20"] == 100.0
    assert hnx_row["new_highs_52w"] == 1


@pytest.mark.asyncio
async def test_market_earnings_season_endpoint_ranks_latest_quarter_releases(client, test_db):
    test_db.add_all(
        [
            Stock(symbol="VCI", exchange="HOSE", company_name="Vietcap", short_name="Vietcap"),
            Stock(symbol="VNM", exchange="HOSE", company_name="Vinamilk", short_name="Vinamilk"),
            IncomeStatement(
                id=600,
                symbol="VCI",
                period="2024-Q4",
                period_type="quarter",
                fiscal_year=2024,
                fiscal_quarter=4,
                revenue=1000.0,
                gross_profit=320.0,
                net_income=120.0,
            ),
            IncomeStatement(
                id=601,
                symbol="VCI",
                period="2025-Q4",
                period_type="quarter",
                fiscal_year=2025,
                fiscal_quarter=4,
                revenue=1200.0,
                gross_profit=420.0,
                net_income=180.0,
            ),
            IncomeStatement(
                id=602,
                symbol="VNM",
                period="2024-Q4",
                period_type="quarter",
                fiscal_year=2024,
                fiscal_quarter=4,
                revenue=900.0,
                gross_profit=360.0,
                net_income=150.0,
            ),
            IncomeStatement(
                id=603,
                symbol="VNM",
                period="2025-Q4",
                period_type="quarter",
                fiscal_year=2025,
                fiscal_quarter=4,
                revenue=930.0,
                gross_profit=350.0,
                net_income=140.0,
            ),
        ]
    )
    await test_db.commit()

    response = await client.get("/api/v1/market/earnings-season?limit=5&exchange=HOSE")
    assert response.status_code == 200
    payload = response.json()

    assert payload["season"] == "Q4 2025"
    assert payload["count"] == 2
    assert payload["data"][0]["symbol"] == "VCI"
    assert payload["data"][0]["revenue_yoy"] == pytest.approx(20.0)
    assert payload["data"][0]["earnings_yoy"] == pytest.approx(50.0)
    assert payload["data"][0]["signal"] in {"High Conviction", "Watch"}


@pytest.mark.asyncio
async def test_financial_ratios_endpoint_filters_specific_quarter_periods(client, monkeypatch):
    async def fake_ratio_fetch(_params):
        return [
            FinancialRatioData(symbol="VCI", period="2023-Q1", pe=8.5),
            FinancialRatioData(symbol="VCI", period="2023-Q2", pe=8.8),
            FinancialRatioData(symbol="VCI", period="2024-Q1", pe=9.2),
            FinancialRatioData(symbol="VCI", period="2024-Q2", pe=9.6),
        ]

    monkeypatch.setattr(
        "vnibb.api.v1.equity.VnstockFinancialRatiosFetcher.fetch",
        fake_ratio_fetch,
    )
    monkeypatch.setattr(
        "vnibb.api.v1.equity._load_ratio_statement_support",
        lambda **_kwargs: asyncio.sleep(0, result={"income": [], "balance": [], "cashflow": []}),
    )

    response = await client.get("/api/v1/equity/VCI/ratios?period=Q1")
    assert response.status_code == 200
    payload = response.json()
    periods = [item["period"] for item in payload["data"]]
    assert "Q1-2023" in periods
    assert "Q1-2024" in periods
    assert all(period.startswith("Q1-") for period in periods)


@pytest.mark.asyncio
async def test_financial_ratios_endpoint_reports_ttm_ratios_unsupported(client, monkeypatch):
    """Ratio TTM is unsupported: quarterly rows must not be relabelled or summed into it."""
    async def fake_ratio_fetch(_params):
        return [
            FinancialRatioData(symbol="VCI", period="2024-Q3", pe=8.5, pb=1.2),
            FinancialRatioData(symbol="VCI", period="2024-Q4", pe=9.1, pb=1.4),
        ]

    monkeypatch.setattr(
        "vnibb.api.v1.equity.VnstockFinancialRatiosFetcher.fetch",
        fake_ratio_fetch,
    )

    response = await client.get("/api/v1/equity/VCI/ratios?period=TTM")
    assert response.status_code == 200
    payload = response.json()
    assert payload["data"] == []
    assert "not supported" in (payload.get("error") or "")
    assert payload["meta"]["count"] == 0


@pytest.mark.asyncio
async def test_ratios_period_aliases_fy_year_and_q_quarter_share_one_basis(client, monkeypatch):
    """#106: the public FY/year and Q/quarter aliases must resolve to one canonical basis.

    The provider fixture answers each requested period with that period's own rows, so an
    alias that leaks through as a raw string upstream surfaces as the wrong series (or an
    empty alias), not as a passing assertion.
    """
    requested_periods: list[str] = []

    async def fake_ratio_fetch(params):
        requested_periods.append(params.period)
        if params.period == "year":
            return [
                FinancialRatioData(symbol="VNM", period="2024", pe=12.0, eps=4074.74),
                FinancialRatioData(symbol="VNM", period="2023", pe=11.0, eps=3800.0),
            ]
        return [
            FinancialRatioData(symbol="VNM", period="2024-Q4", pe=13.0),
            FinancialRatioData(symbol="VNM", period="2024-Q3", pe=12.5),
        ]

    monkeypatch.setattr(
        "vnibb.api.v1.equity.VnstockFinancialRatiosFetcher.fetch",
        fake_ratio_fetch,
    )

    async def fake_ratio_statement_support(**_kwargs):
        return {"income": [], "balance": [], "cashflow": []}

    monkeypatch.setattr(
        "vnibb.api.v1.equity._load_ratio_statement_support",
        fake_ratio_statement_support,
    )

    annual = await client.get("/api/v1/equity/VNM/ratios?period=year")
    annual_alias = await client.get("/api/v1/equity/VNM/ratios?period=FY")
    quarterly = await client.get("/api/v1/equity/VNM/ratios?period=quarter")
    quarterly_alias = await client.get("/api/v1/equity/VNM/ratios?period=Q")

    for response in (annual, annual_alias, quarterly, quarterly_alias):
        assert response.status_code == 200
        assert response.json().get("error") is None, response.json()

    assert annual.json()["data"], annual.json()
    assert quarterly.json()["data"], quarterly.json()
    assert annual_alias.json()["data"] == annual.json()["data"]
    assert quarterly_alias.json()["data"] == quarterly.json()["data"]
    assert [row["period"] for row in annual.json()["data"]] == ["2023", "2024"]
    assert [row["period"] for row in quarterly.json()["data"]] == ["Q3-2024", "Q4-2024"]
    # Every alias reached the provider as a canonical period, never as the raw alias.
    assert set(requested_periods) == {"year", "quarter"}


@pytest.mark.asyncio
@pytest.mark.parametrize("certified", [True, False])
async def test_financial_ratios_endpoint_backfills_quarter_rows_from_statement_support(
    client, monkeypatch, certified
):
    async def fake_ratio_fetch(_params):
        return []

    async def fake_get_financials_with_ttm(*, symbol, statement_type, period, limit):
        assert symbol == "VCI"
        assert period == "quarter"
        _ = limit
        basis = ({"source": "fixture", "currency": "VND", "value_unit": "VND", "consolidation_basis": "Consolidated",
                  "flow_basis": "instant" if statement_type == "balance" else "single_quarter",
                  "fiscal_year": 2020, "fiscal_quarter": 1,
                  "unit_metadata": {field: {"unit": "VND", "source_unit": "VND"} for field in {
                      "income": ("revenue", "operating_income", "net_income"),
                      "balance": ("total_assets", "current_assets", "total_liabilities", "current_liabilities", "total_equity", "cash_and_equivalents"),
                      "cashflow": ("operating_cash_flow", "free_cash_flow"),
                  }[statement_type]}}
                 if certified else {})
        if statement_type == "income":
            return [
                FinancialStatementData(
                    symbol="VCI",
                    period="Q1-2020",
                    statement_type="income",
                    **basis,
                    revenue=100.0,
                    operating_income=30.0,
                    net_income=20.0,
                )
            ]
        if statement_type == "balance":
            return [
                FinancialStatementData(
                    symbol="VCI",
                    period="Q1-2020",
                    statement_type="balance",
                    **basis,
                    total_assets=120.0,
                    current_assets=60.0,
                    total_liabilities=60.0,
                    current_liabilities=24.0,
                    total_equity=60.0,
                    cash_and_equivalents=15.0,
                )
            ]
        return [
            FinancialStatementData(
                symbol="VCI",
                period="Q1-2020",
                statement_type="cashflow",
                **basis,
                operating_cash_flow=18.0,
                free_cash_flow=10.0,
            )
        ]

    async def fake_statement_fallback(**_kwargs):
        return []

    async def fake_cross_fill_income_statement_rows(**kwargs):
        return kwargs["rows"]

    monkeypatch.setattr("vnibb.api.v1.equity.VnstockFinancialRatiosFetcher.fetch", fake_ratio_fetch)
    monkeypatch.setattr("vnibb.api.v1.equity.get_financials_with_ttm", fake_get_financials_with_ttm)
    monkeypatch.setattr(
        "vnibb.api.v1.equity._load_financial_statement_fallback", fake_statement_fallback
    )
    monkeypatch.setattr(
        "vnibb.api.v1.equity._cross_fill_income_statement_rows",
        fake_cross_fill_income_statement_rows,
    )

    response = await client.get("/api/v1/equity/VCI/ratios?period=quarter")
    assert response.status_code == 200
    payload = response.json()
    assert payload["meta"]["count"] >= 1
    support_row = next(item for item in payload["data"] if "2020" in item["period"])
    if certified:
        assert support_row["operating_margin"] == pytest.approx(30.0)
        assert support_row["current_ratio"] == pytest.approx(2.5)
    else:
        assert support_row["operating_margin"] is None
        assert support_row["current_ratio"] is None
        assert any(item.get("unavailable_reason") == "unverified_statement_basis"
                   for item in support_row["provider_evidence"])


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [None, "missing_quarterly_source_data", "ttm_calculation_failed"])
async def test_income_statement_ttm_fallback_builds_single_db_row(client, test_db, monkeypatch, reason):
    test_db.add_all(
        [
            IncomeStatement(
                id=900,
                symbol="VNM",
                period="2024-Q1",
                period_type="quarter",
                fiscal_year=2024,
                fiscal_quarter=1,
                revenue=100.0,
                net_income=20.0,
                raw_data={"_financial_lineage": {"value_unit": "VND", "canonical_data": {
                    "symbol": "VNM", "period": "Q1-2024", "fiscal_year": 2024, "fiscal_quarter": 1,
                    "statement_type": "income", "source": "fixture", "currency": "VND", "value_unit": "VND",
                    "consolidation_basis": "Consolidated", "flow_basis": "single_quarter",
                    "unit_metadata": {field: {"unit": "VND", "source_unit": "VND"} for field in ("revenue", "net_income")},
                    "revenue": 100, "net_income": 20}}},
            ),
            IncomeStatement(
                id=901,
                symbol="VNM",
                period="2024-Q2",
                period_type="quarter",
                fiscal_year=2024,
                fiscal_quarter=2,
                revenue=120.0,
                net_income=24.0,
                raw_data={"_financial_lineage": {"value_unit": "VND", "canonical_data": {
                    "symbol": "VNM", "period": "Q2-2024", "fiscal_year": 2024, "fiscal_quarter": 2,
                    "statement_type": "income", "source": "fixture", "currency": "VND", "value_unit": "VND",
                    "consolidation_basis": "Consolidated", "flow_basis": "single_quarter",
                    "unit_metadata": {field: {"unit": "VND", "source_unit": "VND"} for field in ("revenue", "net_income")},
                    "revenue": 120, "net_income": 24}}},
            ),
            IncomeStatement(
                id=902,
                symbol="VNM",
                period="2024-Q3",
                period_type="quarter",
                fiscal_year=2024,
                fiscal_quarter=3,
                revenue=140.0,
                net_income=28.0,
                raw_data={"_financial_lineage": {"value_unit": "VND", "canonical_data": {
                    "symbol": "VNM", "period": "Q3-2024", "fiscal_year": 2024, "fiscal_quarter": 3,
                    "statement_type": "income", "source": "fixture", "currency": "VND", "value_unit": "VND",
                    "consolidation_basis": "Consolidated", "flow_basis": "single_quarter",
                    "unit_metadata": {field: {"unit": "VND", "source_unit": "VND"} for field in ("revenue", "net_income")},
                    "revenue": 140, "net_income": 28}}},
            ),
            IncomeStatement(
                id=903,
                symbol="VNM",
                period="2024-Q4",
                period_type="quarter",
                fiscal_year=2024,
                fiscal_quarter=4,
                revenue=160.0,
                net_income=32.0,
                raw_data={"_financial_lineage": {"value_unit": "VND", "canonical_data": {
                    "symbol": "VNM", "period": "Q4-2024", "fiscal_year": 2024, "fiscal_quarter": 4,
                    "statement_type": "income", "source": "fixture", "currency": "VND", "value_unit": "VND",
                    "consolidation_basis": "Consolidated", "flow_basis": "single_quarter",
                    "unit_metadata": {field: {"unit": "VND", "source_unit": "VND"} for field in ("revenue", "net_income")},
                    "revenue": 160, "net_income": 32}}},
            ),
        ]
    )
    await test_db.commit()

    async def fake_get_financials_with_ttm(*args, **kwargs):
        return [FinancialStatementData(symbol="VNM", period="TTM", statement_type="income",
            unavailable_reason=reason)] if reason else []

    monkeypatch.setattr("vnibb.api.v1.equity.get_financials_with_ttm", fake_get_financials_with_ttm)

    response = await client.get("/api/v1/equity/VNM/income-statement?period=TTM&limit=1")
    assert response.status_code == 200
    payload = response.json()
    assert payload["data"][0]["period"] == "TTM"
    assert payload["data"][0]["revenue"] == pytest.approx(520.0)
    assert payload["data"][0]["net_income"] == pytest.approx(104.0)


@pytest.mark.asyncio
async def test_search_tickers_returns_vn_and_global_matches(client, test_db):
    test_db.add(
        Stock(
            symbol="VCI",
            exchange="HOSE",
            company_name="Vietcap Securities",
            short_name="Vietcap",
            industry="Financial Services",
        )
    )
    await test_db.commit()

    vn_response = await client.get("/api/v1/search/tickers?q=vci")
    assert vn_response.status_code == 200
    vn_payload = vn_response.json()
    assert any(
        item["symbol"] == "VCI" and item["type"] == "vn_stock" for item in vn_payload["results"]
    )

    crypto_response = await client.get("/api/v1/search/tickers?q=btc")
    assert crypto_response.status_code == 200
    crypto_payload = crypto_response.json()
    assert any(
        item["symbol"] == "BTC" and item["type"] == "crypto" for item in crypto_payload["results"]
    )


@pytest.mark.asyncio
async def test_market_top_movers_uses_snapshot_fallback_when_provider_has_no_signal(
    client, monkeypatch
):
    async def fake_top_movers_fetch(*, type: str, index: str, limit: int):
        if type == "volume":
            return [
                {
                    "symbol": "AAA",
                    "index": index,
                    "last_price": 0,
                    "price_change": 0,
                    "price_change_pct": 0,
                    "volume": 0,
                    "value": 0,
                }
            ][:limit]
        return []

    async def fake_change_pct_map(_symbols):
        return {}

    async def fake_snapshot_metrics(_symbols):
        return {}

    async def fake_snapshot_top_movers(index: str, mover_type: str, limit: int):
        return [
            {
                "symbol": "VNM",
                "index": index,
                "last_price": 70500,
                "price_change": 1000,
                "price_change_pct": 1.44,
                "volume": 1200000,
                "value": 84600000000,
                "avg_volume_20d": None,
                "volume_spike_pct": None,
            }
        ][:limit]

    monkeypatch.setattr(
        "vnibb.api.v1.market.VnstockTopMoversFetcher.fetch",
        fake_top_movers_fetch,
    )
    monkeypatch.setattr("vnibb.api.v1.market._load_change_pct_map", fake_change_pct_map)
    monkeypatch.setattr("vnibb.api.v1.market._load_latest_snapshot_metrics", fake_snapshot_metrics)
    monkeypatch.setattr("vnibb.api.v1.market._build_snapshot_top_movers", fake_snapshot_top_movers)

    response = await client.get("/api/v1/market/top-movers?type=gainer&index=VNINDEX&limit=1")
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 1
    assert payload["data"][0]["symbol"] == "VNM"
    assert "snapshot-derived fallback" in (payload.get("error") or "")


@pytest.mark.asyncio
async def test_market_sector_performance_smoke_returns_data(client, monkeypatch):
    async def fake_screener_fetch(_params):
        return [{"symbol": "VNM", "price": 75000, "change_pct": 1.2}]

    async def fake_sector_performance(_rows):
        brief = StockBrief(symbol="VNM", price=75000, change_pct=1.2)
        return [
            SectorPerformance(
                sector_id="consumer_staples",
                sector_name="Consumer Staples",
                sector_name_en="Consumer Staples",
                change_pct=1.2,
                top_gainer=brief,
                top_loser=brief,
                total_stocks=1,
                stocks=[brief],
            )
        ]

    monkeypatch.setattr(
        "vnibb.api.v1.market.VnstockScreenerFetcher.fetch",
        fake_screener_fetch,
    )
    monkeypatch.setattr(
        "vnibb.api.v1.market.SectorService.calculate_sector_performance",
        fake_sector_performance,
    )

    response = await client.get("/api/v1/market/sector-performance")
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 1
    assert payload["data"][0]["sectorId"] == "consumer_staples"


@pytest.mark.asyncio
async def test_market_sector_performance_filters_empty_by_default(client, monkeypatch):
    async def fake_screener_fetch(_params):
        return [{"symbol": "VNM", "price": 75000, "change_pct": 1.2}]

    async def fake_sector_performance(_rows):
        brief = StockBrief(symbol="VNM", price=75000, change_pct=1.2)
        empty = SectorPerformance(
            sector_id="utilities",
            sector_name="Utilities",
            sector_name_en="Utilities",
            change_pct=0.0,
            top_gainer=None,
            top_loser=None,
            total_stocks=0,
            stocks=[],
        )
        non_empty = SectorPerformance(
            sector_id="consumer_staples",
            sector_name="Consumer Staples",
            sector_name_en="Consumer Staples",
            change_pct=1.2,
            top_gainer=brief,
            top_loser=brief,
            total_stocks=1,
            stocks=[brief],
        )
        return [empty, non_empty]

    monkeypatch.setattr(
        "vnibb.api.v1.market.VnstockScreenerFetcher.fetch",
        fake_screener_fetch,
    )
    monkeypatch.setattr(
        "vnibb.api.v1.market.SectorService.calculate_sector_performance",
        fake_sector_performance,
    )

    response = await client.get("/api/v1/market/sector-performance")
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 1
    assert payload["data"][0]["sectorId"] == "consumer_staples"

    include_empty_response = await client.get(
        "/api/v1/market/sector-performance?include_empty=true"
    )
    assert include_empty_response.status_code == 200
    include_empty_payload = include_empty_response.json()
    assert include_empty_payload["count"] == 2


@pytest.mark.asyncio
async def test_market_sector_performance_cached_rows_use_extended_metrics_and_metadata(
    client,
    monkeypatch,
):
    captured = {}

    async def fake_cache_fetch(self, symbol=None, source=None, allow_stale=True):
        snapshot = SimpleNamespace(
            symbol="VCB",
            price=87500,
            exchange="HOSE",
            industry=None,
            extended_metrics={"change_1d": 1.25},
        )
        return SimpleNamespace(data=[snapshot], hit=True, is_stale=False, cached_at=None)

    async def fake_stock_metadata(_symbols):
        return {
            "VCB": {
                "exchange": "HOSE",
                "industry": "Ngân hàng",
                "sector": "Ngân hàng",
            }
        }

    async def fake_change_pct_map(_symbols):
        return {}

    async def fake_sector_performance(rows):
        captured["rows"] = rows
        brief = StockBrief(symbol="VCB", price=87500, change_pct=1.25)
        return [
            SectorPerformance(
                sector_id="banking",
                sector_name="Ngân hàng",
                sector_name_en="Banking",
                change_pct=1.25,
                top_gainer=brief,
                top_loser=brief,
                total_stocks=1,
                stocks=[brief],
            )
        ]

    monkeypatch.setattr("vnibb.api.v1.market.CacheManager.get_screener_data", fake_cache_fetch)
    monkeypatch.setattr("vnibb.api.v1.market._load_stock_metadata", fake_stock_metadata)
    monkeypatch.setattr("vnibb.api.v1.market._load_change_pct_map", fake_change_pct_map)
    monkeypatch.setattr(
        "vnibb.api.v1.market.SectorService.calculate_sector_performance",
        fake_sector_performance,
    )

    response = await client.get("/api/v1/market/sector-performance")
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 1
    assert payload["data"][0]["sectorId"] == "banking"
    assert captured["rows"][0]["change_pct"] == 1.25
    assert captured["rows"][0]["industry_name"] == "Ngân hàng"


@pytest.mark.asyncio
async def test_market_world_indices_smoke_returns_data(client, monkeypatch):
    async def fake_yahoo_world_indices(limit: int):
        return []

    async def fake_market_overview(_params):
        return [
            MarketIndexData(index_name=name, current_value=1234.5, change=10.0, change_pct=0.8)
            for name in ("VN-INDEX", "HNX-INDEX")
        ]

    monkeypatch.setattr("vnibb.api.v1.market._fetch_yahoo_world_indices", fake_yahoo_world_indices)
    monkeypatch.setattr(
        "vnibb.api.v1.market.VnstockMarketOverviewFetcher.fetch",
        fake_market_overview,
    )

    response = await client.get("/api/v1/market/world-indices?limit=2")
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 2
    assert payload["data"][0]["value"] == 1234.5
    assert payload["source"] == "vnstock:market_overview_fallback"
    assert payload["error"] == "Global index feed unavailable, using VN market index fallback"


@pytest.mark.asyncio
async def test_market_world_indices_use_yahoo_fallback_when_available(client, monkeypatch):
    async def fake_yahoo_world_indices(limit: int):
        return [
            {
                "symbol": "^GSPC",
                "name": "S&P 500",
                "value": 5200.5,
                "change": 35.2,
                "change_pct": 0.68,
                "updated_at": "2026-03-31T21:00:00",
            }
        ]

    monkeypatch.setattr("vnibb.api.v1.market._fetch_yahoo_world_indices", fake_yahoo_world_indices)

    response = await client.get("/api/v1/market/world-indices?limit=1")
    assert response.status_code == 200
    payload = response.json()
    assert payload["source"] == "yahoo_finance:world_indices"
    assert payload["data"][0]["symbol"] == "^GSPC"


@pytest.mark.asyncio
async def test_market_forex_rates_smoke_returns_data(client, monkeypatch):
    class FakeFrame:
        def __init__(self, rows):
            self._rows = rows
            self.index = [0]

        def to_dict(self, orient: str):
            assert orient == "records"
            return self._rows

    class Retail:
        def exchange_rate(self):
            return FakeFrame(
                [
                    {
                        "currency_code": "USD",
                        "currency_name": "US DOLLAR",
                        "buy_cash": 24500.0,
                        "buy_transfer": 24520.0,
                        "sell": 24860.0,
                        "date": "2026-02-15",
                    }
                ]
            )

    monkeypatch.setattr(
        "vnibb.providers.vnstock.runtime.import_vnstock_symbol", lambda name: (Retail, "vnstock")
    )

    response = await client.get("/api/v1/market/forex-rates?limit=1")
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 1
    assert payload["data"][0]["currency_code"] == "USD"
    assert payload["data"][0]["buy_transfer"] == 24520.0


@pytest.mark.asyncio
async def test_market_commodities_reports_removed_gold_helpers(client, monkeypatch):
    async def fake_yahoo_commodities(limit: int):
        return []

    monkeypatch.setattr("vnibb.api.v1.market._fetch_yahoo_commodities", fake_yahoo_commodities)

    response = await client.get("/api/v1/market/commodities?limit=1")
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 0
    assert payload["data"] == []
    assert payload["error"] == "gold price helpers unavailable"


@pytest.mark.asyncio
async def test_market_commodities_use_yahoo_fallback_when_available(client, monkeypatch):
    async def fake_yahoo_commodities(limit: int):
        return [
            {
                "source": "Yahoo Finance",
                "name": "Gold Futures",
                "symbol": "GC=F",
                "buy_price": 2350.5,
                "sell_price": 2350.5,
                "reference_price": 2338.2,
                "time": "2026-03-31T21:00:00",
            }
        ]

    monkeypatch.setattr("vnibb.api.v1.market._fetch_yahoo_commodities", fake_yahoo_commodities)

    response = await client.get("/api/v1/market/commodities?limit=1")
    assert response.status_code == 200
    payload = response.json()
    assert payload["source"] == "yahoo_finance:commodities"
    assert payload["data"][0]["symbol"] == "GC=F"


@pytest.mark.asyncio
async def test_health_basic_returns_200(client):
    """RED: /health/ (basic) returns 200 with status and db fields."""
    response = await client.get("/health/")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert "db" in payload
    assert "version" in payload


@pytest.mark.asyncio
async def test_health_detailed_returns_200(client):
    """RED: /health/detailed returns 200 with components shape."""
    response = await client.get("/health/detailed")
    assert response.status_code == 200
    payload = response.json()
    assert "components" in payload
    assert "database" in payload["components"]
    assert "status" in payload


@pytest.mark.asyncio
async def test_request_timeout_middleware_returns_504(client, monkeypatch):
    monkeypatch.setattr("vnibb.core.config.settings.api_request_timeout_seconds", 0.01)

    async def fake_yahoo_world_indices(limit: int):
        await asyncio.sleep(0.05)
        return []

    monkeypatch.setattr("vnibb.api.v1.market._fetch_yahoo_world_indices", fake_yahoo_world_indices)

    response = await client.get("/api/v1/market/world-indices?limit=1")
    assert response.status_code == 504
    payload = response.json()
    assert payload["error"] is True
    assert payload["code"] == "REQUEST_TIMEOUT"


# ── BUG-07: Freshness endpoint tests ──────────────────────────────────────


@pytest.mark.asyncio
async def test_market_freshness_returns_200(client, test_db):
    """RED: /api/v1/market/freshness returns 200 with proper response shape."""
    from datetime import date as dt_date

    test_db.add(Stock(id=1, symbol="VNM", exchange="HOSE", company_name="Vinamilk"))
    test_db.add(
        StockPrice(
            id=1,
            stock_id=1,
            symbol="VNM",
            time=dt_date(2026, 6, 27),
            open=62.0,
            high=63.0,
            low=61.5,
            close=62.5,
            volume=1_000_000,
            interval="1D",
            source="vnstock",
        )
    )
    await test_db.commit()

    response = await client.get("/api/v1/market/freshness")
    assert response.status_code == 200
    payload = response.json()
    assert "timestamp" in payload
    assert "overall" in payload
    assert "buckets" in payload
    assert len(payload["buckets"]) == 3


@pytest.mark.asyncio
async def test_market_freshness_uses_latest_fully_settled_foreign_date(client, test_db):
    settled_date = date.today() - timedelta(days=1)
    partial_date = date.today()
    test_db.add_all(
        [
            completed_foreign_sync(settled_date),
            completed_foreign_sync(partial_date, success=1, total=2),
            ForeignTrading(id=790, symbol="FPT", trade_date=settled_date, net_volume=100),
            ForeignTrading(id=791, symbol="VNM", trade_date=partial_date, net_volume=200),
        ]
    )
    await test_db.commit()

    response = await client.get("/api/v1/market/freshness")

    assert response.status_code == 200
    foreign_bucket = next(
        bucket for bucket in response.json()["buckets"] if bucket["label"] == "Foreign trading"
    )
    assert foreign_bucket["last_data_date"] == settled_date.isoformat()
    # Legacy date field = latest usable row (every row here carries a value);
    # the unrestricted maximum is the additive field.
    assert foreign_bucket["raw_last_data_date"] == partial_date.isoformat()
    assert foreign_bucket["latest_raw_data_date"] == partial_date.isoformat()
    assert foreign_bucket["usable_last_data_date"] == partial_date.isoformat()
    assert foreign_bucket["settled_last_data_date"] == settled_date.isoformat()
    assert foreign_bucket["reason"] == "latest_sync_unsettled"
    # A validated date exists, so only the newer raw rows are named, and the
    # claim is scoped to the bounded receipt evidence that was examined.
    assert foreign_bucket["detail"] == (
        "Newer raw rows were not validated by the evidence examined;"
        " no continuity is implied."
    )
    assert foreign_bucket["status"] == "fresh"
    assert foreign_bucket["timestamp_basis"] == "trade_date"
    assert foreign_bucket["scope"] == "validated_trade_dates"
    assert foreign_bucket["fetched_at"] is None

    settings_response = await client.get("/api/v1/market/data-sources/freshness")
    assert settings_response.status_code == 200
    foreign_source = next(
        source for source in settings_response.json()["sources"]
        if source["key"] == "foreign_trading"
    )
    assert foreign_source["timestamp_basis"] == "trade_date"
    assert foreign_source["scope"] == "raw_stored_rows"
    assert foreign_source["fetched_at"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("receipts", ["outside-window", "empty"])
async def test_market_freshness_foreign_detail_claims_only_examined_evidence(
    client, test_db, receipts
):
    """A bounded receipt search never asserts that validation is globally absent."""
    raw_only = date(2026, 1, 5)
    rows = [ForeignTrading(id=1, symbol="VNM", trade_date=raw_only, net_volume=100)]
    if receipts == "outside-window":
        # The only receipt that would validate the raw row is the 101st most
        # recent, one past the 100-receipt search, so it is never examined.
        rows.append(completed_foreign_sync(raw_only))
        rows.extend(
            completed_foreign_sync(date(2026, 1, 6) + timedelta(days=offset))
            for offset in range(100)
        )
    test_db.add_all(rows)
    await test_db.commit()

    response = await client.get("/api/v1/market/freshness")
    assert response.status_code == 200
    foreign_bucket = next(
        bucket for bucket in response.json()["buckets"] if bucket["label"] == "Foreign trading"
    )
    assert foreign_bucket["last_data_date"] is None
    assert foreign_bucket["raw_last_data_date"] == raw_only.isoformat()
    assert foreign_bucket["latest_raw_data_date"] == raw_only.isoformat()
    assert foreign_bucket["reason"] == "latest_sync_unsettled"
    assert foreign_bucket["detail"] == (
        "No validated observation date was found in the evidence examined;"
        " no continuity is implied."
    )
    assert foreign_bucket["status"] == "unknown"
    assert foreign_bucket["age_days"] is None
    assert foreign_bucket["age_basis"] is None

    settings_response = await client.get("/api/v1/market/data-sources/freshness")
    assert settings_response.status_code == 200
    foreign_source = next(
        source for source in settings_response.json()["sources"]
        if source["key"] == "foreign_trading"
    )
    assert foreign_source["reason"] == "awaiting_settlement_validation"
    assert foreign_source["validated_last_updated"] is None
    assert foreign_source["usable_last_updated"] == raw_only.isoformat()
    assert foreign_source["raw_last_updated"] == raw_only.isoformat()


@pytest.mark.asyncio
async def test_market_freshness_bucket_shapes(client, test_db):
    """RED: Each bucket has label, status, age_days, last_data_date, detail."""
    from datetime import date as dt_date

    test_db.add(Stock(id=1, symbol="VNM", exchange="HOSE", company_name="Vinamilk"))
    test_db.add(
        StockPrice(
            id=1,
            stock_id=1,
            symbol="VNM",
            time=dt_date(2026, 6, 27),
            open=62.0,
            high=63.0,
            low=61.5,
            close=62.5,
            volume=1_000_000,
            interval="1D",
            source="vnstock",
        )
    )
    await test_db.commit()

    response = await client.get("/api/v1/market/freshness")
    assert response.status_code == 200
    payload = response.json()

    for bucket in payload["buckets"]:
        assert "label" in bucket
        assert "status" in bucket
        assert "age_days" in bucket or bucket["age_days"] is None
        # The additive unit field is always present; a claimed unit requires a
        # measured age.
        assert "age_basis" in bucket
        assert (bucket["age_basis"] is None) == (bucket["age_days"] is None)
        assert bucket["age_basis"] in {None, "market_sessions", "calendar_days"}
        assert "last_data_date" in bucket or bucket["last_data_date"] is None
        assert "detail" in bucket
        assert "timestamp_basis" in bucket
        assert "scope" in bucket
        assert "fetched_at" in bucket


@pytest.mark.asyncio
@pytest.mark.parametrize("publication_age", [None, 17], ids=["unknown-date", "old-date"])
async def test_market_freshness_news_never_substitutes_recent_crawl_for_publication(
    client, test_db, publication_age
):
    fetched_at = datetime.combine(date.today(), datetime.min.time())
    published_at = (
        fetched_at - timedelta(days=publication_age)
        if publication_age is not None
        else None
    )
    test_db.add(
        MarketNews(
            id=1,
            source="test",
            title="Recently crawled article",
            published_date=published_at,
            crawled_at=fetched_at,
        )
    )
    await test_db.commit()

    banner_response = await client.get("/api/v1/market/freshness")
    settings_response = await client.get("/api/v1/market/data-sources/freshness")
    assert banner_response.status_code == 200
    assert settings_response.status_code == 200
    bucket = next(
        item for item in banner_response.json()["buckets"]
        if item["label"] == "Market news"
    )
    source = next(
        item for item in settings_response.json()["sources"]
        if item["key"] == "market_news"
    )

    assert bucket["last_data_date"] == (
        published_at.date().isoformat() if published_at is not None else None
    )
    assert source["last_updated"] == (
        published_at.isoformat() if published_at is not None else None
    )
    for item in (bucket, source):
        assert item["age_days"] == publication_age
        # Whole Vietnam days, not sessions: a publication date is wall-clock.
        assert item["age_basis"] == (None if publication_age is None else "calendar_days")
        assert item["status"] == ("unknown" if publication_age is None else "critical")
        assert item["timestamp_basis"] == "published_date"
        assert item["scope"] == "published_articles"
        assert item["fetched_at"] == fetched_at.isoformat()


@pytest.mark.asyncio
async def test_data_sources_freshness_exposes_timestamp_basis_and_scope(client):
    response = await client.get("/api/v1/market/data-sources/freshness")
    assert response.status_code == 200
    expected = {
        "daily_prices": ("time", "daily_observations"),
        "foreign_trading": ("trade_date", "raw_stored_rows"),
        "market_news": ("published_date", "published_articles"),
        "company_news": ("published_date", "published_articles"),
        "financial_ratios": ("updated_at", "sync_storage_timestamps"),
        "rs_rating": ("snapshot_date", "stored_snapshots"),
        "screener_snapshot": ("snapshot_date", "stored_snapshots"),
        "company_events": ("event_date", "scheduled_events"),
        "shareholders": ("updated_at", "sync_storage_timestamps"),
    }
    sources = response.json()["sources"]
    assert {item["key"] for item in sources} == set(expected)
    for item in sources:
        assert (item["timestamp_basis"], item["scope"]) == expected[item["key"]]
        assert item["last_updated"] is None
        assert item["age_days"] is None
        assert item["age_basis"] is None
        assert item["status"] == "unknown"
        assert item["fetched_at"] is None


@pytest.mark.asyncio
async def test_price_board_rejects_invalid_or_more_than_fifty_symbols(client):
    over_limit = ",".join(f"S{index}" for index in range(51))

    assert (await client.get(f"/api/v1/trading/price-board?symbols={over_limit}")).status_code == 400
    assert (await client.get("/api/v1/trading/price-board?symbols=VNM,NOT-VALID")).status_code == 400


def completed_foreign_sync(
    trade_date: date,
    success: int = 1,
    errors: int = 0,
    total: int | None = None,
) -> SyncStatus:
    completed_at = datetime.combine(trade_date, datetime.min.time()) + timedelta(hours=9, minutes=20)
    return SyncStatus(
        sync_type="daily_trading",
        started_at=completed_at - timedelta(minutes=20),
        completed_at=completed_at,
        success_count=success,
        error_count=errors,
        status="completed",
        additional_data={
            "trade_date": trade_date.isoformat(),
            "stage_stats": {
                "foreign_trading": {
                    "success": success,
                    "errors": errors,
                    "total": success + errors if total is None else total,
                }
            },
        },
    )


@pytest.mark.asyncio
async def test_foreign_flow_leaderboard_empty_response_discloses_requested_contract(client):
    response = await client.get(
        "/api/v1/market/foreign-flow-leaderboard?metric=net_value&window=20D"
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["trade_date"] is None
    assert payload["requested_metric"] == "net_value"
    assert payload["requested_window"] == "20D"
    assert payload["metric_unit"] == "provider_native_value"
    assert payload["window_coverage"] == "0/20 settlement dates"
    assert payload["settlement_dates"] == []
    assert payload["available_fields"] == []
    assert payload["symbols_covered"] == 0
    assert payload["symbols_unavailable"] == 0
    assert payload["top_net_buy"] == []
    assert payload["top_net_sell"] == []


@pytest.mark.asyncio
async def test_foreign_flow_leaderboard_uses_one_latest_date_and_reports_coverage(client, test_db):
    test_db.add_all(
        [
            completed_foreign_sync(date(2026, 1, 2), success=4),
            ForeignTrading(id=801, symbol="OLD", trade_date=date(2026, 1, 1), net_volume=9_999),
            ForeignTrading(id=802, symbol="BUY", trade_date=date(2026, 1, 2), net_volume=300),
            ForeignTrading(id=803, symbol="SELL", trade_date=date(2026, 1, 2), net_volume=-200),
            ForeignTrading(id=804, symbol="FLAT", trade_date=date(2026, 1, 2), net_volume=0),
            ForeignTrading(
                id=805,
                symbol="UNKNOWN",
                trade_date=date(2026, 1, 2),
                buy_volume=100,
                net_volume=None,
            ),
        ]
    )
    await test_db.commit()

    response = await client.get("/api/v1/market/foreign-flow-leaderboard?limit=1")

    assert response.status_code == 200
    payload = response.json()
    assert payload["trade_date"] == "2026-01-02"
    assert payload["requested_metric"] == "net_volume"
    assert payload["requested_window"] == "1D"
    assert payload["metric_unit"] == "shares"
    assert payload["available_settlement_dates"] == 1
    assert payload["window_coverage"] == "1/1 settlement dates"
    assert payload["settlement_dates"] == ["2026-01-02"]
    assert payload["top_net_buy"] == [
        {
            "symbol": "BUY",
            "net_volume": 300,
            "net_value": None,
            "observations": 1,
            "settlement_dates": ["2026-01-02"],
        }
    ]
    assert payload["top_net_sell"] == [
        {
            "symbol": "SELL",
            "net_volume": -200,
            "net_value": None,
            "observations": 1,
            "settlement_dates": ["2026-01-02"],
        }
    ]
    assert payload["breadth"] == {"positive": 1, "negative": 1, "flat": 1}
    assert payload["universe_symbols"] == 4
    assert payload["symbols_covered"] == 3
    assert payload["symbols_unavailable"] == 1
    assert payload["available_fields"] == ["net_volume"]
    assert payload["source"] == "VNIBB stored foreign_trading"
    assert payload["source_precedence"] == ["completed daily_trading sync", "foreign_trading.net_volume"]
    assert payload["freshness"] == "Settlement end 2026-01-02"
    assert payload["fallback_used"] is False


@pytest.mark.asyncio
async def test_foreign_flow_leaderboard_excludes_partial_completed_sync(client, test_db):
    test_db.add_all(
        [
            completed_foreign_sync(date(2026, 1, 1)),
            completed_foreign_sync(date(2026, 1, 2), success=1, total=2),
            ForeignTrading(id=810, symbol="FPT", trade_date=date(2026, 1, 1), net_volume=100),
            ForeignTrading(id=811, symbol="VNM", trade_date=date(2026, 1, 2), net_volume=200),
        ]
    )
    await test_db.commit()

    response = await client.get("/api/v1/market/foreign-flow-leaderboard")

    assert response.status_code == 200
    payload = response.json()
    assert payload["trade_date"] == "2026-01-01"
    assert payload["settlement_dates"] == ["2026-01-01"]
    assert payload["top_net_buy"][0]["symbol"] == "FPT"


@pytest.mark.asyncio
async def test_foreign_flow_leaderboard_ranks_complete_net_value_window(client, test_db):
    settlement_dates = [date(2026, 1, day) for day in range(1, 7)]
    rows = [completed_foreign_sync(settlement_date, success=5) for settlement_date in settlement_dates]
    next_id = 820
    for settlement_date in settlement_dates:
        for symbol, net_volume, net_value in (
            ("BUY", -100, 10.0),
            ("SELL", 100, -5.0),
            ("FLAT", 50, 0.0),
        ):
            rows.append(
                ForeignTrading(
                    id=next_id,
                    symbol=symbol,
                    trade_date=settlement_date,
                    net_volume=net_volume,
                    net_value=net_value,
                )
            )
            next_id += 1
    rows.extend(
        [
            completed_foreign_sync(date(2026, 1, 7)),
            ForeignTrading(
                id=next_id,
                symbol="INCOMPLETE",
                trade_date=settlement_dates[-1],
                net_volume=999,
                net_value=999.0,
            ),
            ForeignTrading(
                id=next_id + 1,
                symbol="NO_VALUE",
                trade_date=settlement_dates[-1],
                net_volume=999,
                net_value=None,
            ),
            ForeignTrading(
                id=next_id + 2,
                symbol="VOLUME_ONLY_DATE",
                trade_date=date(2026, 1, 7),
                net_volume=999,
                net_value=None,
            ),
        ]
    )
    test_db.add_all(rows)
    await test_db.commit()

    response = await client.get(
        "/api/v1/market/foreign-flow-leaderboard?metric=net_value&window=5D&limit=10"
    )

    assert response.status_code == 200
    payload = response.json()
    expected_dates = [f"2026-01-0{day}" for day in range(6, 1, -1)]
    assert payload["trade_date"] == "2026-01-06"
    assert payload["requested_metric"] == "net_value"
    assert payload["requested_window"] == "5D"
    assert payload["metric_unit"] == "provider_native_value"
    assert payload["available_settlement_dates"] == 5
    assert payload["window_coverage"] == "5/5 settlement dates"
    assert payload["settlement_dates"] == expected_dates
    assert payload["available_fields"] == ["net_volume", "net_value"]
    assert payload["universe_symbols"] == 5
    assert payload["symbols_covered"] == 3
    assert payload["symbols_unavailable"] == 2
    assert payload["breadth"] == {"positive": 1, "negative": 1, "flat": 1}
    assert payload["top_net_buy"] == [
        {
            "symbol": "BUY",
            "net_volume": -500,
            "net_value": 50.0,
            "observations": 5,
            "settlement_dates": expected_dates,
        }
    ]
    assert payload["top_net_sell"] == [
        {
            "symbol": "SELL",
            "net_volume": 500,
            "net_value": -25.0,
            "observations": 5,
            "settlement_dates": expected_dates,
        }
    ]


@pytest.mark.asyncio
async def test_foreign_flow_leaderboard_discloses_partial_window_and_validates_controls(client, test_db):
    test_db.add_all(
        [
            completed_foreign_sync(date(2026, 1, 1)),
            completed_foreign_sync(date(2026, 1, 2)),
            ForeignTrading(id=880, symbol="BUY", trade_date=date(2026, 1, 1), net_volume=10),
            ForeignTrading(id=881, symbol="BUY", trade_date=date(2026, 1, 2), net_volume=20),
        ]
    )
    await test_db.commit()

    response = await client.get(
        "/api/v1/market/foreign-flow-leaderboard?metric=net_volume&window=20D"
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["window_coverage"] == "2/20 settlement dates"
    assert payload["available_settlement_dates"] == 2
    assert payload["top_net_buy"][0]["net_volume"] == 30
    assert (
        await client.get("/api/v1/market/foreign-flow-leaderboard?metric=ownership")
    ).status_code == 422
    assert (
        await client.get("/api/v1/market/foreign-flow-leaderboard?window=3D")
    ).status_code == 422


@pytest.mark.asyncio
async def test_flow_coverage_excludes_buy_volume_only_rows(client, test_db):
    trade_date = date.today()
    test_db.add_all(
        [
            OrderFlowDaily(
                id=806,
                symbol="BUYONLY",
                trade_date=trade_date,
                buy_volume=100,
            ),
            OrderFlowDaily(
                id=807,
                symbol="PROVEN",
                trade_date=trade_date,
                coverage={"scope": "full_session", "completed_session": True},
                buy_volume=100,
                sell_volume=80,
                proprietary_net_volume=5,
            ),
            ForeignTrading(
                id=807,
                symbol="PROVEN",
                trade_date=trade_date,
                net_volume=15,
            ),
        ]
    )
    await test_db.commit()

    response = await client.get("/api/v1/market/flow-coverage?days=7")

    assert response.status_code == 200
    payload = response.json()
    assert payload["data"] == [{"symbol": "PROVEN", "days_with_buckets": 1}]
    assert payload["symbols_unavailable"] == 1


@pytest.mark.asyncio
async def test_flow_coverage_accepts_order_flow_foreign_net_volume_without_foreign_trading(client, test_db):
    trade_date = date.today()
    test_db.add(
        OrderFlowDaily(
            id=808,
            symbol="DIRECT",
            trade_date=trade_date,
            coverage={"scope": "full_session", "completed_session": True},
            buy_volume=100,
            sell_volume=80,
            foreign_net_volume=15,
            proprietary_net_volume=5,
        )
    )
    await test_db.commit()

    response = await client.get("/api/v1/market/flow-coverage?days=7")

    assert response.status_code == 200
    assert response.json()["data"] == [{"symbol": "DIRECT", "days_with_buckets": 1}]


@pytest.mark.asyncio
async def test_flow_coverage_accepts_foreign_trading_when_order_flow_has_no_foreign_net_volume(
    client, test_db
):
    trade_date = date.today()
    test_db.add_all(
        [
            OrderFlowDaily(
                id=809,
                symbol="FOREIGN",
                trade_date=trade_date,
                coverage={"scope": "full_session", "completed_session": True},
                buy_volume=100,
                sell_volume=80,
                proprietary_net_volume=5,
            ),
            ForeignTrading(id=809, symbol="FOREIGN", trade_date=trade_date, net_volume=15),
        ]
    )
    await test_db.commit()

    response = await client.get("/api/v1/market/flow-coverage?days=7")

    assert response.status_code == 200
    assert response.json()["data"] == [{"symbol": "FOREIGN", "days_with_buckets": 1}]


@pytest.mark.asyncio
async def test_flow_coverage_counts_duplicate_foreign_sources_once(client, test_db):
    trade_date = date.today()
    test_db.add_all(
        [
            OrderFlowDaily(
                id=810,
                symbol="DUPLICATE",
                trade_date=trade_date,
                coverage={"scope": "full_session", "completed_session": True},
                buy_volume=100,
                sell_volume=80,
                foreign_net_volume=15,
                proprietary_net_volume=5,
            ),
            ForeignTrading(id=810, symbol="DUPLICATE", trade_date=trade_date, net_volume=999),
        ]
    )
    await test_db.commit()

    response = await client.get("/api/v1/market/flow-coverage?days=7")

    assert response.status_code == 200
    assert response.json()["data"] == [{"symbol": "DUPLICATE", "days_with_buckets": 1}]


@pytest.mark.asyncio
async def test_flow_coverage_marks_rows_without_proven_foreign_bucket_unavailable(client, test_db):
    trade_date = date.today()
    test_db.add(
        OrderFlowDaily(
            id=811,
            symbol="UNAVAILABLE",
            trade_date=trade_date,
            buy_volume=100,
            sell_volume=80,
            proprietary_net_volume=5,
        )
    )
    await test_db.commit()

    response = await client.get("/api/v1/market/flow-coverage?days=7")

    assert response.status_code == 200
    assert response.json()["data"] == []
    assert response.json()["symbols_unavailable"] == 1


@pytest.mark.asyncio
async def test_market_freshness_overall_fresh_when_all_recent(client, test_db):
    """RED: overall is 'fresh' when all buckets are within 1 day."""
    from datetime import date as dt_date
    from datetime import datetime

    today = dt_date.today()
    now = datetime.now()

    test_db.add(Stock(id=1, symbol="VNM", exchange="HOSE", company_name="Vinamilk"))
    test_db.add(
        StockPrice(
            id=1,
            stock_id=1,
            symbol="VNM",
            time=today,
            open=62.0,
            high=63.0,
            low=61.5,
            close=62.5,
            volume=1_000_000,
            interval="1D",
            source="vnstock",
        )
    )
    test_db.add_all(
        [
            completed_foreign_sync(today),
            ForeignTrading(
                id=1,
                symbol="VNM",
                trade_date=today,
                buy_volume=100_000,
                sell_volume=80_000,
                net_volume=20_000,
            ),
        ]
    )
    test_db.add(
        MarketNews(
            id=1,
            source="test",
            title="Test news",
            published_date=now,
            crawled_at=now,
        )
    )
    await test_db.commit()

    response = await client.get("/api/v1/market/freshness")
    assert response.status_code == 200
    payload = response.json()
    assert payload["overall"] == "fresh"


@pytest.mark.asyncio
async def test_market_freshness_overall_stale_when_one_old(client, test_db):
    """RED: overall is 'stale' when one bucket is >2 days old."""
    from datetime import date as dt_date

    test_db.add(Stock(id=1, symbol="VNM", exchange="HOSE", company_name="Vinamilk"))
    test_db.add(
        StockPrice(
            id=1,
            stock_id=1,
            symbol="VNM",
            time=dt_date(2026, 6, 20),
            open=62.0,
            high=63.0,
            low=61.5,
            close=62.5,
            volume=1_000_000,
            interval="1D",
            source="vnstock",
        )
    )
    await test_db.commit()

    response = await client.get("/api/v1/market/freshness")
    assert response.status_code == 200
    payload = response.json()
    assert payload["overall"] in ("stale", "critical")


@pytest.mark.asyncio
async def test_market_freshness_overall_critical_when_very_old(client, test_db):
    """RED: overall is 'critical' when data is >7 days old."""
    from datetime import date as dt_date

    test_db.add(Stock(id=1, symbol="VNM", exchange="HOSE", company_name="Vinamilk"))
    test_db.add(
        StockPrice(
            id=1,
            stock_id=1,
            symbol="VNM",
            time=dt_date(2026, 6, 1),
            open=62.0,
            high=63.0,
            low=61.5,
            close=62.5,
            volume=1_000_000,
            interval="1D",
            source="vnstock",
        )
    )
    await test_db.commit()

    response = await client.get("/api/v1/market/freshness")
    assert response.status_code == 200
    payload = response.json()
    assert payload["overall"] == "critical"


@pytest.mark.asyncio
async def test_market_freshness_returns_timestamp_field(client, test_db):
    """RED: response has a valid ISO timestamp."""
    from datetime import date as dt_date

    test_db.add(Stock(id=1, symbol="VNM", exchange="HOSE", company_name="Vinamilk"))
    test_db.add(
        StockPrice(
            id=1,
            stock_id=1,
            symbol="VNM",
            time=dt_date(2026, 6, 27),
            open=62.0,
            high=63.0,
            low=61.5,
            close=62.5,
            volume=1_000_000,
            interval="1D",
            source="vnstock",
        )
    )
    await test_db.commit()

    response = await client.get("/api/v1/market/freshness")
    assert response.status_code == 200
    payload = response.json()
    assert isinstance(payload["timestamp"], str)
    assert "T" in payload["timestamp"]


# ── _classify_age unit tests ──────────────────────────────────────────────


@pytest.mark.parametrize(
    "days,stale_threshold,critical_threshold,expected",
    [
        (None, 2, 7, "unknown"),
        (0.5, 2, 7, "fresh"),
        (2.0, 2, 7, "stale"),
        (7.0, 2, 7, "critical"),
        (10.0, 2, 7, "critical"),
        (1.9, 2, 7, "fresh"),
        (2.1, 2, 7, "stale"),
        (7.1, 2, 7, "critical"),
    ],
)
async def test_classify_age(days, stale_threshold, critical_threshold, expected):
    """RED: _classify_age returns correct status for all branches."""
    from vnibb.api.v1.market import _classify_age

    result = _classify_age(days, stale_threshold, critical_threshold)
    assert result == expected


# ── _age endpoint test ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_market_freshness_age_days_reflects_data_age(client, test_db):
    """RED: age_days reflects the actual age of data in days."""
    from datetime import date as dt_date

    test_db.add(Stock(id=1, symbol="VNM", exchange="HOSE", company_name="Vinamilk"))
    test_db.add(
        StockPrice(
            id=1,
            stock_id=1,
            symbol="VNM",
            time=dt_date(2026, 6, 27),
            open=62.0,
            high=63.0,
            low=61.5,
            close=62.5,
            volume=1_000_000,
            interval="1D",
            source="vnstock",
        )
    )
    await test_db.commit()

    response = await client.get("/api/v1/market/freshness")
    assert response.status_code == 200
    payload = response.json()
    prices_bucket = next(b for b in payload["buckets"] if b["label"] == "Daily prices")
    assert prices_bucket["timestamp_basis"] == "time"
    assert prices_bucket["scope"] == "daily_observations"
    assert prices_bucket["fetched_at"] is None
    assert prices_bucket["age_days"] is not None
    assert prices_bucket["age_days"] >= 0
    # A dated observation always publishes the unit its number was counted in.
    assert prices_bucket["age_basis"] in {"market_sessions", "calendar_days"}


@pytest.mark.asyncio
@pytest.mark.parametrize("cashflow_depreciation,fills", [(None, False), (70.0, True)])
async def test_depreciation_crossfill_only_replaces_evidence_when_it_fills(
    monkeypatch, cashflow_depreciation, fills
):
    """An empty cashflow depreciation must not erase the income row's own evidence.

    The cross-fill borrowed the cashflow unit metadata unconditionally. With no
    cashflow number to justify it, that overwrote the income row's provenance
    with `{}` while leaving the value null.
    """
    from vnibb.api.v1 import equity

    def statement(**overrides):
        fields = dict.fromkeys(FinancialStatementData.model_fields)
        fields.update({
            "symbol": "HPG", "period": "2025", "period_type": "year", "fiscal_year": 2025,
            "source": "VCI", "currency": "VND", "value_unit": "VND", "statement_type": "income",
            "consolidation_basis": "consolidated", "flow_basis": "annual", "source_periods": [],
            "unit_metadata": {},
        })
        fields.update(overrides)
        return FinancialStatementData(**fields)

    income = statement(
        depreciation=None,
        unit_metadata={"depreciation": {"label": "Khấu hao", "source_unit": "VND"}},
    )
    cashflow = statement(
        statement_type="cashflow", depreciation=cashflow_depreciation,
        unit_metadata={} if cashflow_depreciation is None
        else {"depreciation": {"label": "Cashflow depreciation", "source_unit": "VND"}},
    )

    async def fake_fallback(**kwargs):
        return [cashflow]

    monkeypatch.setattr(equity, "_load_financial_statement_fallback", fake_fallback)
    monkeypatch.setattr(equity, "_enrich_financial_statement_rows", lambda rows: rows)

    [filled] = await equity._cross_fill_income_statement_rows(
        db=None, symbol="HPG", period="year", limit=5, rows=[income]
    )

    if fills:
        assert filled.depreciation == cashflow_depreciation
        assert filled.unit_metadata["depreciation"]["label"] == "Cashflow depreciation"
    else:
        assert filled.depreciation is None
        assert filled.unit_metadata["depreciation"] == {"label": "Khấu hao", "source_unit": "VND"}


@pytest.mark.asyncio
async def test_profile_refresh_does_not_publish_industry_level_as_sector(client, monkeypatch):
    # #207: a provider sector identical to the industry is the legacy
    # `sector = industry` copy, so the refresh path publishes no sector either.
    async def fake_profile_fetch(_params):
        return [EquityProfileData(
            symbol="FPT",
            company_name="Công ty Cổ phần FPT",
            exchange="HOSE",
            industry="Phần mềm",
            sector="Phần mềm",
        )]

    monkeypatch.setattr(
        "vnibb.api.v1.equity.VnstockEquityProfileFetcher.fetch", fake_profile_fetch
    )
    response = await client.get("/api/v1/equity/FPT/profile?refresh=true")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["industry"] == "Phần mềm"
    assert data["sector"] is None


@pytest.mark.asyncio
async def test_balance_sheet_enrichment_cannot_republish_a_withheld_metric(
    client, test_db, monkeypatch
):
    """#206: enrichment runs after admission, so its fill needs a final gate.

    A retained legacy row has no unit lineage. Admission withholds its numbers;
    `_enrich_financial_statement_rows` then refills `cash_and_equivalents` from
    `raw_data`, and the dedicated balance-sheet endpoint returned that value
    with no second admission.
    """
    test_db.add(
        BalanceSheet(
            id=301,
            symbol="VNM",
            period="2023",
            period_type="year",
            fiscal_year=2023,
            total_assets=1000.0,
            cash_and_equivalents=None,
            raw_data={"cash_and_equivalents": 12_345.0},
        )
    )
    await test_db.commit()

    async def no_provider_rows(*args, **kwargs):
        return []

    monkeypatch.setattr("vnibb.api.v1.equity.get_financials_with_ttm", no_provider_rows)

    response = await client.get("/api/v1/equity/VNM/balance-sheet?period=FY&limit=5")

    assert response.status_code == 200
    row = response.json()["data"][0]
    assert row["cash_and_equivalents"] is None
