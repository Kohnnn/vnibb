"""DNSE import: additive writes, unit scaling, receipt, no overwrites, no credential echo."""

from datetime import date
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from vnibb.core import database
from vnibb.core.config import settings as app_settings
from vnibb.core.database import Base
from vnibb.models.stock import Stock, StockPrice
from vnibb.models.sync_status import SyncStatus
from vnibb.providers import dnse_daily
from vnibb.services import dnse_sync

# The production gate is deliberately fixed-close: a source-rights acceptance
# needs a code change, so the guard must stay authoritative even when an
# operator supplies enabled/configured settings. Pin it once here, and restore
# it in the negative test so an autouse fixture cannot leave a bypass behind.
ACTUAL_SOURCE_AUTHORIZATION_GUARD = dnse_daily._require_source_authorization

BARS = [
    {"time": date(2000, 1, 3), "open": 1.25, "high": 1.75, "low": 0.75, "close": 1.5,
     "volume": 17, "price_unit": "THOUSAND_VND", "price_source": "dnse"},
    {"time": date(2000, 1, 4), "open": 1.5, "high": 2.25, "low": 1.0, "close": 2.0,
     "volume": 29, "price_unit": "THOUSAND_VND", "price_source": "dnse"},
]


# Assembled at runtime so these are not API-key-shaped literals for secret
# scanners; the assertions use the resulting strings, so their strength is unchanged.
def _sentinel(*parts: str) -> str:
    return "-".join(parts)


KEY = _sentinel("DNSE", "KEY", "SENTINEL", "7f3a")
SECRET = _sentinel("DNSE", "SECRET", "SENTINEL", "91c2")


@pytest.fixture
async def service_engine():
    # The service opens its own sessions, so it gets its own in-memory database.
    engine = create_async_engine(database.settings.database_url, poolclass=StaticPool,
                                 connect_args={"check_same_thread": False})
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest.fixture(autouse=True)
def use_test_engine(service_engine, monkeypatch):
    # dnse_sync resolves these lazily, so patch the accessors.
    maker = async_sessionmaker(service_engine, expire_on_commit=False)
    monkeypatch.setattr(dnse_sync, "_session_maker", lambda: maker)
    monkeypatch.setattr(dnse_sync, "_db_dialect", lambda: "sqlite")
    monkeypatch.setattr(database, "async_session_maker", maker)
    # The service now refuses before any per-symbol work unless configured, so
    # every test that exercises a real run opts in; refusal tests override this.
    monkeypatch.setattr(app_settings, "dnse_enabled", True)
    monkeypatch.setattr(app_settings, "dnse_api_key", KEY)
    monkeypatch.setattr(app_settings, "dnse_api_secret", SECRET)
    monkeypatch.setattr(dnse_daily, "_require_source_authorization", lambda: None)


@pytest.mark.asyncio
async def test_authorization_denial_precedes_database_cli_and_transport(monkeypatch, capsys):
    import sys

    from scripts import import_dnse_daily

    side_effects = []

    def forbidden(*args, **kwargs):
        side_effects.append("forbidden")
        raise AssertionError("authorization denial must precede DB and transport")

    monkeypatch.setenv("DNSE_ENABLED", "true")
    monkeypatch.setenv("DNSE_API_KEY", KEY)
    monkeypatch.setenv("DNSE_API_SECRET", SECRET)
    monkeypatch.setattr(dnse_daily, "_get_settings", lambda: type(app_settings)(_env_file=None))
    monkeypatch.setattr(dnse_daily, "_require_source_authorization", ACTUAL_SOURCE_AUTHORIZATION_GUARD)
    monkeypatch.setattr(dnse_sync, "_session_maker", forbidden)
    monkeypatch.setattr(dnse_sync, "_dialect_insert", forbidden)
    monkeypatch.setattr(httpx, "AsyncClient", forbidden)
    monkeypatch.setattr(dnse_daily, "_credentials", forbidden)
    with pytest.raises(dnse_daily.DNSEAuthorizationError) as caught:
        await dnse_sync.sync_daily_prices(["VNM"], date(2000, 1, 3), date(2000, 1, 4))

    assert caught.value.reason == "dnse_authorization_missing"
    assert not side_effects
    monkeypatch.setattr(
        sys, "argv",
        ["import_dnse_daily.py", "--symbols", "VNM", "--start", "2000-01-03", "--end", "2000-01-04"],
    )
    result = import_dnse_daily.main()
    output = capsys.readouterr()
    assert result == 2 and not output.out
    assert '"status": "refused"' in output.err and "authorization" in output.err
    assert "Traceback" not in output.err and KEY not in output.err and SECRET not in output.err


