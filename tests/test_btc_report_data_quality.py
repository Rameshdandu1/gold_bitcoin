"""Regressions for BTC hourly ownership and point-in-time report quality."""

from __future__ import annotations

import json
import zlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from marketintel.btc_context import observation
from marketintel.btc_reports import (
    BTCFiveMinuteReport,
    BTCReportMode,
    BTCReportScheduler,
    BTCReportService,
    split_telegram_sections,
)
from marketintel.config import Settings
from marketintel.delta import parse_book_message, parse_trade_message
from marketintel.models import Candle
from marketintel.storage import Store

FIXTURES = Path(__file__).parent / "fixtures" / "delta"


def settings(tmp_path, **updates) -> Settings:
    values = {
        "database_path": tmp_path / "market.sqlite3",
        "research_database_path": tmp_path / "research.sqlite3",
        "paper_database_path": tmp_path / "paper.sqlite3",
        "btc_five_minute_reports_enabled": True,
        "telegram_reports_enabled": False,
    }
    values.update(updates)
    return Settings(**values)


def candles(
    resolution: str,
    count: int,
    through: datetime,
    *,
    available_at: datetime | None = None,
    omit: set[datetime] | None = None,
) -> list[Candle]:
    minutes = {"5m": 5, "1h": 60}[resolution]
    start = through - timedelta(minutes=minutes * count)
    omitted = omit or set()
    rows: list[Candle] = []
    for index in range(count):
        opened = start + timedelta(minutes=minutes * index)
        if opened in omitted:
            continue
        middle = 60_000 + index * 3
        rows.append(
            Candle(
                symbol="BTCUSD",
                resolution=resolution,
                open_time=opened,
                open=middle - 1,
                high=middle + 4,
                low=middle - 3,
                close=middle + 2,
                volume_contracts=100 + index % 9,
                source="TEST_FIXTURE_NOT_LIVE",
                available_at_utc=available_at or through + timedelta(seconds=2),
            )
        )
    return rows


def journal(store: Store, resolution: str, rows: list[Candle], through: datetime) -> None:
    store.journal_rest_candles(
        source="TEST_FIXTURE_NOT_LIVE",
        symbol="BTCUSD",
        resolution=resolution,
        request_start=rows[0].open_time,
        request_end=through,
        response_available_at=max(row.available_at_utc for row in rows),
        candles=rows,
    )


def seed_current_delta_core(store: Store, close: datetime) -> None:
    micros = int((close - timedelta(seconds=1)).timestamp() * 1_000_000)
    trade, _ = parse_trade_message(
        {
            "type": "trades",
            "sy": "BTCUSD",
            "p": "70000",
            "s": "1",
            "r": "t",
            "t": micros,
            "ts": micros + 100,
        },
        received_at=close + timedelta(seconds=1),
    )
    store.append_raw_event(trade)
    payload = json.loads((FIXTURES / "websocket.json").read_text(encoding="utf-8"))["book_snapshot"]
    payload["ts"] = int((close - timedelta(seconds=1)).timestamp() * 1_000_000)
    book = parse_book_message(payload, received_at=close + timedelta(seconds=1))
    store.append_raw_event(book)


def test_515_five_minute_candles_and_zero_hourly_preserve_short_reading(tmp_path):
    close = datetime(2026, 11, 28, 18, 55, tzinfo=UTC)  # 00:25 IST
    app_settings = settings(tmp_path)
    store = Store(app_settings.database_path)
    journal(store, "5m", candles("5m", 515, close), close)

    report = BTCReportService(store, app_settings).generate(
        close,
        generated_at=close + timedelta(seconds=5),
        mode=BTCReportMode.REPLAY,
        revision="observed-515-zero-hourly",
    )

    assert report.short_bias != "UNAVAILABLE"
    assert report.medium_bias == "UNAVAILABLE"
    assert report.slow_bias == "UNAVAILABLE"
    assert report.posture == "UNAVAILABLE"
    assert report.source_quality == "INCOMPLETE"
    assert report.horizon_coverage["1h"].actual_count == 0
    assert report.horizon_coverage["1h"].required_count == 50
    assert report.horizon_coverage["1h"].reason == "missing history"
    assert report.horizon_coverage["4h"].actual_count == 0
    assert "0/50 closed hourly candles" in report.rendered_text
    assert "0/50 complete four-hour candles" in report.rendered_text

    legacy_payload = report.model_dump(
        exclude={"horizon_coverage", "optional_coverage", "required_failures", "advisories"}
    )
    restored = BTCFiveMinuteReport.model_validate(legacy_payload)
    assert restored.horizon_coverage == {}
    assert restored.optional_coverage == {}


