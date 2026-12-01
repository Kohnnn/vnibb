"""Issue #305 — truthful public Pipeline Health (Settings → Data Sources).

These tests pin the two real public routes:

- ``GET /api/v1/market/freshness`` (Workspace health banner)
- ``GET /api/v1/market/data-sources/freshness`` (Settings → Data Sources)

They cover the reported defects: configured cadence presented as a next run,
a future-dated observation classified as fresh, a future corporate event
measured as sync health, an unrestricted foreign MAX standing in for a
validated cutoff, unlabelled independent news maxima, and independently
reported schedule states. Every assertion observes only public response
fields, and the tests assert no ingestion path is reachable.
"""

from datetime import date, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from vnibb.api.v1 import market as market_module
from vnibb.models.company import Company, Shareholder
from vnibb.models.market_news import MarketNews
from vnibb.models.news import CompanyEvent
from vnibb.models.scheduler_state import SchedulerJobState, SchedulerWorkerState
from vnibb.models.stock import Stock, StockPrice
from vnibb.models.sync_status import SyncStatus
from vnibb.models.trading import FinancialRatio, ForeignTrading


@pytest.fixture
async def test_db(test_db, test_engine):
    """Keep explicit commits inside this case on a shared PostgreSQL schema.

    These fixtures insert fixed IDs and commit them. The SQLite harness drops
    and recreates every table per test, but the PostgreSQL contract schema is
    migrated once and reused, so an outer transaction plus savepoint-bound
    session keeps each case's committed rows invisible to the next one.
    """
    if test_engine.dialect.name != "postgresql":
        yield test_db
        return

    async with test_engine.connect() as connection:
        transaction = await connection.begin()
        try:
            async with AsyncSession(
                bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
            ) as session:
                yield session
        finally:
            await transaction.rollback()


def _completed_foreign_sync(trade_date: date, success: int = 1, total: int | None = None) -> SyncStatus:
    completed_at = datetime.combine(trade_date, datetime.min.time()) + timedelta(hours=9, minutes=20)
    return SyncStatus(
        sync_type="daily_trading",
        started_at=completed_at - timedelta(minutes=20),
        completed_at=completed_at,
        success_count=success,
        error_count=0,
        status="completed",
        additional_data={
            "trade_date": trade_date.isoformat(),
            "stage_stats": {
                "foreign_trading": {
                    "success": success,
                    "errors": 0,
                    "total": success if total is None else total,
                }
            },
        },
    )


def _price_row(observation: date, row_id: int = 1) -> StockPrice:
    return StockPrice(
        id=row_id,
        stock_id=1,
        symbol="VNM",
        time=observation,
        open=62.0,
        high=63.0,
        low=61.5,
        close=62.5,
        volume=1_000_000,
        interval="1D",
        source="vnstock",
    )


def _source(response_json: dict, key: str) -> dict:
    return next(item for item in response_json["sources"] if item["key"] == key)


def _bucket(response_json: dict, label: str) -> dict:
    return next(item for item in response_json["buckets"] if item["label"] == label)


@pytest.fixture
def frozen_market_clock(monkeypatch):
    """Pin the public clock to 03:00 UTC on a Wednesday (10:00 ICT)."""
    fixed = datetime(2026, 11, 25, 3, 0, 0)

    from vnibb.api.v1 import market

    monkeypatch.setattr(market, "_utcnow_naive", lambda: fixed)
    return fixed


@pytest.mark.asyncio
async def test_config_cadence_is_labelled_and_never_reported_as_next_run(client, test_db):
    """`next_sync` survives for older clients but is only configuration text."""
    response = await client.get("/api/v1/market/data-sources/freshness")
    assert response.status_code == 200
    payload = response.json()

    for source in payload["sources"]:
        assert source["next_sync"], f"{source['key']} lost its legacy cadence string"
        assert source["next_sync_label"] == "Configured cadence"
        # Without durable scheduler rows there is no next run to show.
        assert source["scheduled_next_run_at"] is None
        assert source["schedule_status"] == "unknown"
        assert source["source_eligibility"] in {"active", "pending", "unknown"}


@pytest.mark.asyncio
async def test_stopped_worker_with_valid_cadence_shows_no_next_run(client, test_db, frozen_market_clock):
    now = frozen_market_clock
    test_db.add_all([
        SchedulerWorkerState(id=1, heartbeat_at=now, running=False, missed_runs=3),
        SchedulerJobState(id="daily_sync", name="Daily", trigger="cron", next_run=now + timedelta(hours=6)),
    ])
    await test_db.commit()

    payload = (await client.get("/api/v1/market/data-sources/freshness")).json()
    prices = _source(payload, "daily_prices")

    assert prices["schedule_status"] == "last_observed_stopped"
    assert prices["scheduled_next_run_at"] is None
    assert prices["next_sync"] == "Daily 09:00 UTC (16:00 VNT)"
    assert prices["next_sync_label"] == "Configured cadence"
    # The stop instant belongs to the worker, not just the daily job group.
    assert prices["stopped_at"] == now.replace(tzinfo=None).isoformat() + "Z"
    for key in ("foreign_trading", "shareholders", "company_news"):
        source = _source(payload, key)
        assert source["source_eligibility"] == "active"
        assert source["schedule_status"] == prices["schedule_status"]
        assert source["stopped_at"] == prices["stopped_at"]
        assert source["worker_heartbeat_at"] == prices["worker_heartbeat_at"]
        assert source["scheduled_next_run_at"] is None
        assert source["schedule_expires_at"] is None
        assert source["scheduled_last_run_at"] is None