@pytest.fixture
async def seeded():
    async with dnse_sync._session_maker().begin() as session:
        session.add(Stock(symbol="VNM", exchange="HOSE"))


async def one(stmt):
    async with dnse_sync._session_maker()() as session:
        return (await session.execute(stmt)).scalar_one()


async def all_rows(stmt):
    async with dnse_sync._session_maker()() as session:
        return (await session.execute(stmt)).scalars().all()


@pytest.mark.asyncio
async def test_import_scales_thousand_vnd_and_leaves_turnover_null(seeded):
    with patch.object(dnse_daily, "fetch_daily_bars", AsyncMock(return_value=BARS)):
        receipt = await dnse_sync.sync_daily_prices(["vnm"], date(2000, 1, 3), date(2000, 1, 4))

    assert receipt["status"] == "completed"
    assert receipt["imported"] == 2
    row = await one(select(StockPrice).where(StockPrice.time == date(2000, 1, 3)))
    assert row.close == 1500.0
    assert row.volume == 17
    assert isinstance(row.volume, int)
    assert row.value is None
    assert row.source == "dnse_vnd"


@pytest.mark.asyncio
async def test_import_never_overwrites_an_existing_bar(seeded):
    async with dnse_sync._session_maker().begin() as session:
        session.add(StockPrice(stock_id=1, symbol="VNM", time=date(2000, 1, 3),
                               open=1.0, high=1.0, low=1.0, close=1.0, volume=5,
                               interval="1D", source="vietcap_vnd"))
    with patch.object(dnse_daily, "fetch_daily_bars", AsyncMock(return_value=BARS)):
        receipt = await dnse_sync.sync_daily_prices(["VNM"], date(2000, 1, 3), date(2000, 1, 4))

    assert (receipt["imported"], receipt["skipped_existing"]) == (1, 1)
    kept = await one(select(StockPrice).where(StockPrice.time == date(2000, 1, 3)))
    assert (kept.close, kept.source) == (1.0, "vietcap_vnd")


@pytest.mark.asyncio
async def test_rerun_is_idempotent_and_records_a_receipt(seeded):
    with patch.object(dnse_daily, "fetch_daily_bars", AsyncMock(return_value=BARS)):
        await dnse_sync.sync_daily_prices(["VNM"], date(2000, 1, 3), date(2000, 1, 4))
        second = await dnse_sync.sync_daily_prices(["VNM"], date(2000, 1, 3), date(2000, 1, 4))

    assert (second["imported"], second["skipped_existing"]) == (0, 2)
    assert len(await all_rows(select(StockPrice))) == 2
    receipts = await all_rows(select(SyncStatus).where(SyncStatus.sync_type == "dnse_daily_prices"))
    assert len(receipts) == 2