def test_complete_current_delta_core_is_fresh_with_optional_sources_disabled(tmp_path):
    close = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    app_settings = settings(tmp_path)
    store = Store(app_settings.database_path)
    journal(store, "5m", candles("5m", 515, close), close)
    journal(store, "1h", candles("1h", 288, close), close)
    store.record_source_status(
        "delta_btc_hourly:BTCUSD", "AVAILABLE", "fixture complete", occurred_at=close
    )
    seed_current_delta_core(store, close)

    report = BTCReportService(store, app_settings).generate(
        close,
        generated_at=close + timedelta(seconds=5),
        mode=BTCReportMode.REPLAY,
        revision="fresh-core-optionals-disabled",
    )

    assert report.medium_bias != "UNAVAILABLE"
    assert report.slow_bias != "UNAVAILABLE"
    assert report.source_quality == "FRESH", report.required_failures
    assert report.horizon_coverage["1h"].actual_count >= 50
    assert report.horizon_coverage["4h"].actual_count >= 50
    assert report.horizon_coverage["1h"].state == "FRESH"
    assert report.horizon_coverage["4h"].state == "FRESH"
    assert report.horizon_coverage["1h"].last_fetch_attempt_utc is None
    assert report.advisories == (
        "The posture is deterministic and uncalibrated; it is not a probability or advice.",
    )
    assert report.optional_coverage["binance"] == "DISABLED"
    assert report.optional_coverage["coinbase"] == "DISABLED"
    assert report.optional_coverage["alternative_me"] == "DISABLED"
    assert report.optional_coverage["coinglass"] == "DISABLED"
    assert report.optional_coverage["marketaux"] == "DISABLED"
    assert report.optional_coverage["fred"] == "DISABLED"


def test_hourly_fetch_attempt_and_success_keep_their_factual_event_times(tmp_path):
    close = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    app_settings = settings(tmp_path)
    store = Store(app_settings.database_path)
    journal(store, "5m", candles("5m", 515, close), close)
    journal(store, "1h", candles("1h", 288, close), close)
    store.record_source_status(
        "delta_btc_hourly_fetch:BTCUSD",
        "FETCHING",
        "attempt=1",
        occurred_at=close + timedelta(seconds=1),
    )
    store.record_source_status(
        "delta_btc_hourly_fetch:BTCUSD",
        "AVAILABLE",
        "hourly history repaired",
        occurred_at=close + timedelta(seconds=3),
    )

    report = BTCReportService(store, app_settings).generate(
        close,
        generated_at=close + timedelta(seconds=5),
        mode=BTCReportMode.REPLAY,
        revision="factual-fetch-clocks",
    )

    coverage = report.horizon_coverage["1h"]
    assert coverage.last_fetch_attempt_utc == close + timedelta(seconds=1)
    assert coverage.last_fetch_success_utc == close + timedelta(seconds=3)
    assert "fetch attempt=2026-11-28T12:00:01+00:00" in report.rendered_text
    assert "fetch success=2026-11-28T12:00:03+00:00" in report.rendered_text
    assert "latest eligible close=2026-11-28T12:00:00+00:00" in report.rendered_text


def test_optional_source_reasons_use_configuration_and_safe_health_evidence(tmp_path):
    close = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    app_settings = settings(
        tmp_path,
        binance_context_enabled=True,
        alternative_me_context_enabled=True,
        coinglass_enabled=True,
        marketaux_context_enabled=True,
        marketaux_api_key="fixture-key-not-live",
    )
    store = Store(app_settings.database_path)
    journal(store, "5m", candles("5m", 515, close), close)
    stale_story = "prior successful story must not survive a later access denial"
    store.append_btc_context_observations(
        [
            observation(
                source="marketaux_news",
                venue="Marketaux",
                instrument="BTC",
                metric="headline",
                value=stale_story,
                unit="text",
                effective_at=close - timedelta(minutes=1),
                received_at=close - timedelta(minutes=1),
                coverage="fixture prior success",
                source_url="TEST_FIXTURE_NOT_LIVE",
            )
        ]
    )
    store.record_source_status(
        "btc_context:binance_spot",
        "UNAVAILABLE",
        "Bounded public context poll failed: TimeoutException",
        occurred_at=close,
    )
    store.record_source_status(
        "btc_context:marketaux",
        "ACCESS_DENIED",
        "Provider access denied",
        occurred_at=close,
    )
    store.record_source_status(
        "btc_context:alternative_me",
        "UNAVAILABLE",
        "Bounded public context poll failed: TimeoutException",
        occurred_at=close,
    )

    report = BTCReportService(store, app_settings).generate(
        close,
        generated_at=close + timedelta(seconds=5),
        mode=BTCReportMode.REPLAY,
        revision="optional-source-reasons",
    )

    assert report.optional_coverage["binance"] == "FAILED"
    assert report.optional_coverage["coinglass"] == "MISSING_CREDENTIALS"
    assert report.optional_coverage["marketaux"] == "ACCESS_DENIED"
    assert report.optional_coverage["alternative_me"] == "FAILED"
    assert report.optional_coverage["coinbase"] == "DISABLED"
    assert "fixture-key-not-live" not in report.rendered_text
    assert stale_story not in report.rendered_text