@pytest.mark.asyncio
async def test_expired_stop_is_dated_history_not_a_current_state(client, test_db, frozen_market_clock):
    """A stop older than the heartbeat window keeps its instant and no status."""
    now = frozen_market_clock
    expired_at = now - timedelta(minutes=30)
    test_db.add_all([
        SchedulerWorkerState(id=1, heartbeat_at=expired_at, running=False, missed_runs=3),
        # A stored future trigger must never be promoted into a next run.
        SchedulerJobState(id="daily_sync", name="Daily", trigger="cron", next_run=now + timedelta(hours=6)),
    ])
    await test_db.commit()

    payload = (await client.get("/api/v1/market/data-sources/freshness")).json()
    prices = _source(payload, "daily_prices")
    pending = _source(payload, "shareholders")

    assert prices["schedule_status"] == "unknown"
    assert pending["schedule_status"] == "unknown"
    assert prices["stopped_at"] == expired_at.replace(tzinfo=None).isoformat() + "Z"
    assert pending["stopped_at"] == prices["stopped_at"]
    assert prices["scheduled_next_run_at"] is None
    assert pending["scheduled_next_run_at"] is None
    assert prices["schedule_expires_at"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ahead", [timedelta(seconds=30), timedelta(minutes=5)],
    ids=["tolerated-skew", "beyond-tolerance"],
)
async def test_future_dated_stop_is_never_promoted(client, test_db, frozen_market_clock, ahead):
    """Any stop instant ahead of the clock proves nothing about the present."""
    now = frozen_market_clock
    test_db.add_all([
        SchedulerWorkerState(id=1, heartbeat_at=now + ahead, running=False, missed_runs=0),
        SchedulerJobState(id="daily_sync", name="Daily", trigger="cron", next_run=now + timedelta(hours=6)),
    ])
    await test_db.commit()

    payload = (await client.get("/api/v1/market/data-sources/freshness")).json()
    # A future instant is not a stop that already happened, for either an
    # active producer or a pending one, even inside the tolerated skew.
    for key in ("daily_prices", "shareholders"):
        source = _source(payload, key)
        assert source["schedule_status"] == "unknown"
        assert source["stopped_at"] is None
        assert source["scheduled_next_run_at"] is None
        assert source["schedule_expires_at"] is None


@pytest.mark.asyncio
async def test_running_worker_tolerates_small_clock_skew(client, test_db, frozen_market_clock):
    """Tolerated positive skew keeps a running worker running with its own run."""
    now = frozen_market_clock
    next_run = now + timedelta(hours=5)
    test_db.add_all([
        # 30s ahead of the clock: inside the running tolerance, not a stop.
        SchedulerWorkerState(id=1, heartbeat_at=now + timedelta(seconds=30), running=True, missed_runs=0),
        SchedulerJobState(id="daily_sync", name="Daily", trigger="cron", next_run=next_run),
    ])
    await test_db.commit()

    payload = (await client.get("/api/v1/market/data-sources/freshness")).json()
    prices = _source(payload, "daily_prices")

    assert prices["schedule_status"] == "running"
    assert prices["stopped_at"] is None
    assert prices["scheduled_next_run_at"] == next_run.replace(tzinfo=None).isoformat() + "Z"
    assert prices["schedule_expires_at"] is not None


@pytest.mark.asyncio
async def test_missing_worker_row_is_unknown_not_healthy(client, test_db):
    await test_db.commit()
    payload = (await client.get("/api/v1/market/data-sources/freshness")).json()

    for source in payload["sources"]:
        assert source["schedule_status"] == "unknown"
        assert source["worker_heartbeat_at"] is None
        assert source["scheduled_next_run_at"] is None


@pytest.mark.asyncio
async def test_running_worker_with_its_own_job_row_reports_actual_next_and_last_run(
    client, test_db, frozen_market_clock
):
    now = frozen_market_clock
    next_run = now + timedelta(hours=5)
    last_run = now - timedelta(hours=19)
    test_db.add_all([
        SchedulerWorkerState(id=1, heartbeat_at=now, running=True, missed_runs=0),
        SchedulerJobState(
            id="daily_sync", name="Daily Data Sync", trigger="cron",
            next_run=next_run, last_at=last_run, last_outcome="ok",
        ),
    ])
    await test_db.commit()

    payload = (await client.get("/api/v1/market/data-sources/freshness")).json()
    prices = _source(payload, "daily_prices")

    assert prices["schedule_status"] == "running"
    assert prices["worker_heartbeat_at"].endswith("Z")
    assert prices["scheduled_next_run_at"] == next_run.replace(tzinfo=None).isoformat() + "Z"
    assert prices["last_job_outcome_at"] == last_run.replace(tzinfo=None).isoformat() + "Z"
    assert prices["last_job_outcome"] == "ok"
    assert prices["schedule_expires_at"] is not None
    # Job rows from other groups are never borrowed by a source.
    ratios = _source(payload, "financial_ratios")
    assert ratios["scheduled_next_run_at"] is None
    assert ratios["job_group"] == "financial_ratios_sync"