@pytest.mark.asyncio
async def test_unknown_symbol_is_reported_not_imported(seeded):
    fetch = AsyncMock(return_value=BARS)
    with patch.object(dnse_daily, "fetch_daily_bars", fetch):
        receipt = await dnse_sync.sync_daily_prices(["NOPE"], date(2000, 1, 3), date(2000, 1, 4))

    assert receipt["status"] == "partial"
    assert receipt["errors"] == {"NOPE": "symbol_not_in_stocks"}
    fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_one_failing_symbol_does_not_abort_the_run(seeded):
    async def fetch(symbol: str, *args, **kwargs):
        if symbol == "ERR":
            raise dnse_daily.ProviderError("DNSE /price/ohlc returned HTTP 500", "dnse")
        return BARS

    async with dnse_sync._session_maker().begin() as session:
        session.add(Stock(symbol="ERR", exchange="HOSE"))
    with patch.object(dnse_daily, "fetch_daily_bars", AsyncMock(side_effect=fetch)):
        receipt = await dnse_sync.sync_daily_prices(
            ["VNM", "ERR"], date(2000, 1, 3), date(2000, 1, 4)
        )

    assert receipt["status"] == "partial"
    assert receipt["imported"] == 2
    assert receipt["errors"] == {"ERR": "DNSE /price/ohlc returned HTTP 500"}


@pytest.mark.asyncio
async def test_malformed_first_symbol_does_not_abort_the_second(seeded):
    """A hostile row (t = 10**100) is a per-symbol error, not a dead run."""
    async with dnse_sync._session_maker().begin() as session:
        session.add(Stock(symbol="AAA", exchange="HOSE"))

    raw_bad = {"t": [10**100], "o": [1.0], "h": [1.0], "l": [1.0], "c": [1.0], "v": [1]}

    async def fetch(symbol: str, *args, **kwargs):
        if symbol == "AAA":
            # Returns the raw payload: the service would have to survive what
            # parse_ohlc refuses, which it does by reporting, not aborting.
            return dnse_daily.parse_ohlc(raw_bad, price_unit="THOUSAND_VND")
        return BARS

    with patch.object(dnse_daily, "fetch_daily_bars", AsyncMock(side_effect=fetch)):
        receipt = await dnse_sync.sync_daily_prices(
            ["AAA", "VNM"], date(2000, 1, 3), date(2000, 1, 4)
        )

    assert receipt["status"] == "partial"
    assert receipt["imported"] == 2  # VNM landed despite AAA failing
    assert "AAA" in receipt["errors"]
    receipts = await all_rows(select(SyncStatus).where(SyncStatus.sync_type == "dnse_daily_prices"))
    assert len(receipts) == 1
    assert receipts[0].status == "partial"


@pytest.mark.asyncio
async def test_malformed_transport_bar_for_one_symbol_does_not_abort_the_run(seeded, monkeypatch):
    """A bad JSON bar is a per-symbol transport error, not a dead run."""
    async with dnse_sync._session_maker().begin() as session:
        session.add(Stock(symbol="AAA", exchange="HOSE"))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["symbol"] == "AAA":
            return httpx.Response(200, json={
                "t": [946864800], "o": [1.25], "h": [1.75],
                "l": [0.75], "c": [1.5], "v": [1.5],
            })
        return httpx.Response(200, json={
            "t": [946864800, 946951200], "o": [1.25, 1.5], "h": [1.75, 2.25],
            "l": [0.75, 1.0], "c": [1.5, 2.0], "v": [17, 29],
        })

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    receipt = await dnse_sync.sync_daily_prices(
        ["AAA", "VNM"], date(2000, 1, 3), date(2000, 1, 4)
    )

    assert receipt["status"] == "partial" and receipt["imported"] == 2
    assert "non-integer volume" in receipt["errors"]["AAA"]
    rows = await all_rows(select(StockPrice))
    assert len(rows) == 2 and all(row.symbol == "VNM" for row in rows)
    assert len(await all_rows(select(SyncStatus))) == 1


@pytest.mark.parametrize("volume", [1.5, True, False])
@pytest.mark.asyncio
async def test_invalid_json_volume_rejects_whole_symbol(seeded, monkeypatch, volume):
    payload = {
        "t": [946864800, 946951200], "o": [1.25, 1.5], "h": [1.75, 2.25],
        "l": [0.75, 1.0], "c": [1.5, 2.0], "v": [17, volume],
    }
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kwargs: real_client(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload)), **kwargs
        ),
    )
    receipt = await dnse_sync.sync_daily_prices(["VNM"], date(2000, 1, 3), date(2000, 1, 4))

    assert receipt["status"] == "partial" and receipt["imported"] == 0
    assert "non-integer volume" in receipt["errors"]["VNM"]
    assert await all_rows(select(StockPrice)) == []