def test_enabled_binance_futures_failure_is_not_masked_by_disabled_spot_history(tmp_path):
    close = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    app_settings = settings(
        tmp_path,
        binance_context_enabled=False,
        binance_futures_context_enabled=True,
    )
    store = Store(app_settings.database_path)
    journal(store, "5m", candles("5m", 515, close), close)
    store.append_btc_context_observations(
        [
            observation(
                source="binance_spot_rest_klines",
                venue="Binance spot",
                instrument="BTCUSDT",
                metric="spot_close",
                value="77777",
                unit="USDT per BTC",
                effective_at=close - timedelta(minutes=5),
                received_at=close - timedelta(minutes=5),
                coverage="old disabled adapter observation",
                source_url="TEST_FIXTURE_NOT_LIVE",
            )
        ]
    )
    store.record_source_status(
        "btc_context:binance_spot",
        "AVAILABLE",
        "old adapter success",
        occurred_at=close - timedelta(minutes=5),
    )
    store.record_source_status(
        "btc_context:binance_futures",
        "UNAVAILABLE",
        "current adapter failure",
        occurred_at=close,
    )

    report = BTCReportService(store, app_settings).generate(
        close,
        generated_at=close + timedelta(seconds=5),
        mode=BTCReportMode.REPLAY,
        revision="enabled-binance-health-only",
    )

    assert report.optional_coverage["binance"] == "FAILED"
    assert report.indicators["binance_spot_close"] is None
    assert "77777" not in report.rendered_text


@pytest.mark.parametrize(
    ("omit_offset", "expected_state", "reason_fragment"),
    [
        (timedelta(hours=25), "GAPPED", "internal gap"),
        (timedelta(hours=1), "STALE", "stale tail"),
    ],
)
def test_hourly_gap_and_stale_tail_fail_closed(
    tmp_path, omit_offset, expected_state, reason_fragment
):
    close = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    app_settings = settings(tmp_path)
    store = Store(app_settings.database_path)
    journal(store, "5m", candles("5m", 515, close), close)
    missing_open = close - omit_offset
    hourly = candles("1h", 288, close, omit={missing_open})
    journal(store, "1h", hourly, close)

    report = BTCReportService(store, app_settings).generate(
        close,
        generated_at=close + timedelta(seconds=5),
        mode=BTCReportMode.REPLAY,
        revision=f"{expected_state.lower()}-hourly",
    )

    assert report.horizon_coverage["1h"].state == expected_state
    assert reason_fragment in report.horizon_coverage["1h"].reason
    assert report.medium_bias == "UNAVAILABLE"
    assert report.source_quality == "INCOMPLETE"


def test_open_four_hour_bucket_is_excluded_and_reason_is_counted(tmp_path):
    close = datetime(2026, 11, 28, 10, 5, tzinfo=UTC)
    app_settings = settings(tmp_path)
    store = Store(app_settings.database_path)
    journal(store, "5m", candles("5m", 515, close), close)
    # 199 hours cannot form 50 complete UTC-aligned four-hour bars at this boundary.
    journal(store, "1h", candles("1h", 199, close.replace(minute=0)), close)

    report = BTCReportService(store, app_settings).generate(
        close,
        generated_at=close + timedelta(seconds=5),
        mode=BTCReportMode.REPLAY,
        revision="open-four-hour-bucket",
    )

    assert report.horizon_coverage["4h"].actual_count == 49
    assert report.horizon_coverage["4h"].required_count == 50
    assert report.slow_bias == "UNAVAILABLE"
    assert "49/50 complete four-hour candles" in report.rendered_text