@pytest.mark.asyncio
async def test_worker_lease_outlives_an_earlier_job_trigger(client, test_db, frozen_market_clock):
    """The trigger expires on its own clock; the lease is the heartbeat's."""
    now = frozen_market_clock
    next_run = now + timedelta(seconds=30)
    test_db.add_all([
        SchedulerWorkerState(id=1, heartbeat_at=now, running=True, missed_runs=0),
        SchedulerJobState(id="daily_sync", name="Daily", trigger="cron", next_run=next_run),
    ])
    await test_db.commit()

    prices = _source(
        (await client.get("/api/v1/market/data-sources/freshness")).json(), "daily_prices"
    )

    assert prices["schedule_status"] == "running"
    assert prices["scheduled_next_run_at"] == next_run.replace(tzinfo=None).isoformat() + "Z"
    # 90 seconds after the heartbeat, never shortened to the 30-second trigger:
    # a trigger coming due says nothing about whether the worker still runs.
    lease = now + timedelta(seconds=90)
    assert prices["schedule_expires_at"] == lease.replace(tzinfo=None).isoformat() + "Z"


@pytest.mark.asyncio
async def test_trigger_due_during_settings_read_is_not_a_next_run(
    client, test_db, frozen_market_clock, monkeypatch
):
    now = frozen_market_clock
    after_read = now + timedelta(seconds=8)
    clock = now
    probe_source_max = market_module._probe_source_max

    async def advance_clock_after_last_probe(db, spec):
        nonlocal clock
        value = await probe_source_max(db, spec)
        if spec["key"] == "shareholders":
            clock = after_read
        return value

    monkeypatch.setattr(market_module, "_utcnow_naive", lambda: clock)
    monkeypatch.setattr(market_module, "_probe_source_max", advance_clock_after_last_probe)
    test_db.add_all([
        SchedulerWorkerState(id=1, heartbeat_at=now, running=True, missed_runs=0),
        SchedulerJobState(
            id="daily_sync", name="Daily", trigger="cron", next_run=now + timedelta(seconds=5),
        ),
    ])
    await test_db.commit()

    response = await client.get("/api/v1/market/data-sources/freshness")
    assert response.status_code == 200
    payload = response.json()
    prices = _source(payload, "daily_prices")

    assert prices["scheduled_next_run_at"] is None
    assert datetime.fromisoformat(payload["timestamp"]) == after_read.replace(tzinfo=market_module.UTC)
    assert prices["schedule_status"] == "running"
    assert prices["schedule_expires_at"] == (now + timedelta(seconds=90)).isoformat() + "Z"


@pytest.mark.asyncio
async def test_evidence_read_ms_reports_server_span_and_keeps_a_valid_trigger(
    client, test_db, frozen_market_clock, monkeypatch
):
    """The server publishes how long its own reads took, on its own clock.

    A request that spends 8s in DB reads then answers must not make a client
    charge that 8s twice. With the payload's ``evidence_read_ms`` the client can
    discount the wait already spent server-side, so a trigger due at +13s and a
    lease ending at +90s are both still valid on arrival.
    """
    now = frozen_market_clock
    read_seconds = 8.0
    # The trigger is due 13s after request entry, so it is still in the future
    # at the +8s evidence instant even though the wall clock advanced.
    next_run = now + timedelta(seconds=13)
    monotonic_now = [1_000.0]
    wall_clock = [now]
    probe_source_max = market_module._probe_source_max

    async def spend_read_time_on_last_probe(db, spec):
        value = await probe_source_max(db, spec)
        if spec["key"] == "shareholders":
            # Both clocks advance together during the last read, so the
            # evidence instant is coherent with the monotonic span.
            monotonic_now[0] += read_seconds
            wall_clock[0] += timedelta(seconds=read_seconds)
        return value

    monkeypatch.setattr(market_module, "_monotonic", lambda: monotonic_now[0])
    monkeypatch.setattr(market_module, "_utcnow_naive", lambda: wall_clock[0])
    monkeypatch.setattr(market_module, "_probe_source_max", spend_read_time_on_last_probe)
    test_db.add_all([
        SchedulerWorkerState(id=1, heartbeat_at=now, running=True, missed_runs=0),
        SchedulerJobState(id="daily_sync", name="Daily", trigger="cron", next_run=next_run),
    ])
    await test_db.commit()

    payload = (await client.get("/api/v1/market/data-sources/freshness")).json()
    prices = _source(payload, "daily_prices")
    after_read = now + timedelta(seconds=8)

    # Exact floor of the monotonic span, sampled once at the evidence instant.
    assert payload["evidence_read_ms"] == 8_000
    # The evidence clock is the post-read instant: nothing is recomputed later,
    # so the payload's own timestamp is that same sample, advanced by the wait.
    assert datetime.fromisoformat(payload["timestamp"]) == after_read.replace(tzinfo=market_module.UTC)
    # Both deadlines are still in the future at that instant, and each keeps its
    # own clock: the trigger fires at +13s, the lease only lapses at +90s.
    assert prices["scheduled_next_run_at"] == next_run.isoformat() + "Z"
    assert prices["schedule_expires_at"] == (now + timedelta(seconds=90)).isoformat() + "Z"


@pytest.mark.asyncio
async def test_evidence_read_ms_is_a_nonnegative_integer_floor(
    client, test_db, frozen_market_clock, monkeypatch
):
    """A monotonic clock that appears to run backwards never goes negative."""
    readings = iter([2_000.0, 1_995.5])
    monkeypatch.setattr(market_module, "_monotonic", lambda: next(readings))

    payload = (await client.get("/api/v1/market/data-sources/freshness")).json()
    assert payload["evidence_read_ms"] == 0
    assert isinstance(payload["evidence_read_ms"], int)