@pytest.mark.asyncio
async def test_non_finite_price_is_rejected_end_to_end_and_persists_nothing(seeded):
    """Infinity used to flow through _price_rows and the normalizer into close."""
    bars = [{**BARS[0], "close": float("inf")}]
    with patch.object(dnse_daily, "fetch_daily_bars", AsyncMock(return_value=bars)):
        receipt = await dnse_sync.sync_daily_prices(["VNM"], date(2000, 1, 3), date(2000, 1, 4))

    assert receipt["status"] == "partial"
    assert receipt["imported"] == 0
    assert "non-finite" in receipt["errors"]["VNM"]
    assert await all_rows(select(StockPrice)) == []


@pytest.mark.asyncio
async def test_receipt_never_stores_an_opaque_upstream_code(seeded):
    """#231 boundary: drive the real transport, not a pre-sanitised ProviderError."""
    token = "opaque-body-token-24chars"[:24]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"code": token, "message": f"echo {KEY}"})

    real_client = httpx.AsyncClient

    def factory(**kwargs):
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    with patch.object(httpx, "AsyncClient", factory):
        receipt = await dnse_sync.sync_daily_prices(["VNM"], date(2000, 1, 3), date(2000, 1, 4))

    stored = await one(select(SyncStatus).where(SyncStatus.sync_type == "dnse_daily_prices"))
    rendered = repr(stored.additional_data)
    assert token not in rendered
    assert KEY not in rendered
    assert "401" in receipt["errors"]["VNM"]


@pytest.mark.asyncio
async def test_receipt_and_exception_never_store_credential_shaped_code(seeded, monkeypatch):
    """A valid-looking upstream code can itself be a configured credential."""
    key = "OA-401"
    token = "synthetic-body-sentinel"
    monkeypatch.setattr(app_settings, "dnse_api_key", key)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"code": key, "message": token})

    real_client = httpx.AsyncClient

    def factory(**kwargs):
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    with patch.object(httpx, "AsyncClient", factory):
        with pytest.raises(dnse_daily.ProviderError) as caught:
            await dnse_daily.dnse_get("/price/ohlc")
        receipt = await dnse_sync.sync_daily_prices(["VNM"], date(2000, 1, 3), date(2000, 1, 4))

    stored = await one(select(SyncStatus).where(SyncStatus.sync_type == "dnse_daily_prices"))
    rendered = repr(stored.additional_data) + repr(receipt) + str(caught.value)
    assert key not in rendered and token not in rendered and SECRET not in rendered
    assert "401" in receipt["errors"]["VNM"]


@pytest.mark.asyncio
async def test_disabled_client_raises_and_leaves_one_failed_receipt(seeded, monkeypatch):
    """#231: a refused run is a truthful unavailable state in durable storage.

    The operator's stderr is gone by morning, so the receipt is what survives:
    exactly one ``status='failed'`` row carrying a stable reason token, and
    nothing credential- or URL-shaped in ``additional_data``.
    """
    monkeypatch.setattr(app_settings, "dnse_enabled", False)
    monkeypatch.setattr(app_settings, "dnse_api_key", KEY)
    monkeypatch.setattr(app_settings, "dnse_api_secret", SECRET)
    with pytest.raises(dnse_daily.DNSEConfigError) as caught:
        await dnse_sync.sync_daily_prices(["VNM"], date(2000, 1, 3), date(2000, 1, 4))

    assert caught.value.reason == dnse_daily.DNSE_DISABLED
    assert await all_rows(select(StockPrice)) == []
    receipts = await all_rows(select(SyncStatus).where(SyncStatus.sync_type == "dnse_daily_prices"))
    assert len(receipts) == 1
    stored = receipts[0]
    assert (stored.status, stored.error_count, stored.success_count) == ("failed", 1, 0)
    assert stored.additional_data["refused"] == "dnse_disabled"
    rendered = repr(stored.additional_data)
    for sentinel in (KEY, SECRET, "signature", "https://", "openapi.dnse"):
        assert sentinel not in rendered