def test_late_hourly_backfill_never_rewrites_old_report_and_supports_next_slot(tmp_path):
    close = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    app_settings = settings(tmp_path)
    store = Store(app_settings.database_path)
    journal(store, "5m", candles("5m", 515, close), close)
    prior_hour = close - timedelta(hours=1)
    journal(store, "1h", candles("1h", 287, prior_hour), prior_hour)
    service = BTCReportService(store, app_settings)
    original = service.generate(close, generated_at=close + timedelta(seconds=5))
    original_payload = original.model_dump(mode="json")
    assert original.horizon_coverage["1h"].state == "STALE"

    received = close + timedelta(minutes=2)
    late_hourly = candles("1h", 288, close, available_at=received)
    store.journal_rest_candles(
        source="LATE_TEST_FIXTURE_NOT_LIVE",
        symbol="BTCUSD",
        resolution="1h",
        request_start=late_hourly[0].open_time,
        request_end=close,
        response_available_at=received,
        candles=late_hourly,
    )
    same = service.generate(close, generated_at=received)
    assert same.model_dump(mode="json") == original_payload

    diagnostic = service.generate(
        close,
        generated_at=received,
        mode=BTCReportMode.REPLAY,
        revision="late-arrival-diagnostic",
    )
    assert diagnostic.horizon_coverage["1h"].state == "AFTER_CUTOFF"
    assert diagnostic.horizon_coverage["1h"].reason == "data arrived after cutoff"

    next_close = close + timedelta(minutes=5)
    journal(store, "5m", candles("5m", 515, next_close), next_close)
    following = service.generate(
        next_close,
        generated_at=next_close + timedelta(seconds=5),
        mode=BTCReportMode.REPLAY,
        revision="after-late-backfill",
    )
    assert following.horizon_coverage["1h"].state == "FRESH"
    assert following.horizon_coverage["4h"].state == "FRESH"
    assert following.medium_bias != "UNAVAILABLE"
    assert following.slow_bias != "UNAVAILABLE"


def test_post_close_order_book_event_never_enters_the_saved_slot(tmp_path):
    close = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    app_settings = settings(tmp_path)
    store = Store(app_settings.database_path)
    journal(store, "5m", candles("5m", 515, close), close)
    journal(store, "1h", candles("1h", 288, close), close)
    seed_current_delta_core(store, close)

    payload = json.loads((FIXTURES / "websocket.json").read_text(encoding="utf-8"))["book_snapshot"]
    payload["ts"] = int((close + timedelta(seconds=1)).timestamp() * 1_000_000)
    payload["seq"] = 6200
    payload["b"] = [["99999", "1"]]
    payload["a"] = [["100000", "1"]]
    payload["cs"] = zlib.crc32(b"100000:1|99999:1") & 0xFFFFFFFF
    late = parse_book_message(payload, received_at=close + timedelta(seconds=2))
    store.append_raw_event(late)

    report = BTCReportService(store, app_settings).generate(
        close,
        generated_at=close + timedelta(seconds=5),
        mode=BTCReportMode.REPLAY,
        revision="post-close-book-excluded",
    )

    assert report.indicators["best_bid"] == "16918.00"
    assert report.indicators["best_ask"] == "16919.00"


def test_long_optional_context_cannot_block_report_generation(tmp_path):
    close = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    app_settings = settings(
        tmp_path,
        marketaux_context_enabled=True,
        marketaux_api_key="fixture-key-not-live",
        telegram_report_max_message_length=1500,
    )
    store = Store(app_settings.database_path)
    journal(store, "5m", candles("5m", 515, close), close)
    journal(store, "1h", candles("1h", 288, close), close)
    rows = [
        observation(
            source="marketaux_news",
            venue="Marketaux",
            instrument="BTC",
            metric=f"headline_{index}",
            value=f"fixture-{index}-" + "x" * 500,
            unit="text",
            effective_at=close - timedelta(minutes=index + 1),
            received_at=close - timedelta(minutes=index + 1),
            coverage="fixture context " + "y" * 500,
            source_url="TEST_FIXTURE_NOT_LIVE",
        )
        for index in range(10)
    ]
    store.append_btc_context_observations(rows)
    store.record_source_status(
        "btc_context:marketaux", "AVAILABLE", "fixture complete", occurred_at=close
    )

    report = BTCReportService(store, app_settings).generate(
        close,
        generated_at=close + timedelta(seconds=5),
        mode=BTCReportMode.REPLAY,
        revision="bounded-context-rendering",
    )

    parts = split_telegram_sections(
        report.sections, maximum_length=app_settings.telegram_report_max_message_length
    )
    assert max(map(len, parts)) <= app_settings.telegram_report_max_message_length
    assert "complete report remains in dashboard" in "\n".join(parts)