@pytest.mark.asyncio
async def test_response_timestamp_is_the_same_instant_that_judged_the_evidence(
    client, test_db, frozen_market_clock
):
    """Both routes stamp the response with the clock their fields were judged by."""
    for path in ("/api/v1/market/data-sources/freshness", "/api/v1/market/freshness"):
        payload = (await client.get(path)).json()
        assert datetime.fromisoformat(payload["timestamp"].replace("Z", "+00:00")) == (
            frozen_market_clock.replace(tzinfo=market_module.UTC)
        )


@pytest.mark.asyncio
async def test_stale_heartbeat_never_reports_a_current_next_run(client, test_db):
    stale = datetime.utcnow() - timedelta(minutes=10)
    test_db.add_all([
        SchedulerWorkerState(id=1, heartbeat_at=stale, running=True, missed_runs=0),
        SchedulerJobState(id="daily_sync", name="Daily", trigger="cron", next_run=datetime.utcnow()),
    ])
    await test_db.commit()

    payload = (await client.get("/api/v1/market/data-sources/freshness")).json()
    prices = _source(payload, "daily_prices")

    assert prices["schedule_status"] == "stale"
    assert prices["scheduled_next_run_at"] is None
    assert prices["last_job_outcome_at"] is None


@pytest.mark.asyncio
async def test_future_price_observation_is_unknown_not_fresh(client, test_db, frozen_market_clock):
    tomorrow = frozen_market_clock.date() + timedelta(days=1)
    test_db.add(Stock(id=1, symbol="VNM", exchange="HOSE", company_name="Vinamilk"))
    test_db.add(_price_row(tomorrow))
    await test_db.commit()

    banner = (await client.get("/api/v1/market/freshness")).json()
    bucket = _bucket(banner, "Daily prices")
    assert bucket["status"] == "unknown"
    assert bucket["reason"] == "future_observation"
    assert bucket["age_days"] is None
    # No measured age means no claimed unit.
    assert bucket["age_basis"] is None

    settings = (await client.get("/api/v1/market/data-sources/freshness")).json()
    prices = _source(settings, "daily_prices")
    assert prices["status"] == "unknown"
    assert prices["reason"] == "future_observation"
    assert prices["age_days"] is None
    assert prices["age_basis"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "offset_days,expected_reason",
    [(0, "current_event_date"), (1, "future_event_date"), (90, "future_event_date")],
    ids=["today", "tomorrow", "plus90"],
)
async def test_future_corporate_event_is_upcoming_and_never_sync_health(
    client, test_db, frozen_market_clock, offset_days, expected_reason
):
    event_date = frozen_market_clock.date() + timedelta(days=offset_days)
    test_db.add(
        CompanyEvent(
            id=1, symbol="VNM", event_type="dividend",
            event_date=event_date, description="Dividend",
        )
    )
    await test_db.commit()

    payload = (await client.get("/api/v1/market/data-sources/freshness")).json()
    events = _source(payload, "company_events")

    # The calendar date says nothing about ingestion, so a storage write is
    # published separately and is never inferred from the event date.
    assert events["event_storage_last_written_at"] is not None
    assert events["event_storage_last_written_at"].endswith("Z")
    assert events["last_updated"].startswith(event_date.isoformat())

    # Legacy vocabulary is preserved: timing is additive, not a status.
    assert events["status"] == "unknown"
    assert events["reason"] == expected_reason
    assert events["age_days"] is None
    assert events["age_basis"] is None
    assert events["event_timing"] in {"upcoming", "current"}
    # An event date never becomes pipeline health at any offset: an advanced
    # date cannot raise the pipeline to critical. The event source is excluded
    # from the health set entirely (its status is unknown by construction), so
    # unrelated missing sources may still legitimately report stale.
    assert payload["overall"] != "critical"
    assert all(
        source["status"] != "critical"
        for source in payload["sources"] if source["key"] == "company_events"
    )


@pytest.mark.asyncio
async def test_newer_null_only_foreign_row_keeps_raw_max_but_not_validated(
    client, test_db, frozen_market_clock
):
    today = frozen_market_clock.date()
    settled = today - timedelta(days=6)
    raw_only = today
    test_db.add_all([
        _completed_foreign_sync(settled),
        ForeignTrading(id=1, symbol="VNM", trade_date=settled, net_volume=100),
        ForeignTrading(id=2, symbol="FPT", trade_date=raw_only, net_volume=None, net_value=None),
    ])
    await test_db.commit()

    payload = (await client.get("/api/v1/market/data-sources/freshness")).json()
    foreign = _source(payload, "foreign_trading")

    assert foreign["last_updated"] == f"{raw_only.isoformat()}T00:00:00"
    assert foreign["raw_last_updated"] == raw_only.isoformat()
    assert foreign["usable_last_updated"] == settled.isoformat()
    assert foreign["validated_last_updated"] == settled.isoformat()
    assert foreign["reason"] == "latest_sync_unsettled"
    # The unsettled qualifier never changes the validated receipt into unknown.
    assert foreign["status"] == "stale"
    assert foreign["age_days"] is not None and foreign["age_days"] > 0
    # The interval crosses 2026-11-24, a HOSE closure absent from the shared
    # calendar contract, so a session count cannot be certified: the age ships
    # with the calendar-day unit it was actually measured in.
    assert foreign["age_basis"] == "calendar_days"