@pytest.mark.asyncio
async def test_missing_credentials_report_their_own_reason(seeded, monkeypatch):
    monkeypatch.setattr(app_settings, "dnse_enabled", True)
    monkeypatch.setattr(app_settings, "dnse_api_key", "")
    monkeypatch.setattr(app_settings, "dnse_api_secret", "")
    with pytest.raises(dnse_daily.DNSEConfigError) as caught:
        await dnse_sync.sync_daily_prices(["VNM"], date(2000, 1, 3), date(2000, 1, 4))

    assert caught.value.reason == dnse_daily.DNSE_CREDENTIALS_MISSING
    stored = await one(select(SyncStatus).where(SyncStatus.sync_type == "dnse_daily_prices"))
    assert stored.additional_data["refused"] == "dnse_credentials_missing"


@pytest.mark.asyncio
async def test_unreachable_database_does_not_mask_the_config_error(seeded, monkeypatch):
    """The refusal receipt is best-effort: the original error must still surface."""
    monkeypatch.setattr(app_settings, "dnse_enabled", False)

    class _BrokenBegin:
        async def __aenter__(self):
            raise RuntimeError("database is down")

        async def __aexit__(self, *exc_info):
            return False

    class _BrokenSession:
        def begin(self):
            return _BrokenBegin()

    class _BrokenMaker:
        def __call__(self):
            return _BrokenSession()

    monkeypatch.setattr(dnse_sync, "_session_maker", lambda: _BrokenMaker())
    with pytest.raises(dnse_daily.DNSEConfigError):
        await dnse_sync.sync_daily_prices(["VNM"], date(2000, 1, 3), date(2000, 1, 4))


@pytest.mark.asyncio
async def test_persist_failure_is_reported_and_a_receipt_is_still_written(seeded):
    from sqlalchemy.exc import IntegrityError

    def failing_insert(*args, **kwargs):
        raise IntegrityError("INSERT INTO stock_prices", {}, Exception("constraint"))

    with patch.object(dnse_daily, "fetch_daily_bars", AsyncMock(return_value=BARS)), \
         patch.object(dnse_sync, "_dialect_insert", return_value=failing_insert):
        receipt = await dnse_sync.sync_daily_prices(["VNM"], date(2000, 1, 3), date(2000, 1, 4))

    assert receipt["status"] == "partial"
    assert receipt["imported"] == 0
    assert receipt["errors"] == {"VNM": "persist_failed:IntegrityError"}
    assert await all_rows(select(StockPrice)) == []
    stored = await one(select(SyncStatus).where(SyncStatus.sync_type == "dnse_daily_prices"))
    assert stored.error_count == 1


@pytest.mark.asyncio
async def test_receipt_never_contains_credentials_or_upstream_bodies(seeded, monkeypatch):
    """#231: only the provider's status/code reaches durable storage."""
    monkeypatch.setattr(app_settings, "dnse_enabled", True)
    monkeypatch.setattr(app_settings, "dnse_api_key", KEY)
    monkeypatch.setattr(app_settings, "dnse_api_secret", SECRET)
    error = dnse_daily.ProviderError("DNSE /price/ohlc returned HTTP 401 (OA-401)", "dnse")
    with patch.object(dnse_daily, "fetch_daily_bars", AsyncMock(side_effect=error)):
        receipt = await dnse_sync.sync_daily_prices(["VNM"], date(2000, 1, 3), date(2000, 1, 4))

    stored = await one(select(SyncStatus).where(SyncStatus.sync_type == "dnse_daily_prices"))
    rendered = repr(receipt) + repr(stored.additional_data)
    for sentinel in (KEY, SECRET):
        assert sentinel not in rendered
    assert receipt["errors"] == {"VNM": "DNSE /price/ohlc returned HTTP 401 (OA-401)"}