class FakeHourlyREST:
    def __init__(self, rows: list[Candle], failures: int = 0):
        self.rows = rows
        self.failures = failures
        self.calls: list[tuple[datetime, datetime]] = []

    async def historical_candles(self, symbol, resolution, start, end):
        assert symbol == "BTCUSD"
        assert resolution == "1h"
        self.calls.append((start, end))
        if self.failures:
            self.failures -= 1
            raise TimeoutError("fixture timeout")
        return [row for row in self.rows if start <= row.open_time < end]


@pytest.mark.asyncio
async def test_hourly_owner_backfills_refreshes_and_restart_deduplicates(tmp_path):
    from marketintel.worker import sync_btc_hourly_history_once

    now = datetime(2026, 11, 28, 12, 2, tzinfo=UTC)
    app_settings = settings(tmp_path, live_ingestion_enabled=True)
    store = Store(app_settings.database_path)
    available = now - timedelta(minutes=1)
    rows = candles("1h", 288, now.replace(minute=0), available_at=available)
    first_rest = FakeHourlyREST(rows)
    first = await sync_btc_hourly_history_once(
        app_settings, store, "BTCUSD", rest=first_rest, now=now, clock=lambda: now
    )
    assert first.fetched_candles == 288
    assert len(first_rest.calls) == 1
    assert store.source_health("delta_btc_hourly_fetch:BTCUSD")["state"] == "AVAILABLE"

    restarted = Store(app_settings.database_path)
    second_rest = FakeHourlyREST(rows)
    second = await sync_btc_hourly_history_once(
        app_settings, restarted, "BTCUSD", rest=second_rest, now=now, clock=lambda: now
    )
    assert second.fetched_candles == 0
    assert second_rest.calls == []
    assert len(restarted.latest_rest_candles(symbol="BTCUSD", resolution="1h", through=now)) == 288

    next_hour = now + timedelta(hours=1)
    next_rows = rows + candles(
        "1h", 1, next_hour.replace(minute=0), available_at=next_hour - timedelta(minutes=1)
    )
    refresh_rest = FakeHourlyREST(next_rows)
    refreshed = await sync_btc_hourly_history_once(
        app_settings,
        restarted,
        "BTCUSD",
        rest=refresh_rest,
        now=next_hour,
        clock=lambda: next_hour,
    )
    assert refreshed.fetched_candles == 1
    assert len(refresh_rest.calls) == 1


@pytest.mark.asyncio
async def test_hourly_timeout_does_not_block_report_or_queue_stopped_alert(tmp_path):
    from marketintel.worker import sync_btc_hourly_history_once

    close = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    now = close + timedelta(seconds=2)
    app_settings = settings(tmp_path, live_ingestion_enabled=True)
    store = Store(app_settings.database_path)
    store.set_btc_alerts_enabled(False, now=close - timedelta(minutes=1))
    waits: list[float] = []
    current_clock = now

    def clock() -> datetime:
        return current_clock

    def advance(seconds: float) -> None:
        nonlocal current_clock
        waits.append(seconds)
        current_clock += timedelta(seconds=seconds)

    result = await sync_btc_hourly_history_once(
        app_settings,
        store,
        "BTCUSD",
        rest=FakeHourlyREST([], failures=3),
        now=now,
        sleep=advance,
        clock=clock,
    )
    assert result.state == "FAILED"
    assert waits == [1.0, 2.0]
    assert store.source_health("delta_btc_hourly:BTCUSD")["state"] == "UNAVAILABLE"
    fetch_health = store.source_health_as_of("delta_btc_hourly_fetch:BTCUSD", through=current_clock)
    assert fetch_health["last_attempt_at_utc"] == (now + timedelta(seconds=3)).isoformat()

    journal(store, "5m", candles("5m", 515, close), close)
    assert await BTCReportScheduler(store, app_settings).run_once(
        owner="fixture", now=close + timedelta(seconds=5)
    )
    report = store.latest_btc_report()
    assert report is not None
    assert report.horizon_coverage["1h"].reason == "failed request"
    assert store.btc_report_delivery(report.report_id)["status"] == "SUPPRESSED"