@pytest.mark.asyncio
async def test_banner_legacy_raw_date_is_usable_while_unrestricted_max_is_additive(
    client, test_db, frozen_market_clock
):
    """A raw-only newer row never activates the legacy continuity reason.

    The base route compared the *usable* maximum against the validated receipt
    and carried the usable maximum in ``raw_last_data_date``. Restoring that
    predicate means a newer null-only row cannot print "current through", while
    the additive fields still report the unrestricted maximum truthfully.
    """
    today = frozen_market_clock.date()
    usable = today - timedelta(days=3)
    raw_only = today
    test_db.add_all([
        _completed_foreign_sync(usable),
        ForeignTrading(id=1, symbol="VNM", trade_date=usable, net_volume=100),
        ForeignTrading(id=2, symbol="FPT", trade_date=raw_only, net_volume=None, net_value=None),
    ])
    await test_db.commit()

    bucket = _bucket((await client.get("/api/v1/market/freshness")).json(), "Foreign trading")

    # Legacy alias: the value an older client already reads is the usable
    # maximum (usable == validated here), so it equals the settled date and
    # never the null-only row.
    assert bucket["raw_last_data_date"] == usable.isoformat()
    assert bucket["usable_last_data_date"] == usable.isoformat()
    assert bucket["settled_last_data_date"] == usable.isoformat()
    # Restored legacy reason: usable versus validated. Both are Nov 20-like, so
    # the continuity copy is not activated even though a row is newer.
    assert bucket["reason"] is None
    # The additive field reports exactly the raw-only condition the legacy
    # reason does not carry, and the additive date names the raw maximum.
    assert bucket["raw_ahead_of_validation"] is True
    assert bucket["latest_raw_data_date"] == raw_only.isoformat()
    # The bounded sentence describes that newer raw row without a "through"
    # claim, and every legacy field above is byte-compatible with the base.
    assert bucket["detail"] == (
        "Newer raw rows were not validated by the evidence examined;"
        " no continuity is implied."
    )


@pytest.mark.asyncio
async def test_banner_legacy_reason_and_additive_raw_ahead_agree_on_a_usable_gap(
    client, test_db, frozen_market_clock
):
    """When usable rows outrun validated, both the legacy reason and the
    additive field report the same unsettled condition."""
    today = frozen_market_clock.date()
    settled = today - timedelta(days=2)
    later_usable = today
    test_db.add_all([
        _completed_foreign_sync(settled),
        ForeignTrading(id=1, symbol="VNM", trade_date=settled, net_volume=100),
        ForeignTrading(id=2, symbol="FPT", trade_date=later_usable, net_volume=200),
    ])
    await test_db.commit()

    bucket = _bucket((await client.get("/api/v1/market/freshness")).json(), "Foreign trading")

    assert bucket["reason"] == "latest_sync_unsettled"
    assert bucket["raw_ahead_of_validation"] is True
    # The legacy date field is still the usable maximum, which here is the
    # same row the reason names; validated remains the settled receipt.
    assert bucket["raw_last_data_date"] == later_usable.isoformat()
    assert bucket["settled_last_data_date"] == settled.isoformat()


@pytest.mark.asyncio
async def test_raw_ahead_is_withheld_when_the_observation_cannot_be_judged(
    client, test_db, frozen_market_clock
):
    """A future-dated validated row reports its own reason, not a raw-only gap."""
    tomorrow = frozen_market_clock.date() + timedelta(days=1)
    test_db.add_all([
        _completed_foreign_sync(tomorrow),
        ForeignTrading(id=1, symbol="VNM", trade_date=tomorrow, net_volume=100),
    ])
    await test_db.commit()

    bucket = _bucket((await client.get("/api/v1/market/freshness")).json(), "Foreign trading")
    assert bucket["reason"] == "future_observation"
    assert bucket["raw_ahead_of_validation"] is None
    assert bucket["age_days"] is None


@pytest.mark.asyncio
async def test_raw_only_without_usable_or_validated_shares_no_validated_detail(
    client, test_db, frozen_market_clock
):
    """A null-only newest row with no receipt claims no date to be past.

    There is no usable row and no validated date, so the legacy reason stays
    null (its predicate needs a usable maximum) while the additive flag reports
    that a raw-only row outranks the absent validation. The detail is the shared
    bounded no-validated sentence, and the legacy date field stays null.
    """
    today = frozen_market_clock.date()
    test_db.add_all([
        ForeignTrading(id=1, symbol="FPT", trade_date=today, net_volume=None, net_value=None),
    ])
    await test_db.commit()

    bucket = _bucket((await client.get("/api/v1/market/freshness")).json(), "Foreign trading")

    assert bucket["reason"] is None
    assert bucket["raw_ahead_of_validation"] is True
    # No usable and no validated row: the legacy date fields stay null.
    assert bucket["raw_last_data_date"] is None
    assert bucket["usable_last_data_date"] is None
    assert bucket["settled_last_data_date"] is None
    assert bucket["latest_raw_data_date"] == today.isoformat()
    assert bucket["detail"] == (
        "No validated observation date was found in the evidence examined;"
        " no continuity is implied."
    )


@pytest.mark.asyncio
async def test_foreign_rows_without_a_receipt_claim_no_validated_date(
    client, test_db, frozen_market_clock
):
    """Raw rows alone never become a validated cutoff or a measured age."""
    test_db.add_all([
        ForeignTrading(id=1, symbol="VNM", trade_date=frozen_market_clock.date(), net_volume=10),
    ])
    await test_db.commit()

    banner = (await client.get("/api/v1/market/freshness")).json()
    bucket = _bucket(banner, "Foreign trading")
    settings = (await client.get("/api/v1/market/data-sources/freshness")).json()
    source = _source(settings, "foreign_trading")

    # Each route keeps its own existing reason name for the same situation:
    # the legacy banner predicate is usable-versus-validated, so a usable row
    # with no receipt still activates it exactly as it did on the base.
    assert bucket["reason"] == "latest_sync_unsettled"
    assert source["reason"] == "awaiting_settlement_validation"
    # The additive raw-ahead flag reports the same unsettled condition without
    # changing any legacy field.
    assert bucket["raw_ahead_of_validation"] is True
    for entry in (bucket, source):
        assert entry["status"] == "unknown"
        assert entry["age_days"] is None
        assert entry["age_basis"] is None
    # No validated date was found in the bounded receipt search, so the detail
    # says exactly that about the examined evidence — never a global absence.
    assert bucket["detail"] == (
        "No validated observation date was found in the evidence examined;"
        " no continuity is implied."
    )


@pytest.mark.asyncio
async def test_unsettled_raw_rows_do_not_claim_continuity(
    client, test_db, frozen_market_clock
):
    """With a validated date present the banner names the unanswered rows."""
    today = frozen_market_clock.date()
    settled = today - timedelta(days=2)
    test_db.add_all([
        _completed_foreign_sync(settled),
        ForeignTrading(id=1, symbol="VNM", trade_date=settled, net_volume=10),
        ForeignTrading(id=2, symbol="FPT", trade_date=today, net_volume=20),
    ])
    await test_db.commit()

    bucket = _bucket((await client.get("/api/v1/market/freshness")).json(), "Foreign trading")

    assert bucket["reason"] == "latest_sync_unsettled"
    # The additive flag carries the same condition so the new dashboard can
    # report the raw-only gap without the legacy continuity copy.
    assert bucket["raw_ahead_of_validation"] is True
    assert bucket["detail"] == (
        "Newer raw rows were not validated by the evidence examined;"
        " no continuity is implied."
    )
    assert bucket["age_days"] is not None
    # The interval spans the unreconciled 2026-11-24 venue closure.
    assert bucket["age_basis"] == "calendar_days"


@pytest.mark.asyncio
async def test_gapped_settlement_uses_only_validated_date(client, test_db, frozen_market_clock):
    """A completed receipt for a gap day still bounds the validated cutoff."""
    today = frozen_market_clock.date()
    old_settled = today - timedelta(days=20)
    unvalidated = today
    test_db.add_all([
        _completed_foreign_sync(old_settled),
        ForeignTrading(id=1, symbol="VNM", trade_date=old_settled, net_volume=10),
        ForeignTrading(id=2, symbol="VNM", trade_date=unvalidated, net_volume=20),
    ])
    await test_db.commit()

    payload = (await client.get("/api/v1/market/data-sources/freshness")).json()
    foreign = _source(payload, "foreign_trading")

    assert foreign["validated_last_updated"] == old_settled.isoformat()
    # The legacy field is the raw maximum, preserved for older clients.
    assert foreign["last_updated"].startswith(unvalidated.isoformat())
    assert foreign["raw_last_updated"] == unvalidated.isoformat()
    assert foreign["age_days"] is not None and foreign["age_days"] > 0
    # The interval spans the unreconciled 2026-11-24 venue closure.
    assert foreign["age_basis"] == "calendar_days"
    # A gap between receipts is never turned into continuity.
    assert foreign["status"] != "fresh"


@pytest.mark.asyncio
async def test_opposing_news_maxima_are_dataset_wide_and_independent(client, test_db, frozen_market_clock):
    # Market news stores publication times as Vietnam wall-clock values.
    ict_now = frozen_market_clock + timedelta(hours=7)
    old_publication = ict_now - timedelta(days=20)
    recent_publication = ict_now - timedelta(days=2)
    # Article A: recent crawl, older publication. Article B: older crawl, newest publication.
    test_db.add_all([
        MarketNews(
            id=1, source="vnexpress", title="Recently crawled",
            published_date=old_publication, crawled_at=frozen_market_clock,
        ),
        MarketNews(
            id=2, source="cafef", title="Newest publication",
            published_date=recent_publication, crawled_at=frozen_market_clock - timedelta(hours=6),
        ),
    ])
    await test_db.commit()

    banner = (await client.get("/api/v1/market/freshness")).json()
    bucket = _bucket(banner, "Market news")
    assert bucket["last_data_date"] == recent_publication.date().isoformat()
    assert bucket["fetched_at"] == frozen_market_clock.isoformat()
    assert bucket["age_days"] == 2.0
    # A wall-clock publication has no session calendar: whole Vietnam days.
    assert bucket["age_basis"] == "calendar_days"

    settings = (await client.get("/api/v1/market/data-sources/freshness")).json()
    news = _source(settings, "market_news")
    assert news["publication_scope"] == "dataset_maxima"
    assert news["crawler_last_seen"] == frozen_market_clock.replace(tzinfo=None).isoformat() + "Z"
    # Publication is a Vietnam wall-clock value in its own basis, unshifted.
    assert news["last_updated"] == recent_publication.isoformat()
    assert news["value_basis"] == "ict_wall_clock"
    assert news["age_days"] == 2.0
    assert news["age_basis"] == "calendar_days"


@pytest.mark.asyncio
async def test_missing_crawl_timestamp_is_not_invented(client, test_db, frozen_market_clock, monkeypatch):
    published = (frozen_market_clock + timedelta(hours=7)) - timedelta(days=1)
    row = MarketNews(id=1, source="cafef", title="No crawl", published_date=published)
    test_db.add(row)
    await test_db.commit()
    # `market_news.crawled_at` is NOT NULL in this schema, so a stored row can
    # never carry a NULL crawl time. Absence therefore arrives only from a
    # degraded/legacy source; pin the route's handling of that case directly
    async def _published_without_crawl(_db):
        return published, None

    monkeypatch.setattr(market_module, "_load_market_news_freshness", _published_without_crawl)

    banner = (await client.get("/api/v1/market/freshness")).json()
    bucket = _bucket(banner, "Market news")
    assert bucket["fetched_at"] is None
    assert bucket["detail"] == "Article timestamps in News & Events tab."

    settings = (await client.get("/api/v1/market/data-sources/freshness")).json()
    news = _source(settings, "market_news")
    assert news["crawler_last_seen"] is None
    assert news["last_updated"] == published.isoformat()


@pytest.mark.asyncio
async def test_one_recently_written_ratio_row_exposes_thresholds_and_storage_scope(client, test_db):
    test_db.add(Stock(id=1, symbol="VNM", exchange="HOSE", company_name="Vinamilk"))
    test_db.add(
        FinancialRatio(
            id=1, symbol="VNM", period="2026", period_type="year",
            fiscal_year=2026, pe_ratio=12.0,
            updated_at=datetime.utcnow(),
        )
    )
    await test_db.commit()

    payload = (await client.get("/api/v1/market/data-sources/freshness")).json()
    ratios = _source(payload, "financial_ratios")

    assert ratios["scope"] == "sync_storage_timestamps"
    assert ratios["stale_after_days"] == 30.0
    assert ratios["critical_after_days"] == 90.0
    assert ratios["status"] == "fresh"
    # Storage freshness is explicitly a write-recency signal, not coverage.
    assert ratios["timestamp_basis"] == "updated_at"


@pytest.mark.asyncio
async def test_shareholder_storage_write_keeps_disclosure_thresholds(client, test_db):
    test_db.add(
        Shareholder(
            id=1, company=Company(id=1, symbol="VNM"), symbol="VNM", name="State Capital",
            shares_held=10.5, updated_at=datetime.utcnow() - timedelta(days=45),
        )
    )
    await test_db.commit()

    payload = (await client.get("/api/v1/market/data-sources/freshness")).json()
    holders = _source(payload, "shareholders")

    assert holders["scope"] == "sync_storage_timestamps"
    assert holders["stale_after_days"] == 30.0
    assert holders["critical_after_days"] == 180.0
    assert holders["status"] == "stale"


@pytest.mark.asyncio
async def test_refresh_path_reaches_no_ingestion_or_provider(monkeypatch, client):
    """The public freshness routes must never invoke a sync/provider entry."""
    import vnibb.services.sync_all_data as sync_module

    def _forbidden(*_args, **_kwargs):
        raise AssertionError("freshness route reached an ingestion path")

    for name in (
        "run_daily_market_sync",
        "run_supplemental_company_sync",
        "run_financial_ratios_sync",
        "run_daily_trading_sync",
    ):
        if hasattr(sync_module, name):
            monkeypatch.setattr(sync_module, name, _forbidden)
    # Real producer entry points are methods on the shared pipeline object.
    import vnibb.services.data_pipeline as pipeline_module

    for name in (
        "sync_company_news", "sync_company_events", "sync_shareholders",
        "sync_foreign_trading", "sync_dividends",
    ):
        if hasattr(pipeline_module.data_pipeline, name):
            monkeypatch.setattr(pipeline_module.data_pipeline, name, _forbidden)

    assert (await client.get("/api/v1/market/data-sources/freshness")).status_code == 200
    assert (await client.get("/api/v1/market/freshness")).status_code == 200


def test_public_age_helper_separates_ict_dates_from_utc_instants():
    from vnibb.api.v1 import market

    now = datetime(2026, 11, 25, 3, 0, 0)  # 10:00 ICT on 25 Nov
    calendar = "calendar_days"
    assert market._public_age_days(date(2026, 11, 25), now, "ict_date") == (0.0, calendar, None)
    assert market._public_age_days(date(2026, 11, 26), now, "ict_date") == (
        None, None, "future_observation"
    )
    assert market._public_age_days(date(2026, 11, 20), now, "ict_date") == (5.0, calendar, None)
    # A UTC instant at 20:00 UTC on 24 Nov is 03:00 ICT on 25 Nov: same market day.
    assert market._public_age_days(datetime(2026, 11, 24, 20, 0), now, "utc_instant") == (
        0.0, calendar, None
    )
    # Local wall-clock publication times are not shifted a second time.
    assert market._public_age_days(now + timedelta(days=90), now, "utc_instant") == (
        None, None, "future_observation"
    )
    assert market._public_age_days(datetime(2026, 11, 25, 9, 30), now, "ict_wall_clock") == (
        0.0, calendar, None
    )
    assert market._public_age_days(datetime(2026, 11, 27, 9, 30), now, "ict_wall_clock") == (
        None, None, "future_observation"
    )
    # Tolerated clock skew is clamped to today, never a negative age.
    assert market._public_age_days(now + timedelta(seconds=30), now, "utc_instant") == (
        0.0, calendar, None
    )
    # A same-day wall-clock publication still ahead of the ICT clock is future-
    # dated, never fresh; the tolerated skew is the only allowance.
    assert market._public_age_days(datetime(2026, 11, 25, 23, 0), now, "ict_wall_clock") == (
        None, None, "future_observation"
    )
    assert market._public_age_days(
        (now + timedelta(hours=7)) + timedelta(seconds=30), now, "ict_wall_clock"
    ) == (0.0, calendar, None)
    # No observation means no age and therefore no claimed unit.
    assert market._public_age_days(None, now, "ict_date") == (None, None, None)

@pytest.mark.asyncio
async def test_live_group_never_promises_refresh_for_a_retired_source(
    client, test_db, frozen_market_clock, monkeypatch
):
    """A scheduled parent job is not proof that a retired source refreshes."""
    monkeypatch.setitem(
        market_module._SOURCE_PRODUCERS,
        "shareholders",
        {"active": False, "group": "supplemental_company_sync"},
    )
    now = frozen_market_clock
    test_db.add_all([
        SchedulerWorkerState(id=1, heartbeat_at=now, running=True, missed_runs=0),
        SchedulerJobState(
            id="supplemental_company_sync", name="Supplemental", trigger="cron",
            next_run=now + timedelta(hours=5), last_at=now - timedelta(hours=19),
            last_outcome="partial",
        ),
    ])
    await test_db.commit()

    payload = (await client.get("/api/v1/market/data-sources/freshness")).json()
    holders = _source(payload, "shareholders")
    assert holders["source_eligibility"] == "pending"
    assert holders["scheduled_next_run_at"] is None
    assert holders["schedule_expires_at"] is None
    assert holders["last_job_outcome"] == "partial"  # outcome, not a source sync
    assert holders["next_sync"]  # configured cadence still present


@pytest.mark.asyncio
async def test_foreign_status_matches_across_both_routes(client, test_db, frozen_market_clock):
    """Workspace and Settings classify the same validated observation."""
    # Use a completed session beyond the seven-session threshold regardless of weekday.
    settled = date(2026, 11, 9)
    partial = frozen_market_clock.date() - timedelta(days=1)
    test_db.add_all([
        _completed_foreign_sync(settled),
        _completed_foreign_sync(partial, success=1, total=2),
        ForeignTrading(id=1, symbol="VNM", trade_date=settled, net_volume=100),
        ForeignTrading(id=2, symbol="FPT", trade_date=partial, net_volume=200),
    ])
    await test_db.commit()

    banner = (await client.get("/api/v1/market/freshness")).json()
    settings = (await client.get("/api/v1/market/data-sources/freshness")).json()
    bucket = _bucket(banner, "Foreign trading")
    source = _source(settings, "foreign_trading")
    assert bucket["status"] == source["status"] == "critical"
    assert bucket["reason"] == source["reason"] == "latest_sync_unsettled"
    assert bucket["settled_last_data_date"] == settled.isoformat()
    assert source["validated_last_updated"] == settled.isoformat()
    assert bucket["raw_last_data_date"] == partial.isoformat()
    assert bucket["raw_ahead_of_validation"] is True
    assert source["raw_last_updated"] == partial.isoformat()
    assert source["last_updated"].startswith(partial.isoformat())

def test_session_age_does_not_decay_over_a_market_closure(monkeypatch):
    """A Friday close remains current on the following Sunday."""
    from vnibb.api.v1 import market

    fixed = datetime(2026, 11, 29, 3, 0, 0)  # Sunday 10:00 ICT
    monkeypatch.setattr(market, "_utcnow_naive", lambda: fixed)
    assert market._session_age_days(date(2026, 11, 27), fixed) == (0.0, "market_sessions")
    assert market._session_age_days(date(2026, 11, 26), fixed) == (1.0, "market_sessions")
    # An unverified calendar year cannot claim a session count, so the number
    # ships with the calendar-day unit it was actually measured in. The clock is
    # past the 15:00 ICT close on Monday 10 Mar, so the expected session is the
    # same Monday rather than the Friday before it.
    unverified = datetime(2025, 3, 10, 9, 0, 0)
    assert market._session_age_days(date(2025, 3, 7), unverified) == (3.0, "calendar_days")
    # A date-only future observation is invalid, never negative-age fresh.
    assert market._public_age_days(date(2026, 11, 30), fixed, "ict_date") == (
        None, None, "future_observation"
    )


def test_session_age_falls_back_when_the_interval_crosses_a_venue_gap():
    """An uncertified closure in the interval cannot certify a session count."""
    from vnibb.api.v1 import market

    # Monday 30 Nov 2026, 10:00 ICT: the expected session is Friday 11-27.
    # 2026-11-24 is a HOSE closure absent from the shared holiday contract, so
    # an interval spanning it is unverified and cannot certify a session count.
    now = datetime(2026, 11, 30, 3, 0, 0)
    assert market._session_age_days(date(2026, 11, 23), now) == (4.0, "calendar_days")
    # An interval wholly after the gap is certified again: Thu 26 + Fri 27.
    assert market._session_age_days(date(2026, 11, 25), now) == (2.0, "market_sessions")


@pytest.mark.asyncio
async def test_missing_observation_is_unknown_and_does_not_hide_configured_cadence(
    client, test_db
):
    payload = (await client.get("/api/v1/market/data-sources/freshness")).json()
    for source in payload["sources"]:
        assert source["status"] == "unknown"
        assert source["next_sync_label"] == "Configured cadence"
        assert source["scheduled_next_run_at"] is None
        # Missing evidence is named, never invented.
        assert source["age_days"] is None
        assert source["age_basis"] is None
        assert source["last_updated"] is None
        # A storage-write instant is separate evidence and is never invented
        # from a missing row.
        if source["key"] == "company_events":
            assert source["event_storage_last_written_at"] is None
