"""Deterministic five-minute BTC publication and Telegram delivery contracts."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient

from marketintel.api import create_app
from marketintel.btc_context import (
    BTCContextCollector,
    observation,
    parse_binance_spot_klines,
)
from marketintel.btc_reports import (
    BTCReportMode,
    BTCReportScheduler,
    BTCReportService,
    FakeTelegramTransport,
    TelegramBotTransport,
    TelegramReportWorker,
    TelegramTransientError,
    aligned_report_slot,
    binance_net_taker_quote_flow,
    long_liquidation_share,
    split_telegram_sections,
)
from marketintel.config import Settings
from marketintel.models import Candle
from marketintel.storage import Store


def _settings(tmp_path, **updates):
    values = {
        "database_path": tmp_path / "market.sqlite3",
        "research_database_path": tmp_path / "research.sqlite3",
        "paper_database_path": tmp_path / "paper.sqlite3",
        "operator_username": "operator",
        "operator_password": "fixture-password",
        "btc_five_minute_reports_enabled": True,
        "telegram_reports_enabled": False,
    }
    values.update(updates)
    return Settings(**values)


def _candles(symbol: str, resolution: str, count: int, through: datetime) -> list[Candle]:
    minutes = {"5m": 5, "1h": 60}[resolution]
    start = through - timedelta(minutes=minutes * count)
    rows = []
    for index in range(count):
        open_time = start + timedelta(minutes=minutes * index)
        middle = 60_000 + index * 3
        rows.append(
            Candle(
                symbol=symbol,
                resolution=resolution,
                open_time=open_time,
                open=middle - 1,
                high=middle + 4,
                low=middle - 3,
                close=middle + 2,
                volume_contracts=100 + (index % 9),
                source="TEST_FIXTURE_NOT_LIVE",
                available_at_utc=through + timedelta(seconds=2),
            )
        )
    return rows


def _seed(store: Store, close: datetime) -> None:
    available = close + timedelta(seconds=2)
    for resolution, count in (("5m", 260), ("1h", 240)):
        rows = _candles("BTCUSD", resolution, count, close)
        store.journal_rest_candles(
            source="TEST_FIXTURE_NOT_LIVE",
            symbol="BTCUSD",
            resolution=resolution,
            request_start=rows[0].open_time,
            request_end=close,
            response_available_at=available,
            candles=rows,
        )


def test_slot_alignment_waits_for_grace_and_is_utc():
    assert aligned_report_slot(
        datetime(2026, 11, 28, 10, 0, 4, tzinfo=UTC), grace_seconds=5
    ) == datetime(2026, 11, 28, 9, 55, tzinfo=UTC)
    assert aligned_report_slot(
        datetime(2026, 11, 28, 10, 5, 5, tzinfo=UTC), grace_seconds=5
    ) == datetime(2026, 11, 28, 10, 5, tzinfo=UTC)
    with pytest.raises(ValueError, match="timezone aware"):
        aligned_report_slot(datetime(2026, 11, 28, 10, 5), grace_seconds=5)


def test_source_specific_flow_formulas_and_zero_denominators():
    assert binance_net_taker_quote_flow(Decimal("10000000"), Decimal("6000000")) == Decimal(
        "2000000"
    )
    assert binance_net_taker_quote_flow(Decimal("8000000"), Decimal("3000000")) == Decimal(
        "-2000000"
    )
    assert long_liquidation_share(Decimal("3"), Decimal("1")) == Decimal("0.75")
    assert long_liquidation_share(Decimal("0"), Decimal("0")) is None
    with pytest.raises(ValueError, match="internally consistent"):
        binance_net_taker_quote_flow(Decimal("1"), Decimal("2"))


def test_binance_complete_equal_length_flow_windows_and_point_in_time_cutoff(tmp_path):
    close = datetime(2026, 11, 28, 10, 0, tzinfo=UTC)
    rows = []
    for index in range(12):
        opened = close - timedelta(minutes=5 * (12 - index))
        rows.append(
            [
                int(opened.timestamp() * 1000),
                "60000",
                "60100",
                "59900",
                "60010",
                "1",
                int((opened + timedelta(minutes=5)).timestamp() * 1000) - 1,
                "10000000",
                10,
                "0.5",
                "6000000",
            ]
        )
    # This next, unclosed row must not leak into the published interval.
    rows.append(
        [
            int(close.timestamp() * 1000),
            "60010",
            "60200",
            "60000",
            "60100",
            "1",
            int((close + timedelta(minutes=5)).timestamp() * 1000) - 1,
            "999999999",
            10,
            "0.5",
            "0",
        ]
    )
    observations = parse_binance_spot_klines(
        rows, cutoff=close, received_at=close + timedelta(seconds=2)
    )
    metrics = {item.metric: item for item in observations}
    assert metrics["spot_net_taker_quote_flow_5m"].value == "2000000"
    assert metrics["spot_net_taker_quote_flow_1h"].value == "24000000"
    assert metrics["spot_taker_buy_quote_ratio_5m"].value == "0.6"
    assert metrics["spot_taker_buy_quote_ratio_1h"].value == "0.6"
    assert "spot_net_taker_quote_flow_24h" not in metrics
    assert metrics["spot_net_taker_quote_flow_1h"].coverage == "12/12 complete 5m klines"

    store = Store(_settings(tmp_path).database_path)
    store.append_btc_context_observations(observations)
    late = observation(
        source="binance_spot_rest_klines",
        venue="Binance spot",
        instrument="BTCUSDT",
        metric="spot_close",
        value="99999",
        unit="USDT per BTC",
        effective_at=close,
        received_at=close + timedelta(seconds=6),
        coverage="late fixture",
        source_url="TEST_FIXTURE_NOT_LIVE",
    )
    store.append_btc_context_observations([late])
    visible = store.btc_context_as_of(close + timedelta(seconds=5))
    close_row = next(item for item in visible if item["metric"] == "spot_close")
    assert close_row["value"] == "60010"


@pytest.mark.asyncio
async def test_optional_provider_failure_does_not_block_healthy_provider(tmp_path):
    now = datetime.now(UTC).replace(microsecond=0)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "data-api.binance.vision":
            return httpx.Response(503, request=request)
        if request.url.host == "api.exchange.coinbase.com":
            opened = int((now - timedelta(minutes=5)).timestamp())
            return httpx.Response(
                200,
                json=[[opened, "59900", "60100", "60000", "60010", "2"]],
                request=request,
            )
        raise AssertionError(f"unexpected URL {request.url}")

    settings = _settings(
        tmp_path,
        binance_context_enabled=True,
        coinbase_context_enabled=True,
    )
    store = Store(settings.database_path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        rows = await BTCContextCollector(store, settings, client=client).collect_once(cutoff=now)
    assert [row.source for row in rows] == ["coinbase_exchange_rest_candles"]
    assert store.source_health("btc_context:binance_spot")["state"] == "UNAVAILABLE"
    assert store.source_health("btc_context:coinbase_spot")["state"] == "AVAILABLE"


def test_report_is_point_in_time_immutable_and_compares_previous_slot(tmp_path):
    settings = _settings(tmp_path)
    store = Store(settings.database_path)
    service = BTCReportService(store, settings)
    first_close = datetime(2026, 11, 28, 10, 0, tzinfo=UTC)
    _seed(store, first_close)

    first = service.generate(first_close, generated_at=first_close + timedelta(seconds=5))
    assert first.status == "GENERATED"
    assert first.previous_report_id is None
    assert first.comparison_summary == "No prior scheduled report is available."
    assert len(first.sections) == 7
    assert "uncalibrated" in first.rendered_text.lower()
    assert "TEST_FIXTURE_NOT_LIVE" in first.rendered_text

    # A late observation with pre-close candle times is outside the first publication boundary.
    late = _candles("BTCUSD", "5m", 260, first_close)
    store.journal_rest_candles(
        source="LATE_TEST_FIXTURE_NOT_LIVE",
        symbol="BTCUSD",
        resolution="5m",
        request_start=late[0].open_time,
        request_end=first_close,
        response_available_at=first_close + timedelta(seconds=6),
        candles=late,
    )
    retry = service.generate(first_close, generated_at=first_close + timedelta(seconds=20))
    assert retry.report_id == first.report_id
    assert retry.evidence_digest == first.evidence_digest

    second_close = first_close + timedelta(minutes=5)
    _seed(store, second_close)
    second = service.generate(second_close, generated_at=second_close + timedelta(seconds=5))
    assert second.previous_report_id == first.report_id
    assert "Previous slot" in second.comparison_summary
    assert len(store.btc_report_history(limit=20)) == 2


def test_midnight_utc_slot_has_unambiguous_ist_display(tmp_path):
    settings = _settings(tmp_path)
    store = Store(settings.database_path)
    close = datetime(2026, 11, 28, 0, 0, tzinfo=UTC)
    _seed(store, close)

    report = BTCReportService(store, settings).generate(
        close, generated_at=close + timedelta(seconds=5)
    )

    assert report.scheduled_close_utc == close
    assert report.display_time_ist == "2026-11-28 05:30:00 IST"
    assert report.market_cutoff_utc == close
    assert report.publication_cutoff_utc == close + timedelta(seconds=5)


def test_atomic_report_and_delivery_conflict_detection(tmp_path):
    settings = _settings(tmp_path)
    store = Store(settings.database_path)
    close = datetime(2026, 11, 28, 10, 0, tzinfo=UTC)
    _seed(store, close)
    report = BTCReportService(store, settings).generate(
        close, generated_at=close + timedelta(seconds=5)
    )
    delivery = store.btc_report_delivery(report.report_id)
    assert delivery is not None
    assert delivery["status"] == "SUPPRESSED"
    with pytest.raises(ValueError, match="immutable report conflict"):
        store.persist_btc_report(
            report.model_copy(update={"rendered_text": report.rendered_text + " altered"}),
            destination_id="telegram:unconfigured",
            parts=(report.rendered_text + " altered",),
            delivery_enabled=False,
        )


def test_concurrent_workers_converge_on_one_original(tmp_path):
    settings = _settings(tmp_path)
    store = Store(settings.database_path)
    close = datetime(2026, 11, 28, 10, 0, tzinfo=UTC)
    _seed(store, close)

    def generate():
        return BTCReportService(Store(settings.database_path), settings).generate(
            close, generated_at=close + timedelta(seconds=5)
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        reports = list(pool.map(lambda _: generate(), range(2)))
    assert reports[0].report_id == reports[1].report_id
    assert len(store.btc_report_history(limit=10)) == 1


def test_telegram_parts_ack_retry_and_ambiguous_timeout(tmp_path):
    settings = _settings(
        tmp_path,
        telegram_reports_enabled=True,
        telegram_bot_token="fixture-token",
        telegram_chat_id="fixture-chat",
        telegram_report_max_attempts=3,
        telegram_report_max_message_length=1500,
        telegram_report_delivery_format="HTML_COMPATIBILITY",
    )
    store = Store(settings.database_path)
    close = datetime(2026, 11, 28, 10, 0, tzinfo=UTC)
    _seed(store, close)
    report = BTCReportService(store, settings).generate(
        close, generated_at=close + timedelta(seconds=5)
    )
    transport = FakeTelegramTransport(outcomes=["message-1", "TRANSIENT", "message-2"])
    # Fresh store instance proves restart recovery after atomic persistence and before send.
    worker = TelegramReportWorker(Store(settings.database_path), settings, transport=transport)

    assert worker.run_once_sync(owner="fixture", now=close + timedelta(seconds=6))
    assert worker.run_once_sync(owner="fixture", now=close + timedelta(seconds=7))
    pending = store.btc_report_delivery(report.report_id)
    assert all(part["payload_type"] == "HTML_V1" for part in pending["parts"])
    assert pending["parts"][0]["status"] == "ACKNOWLEDGED"
    assert pending["parts"][1]["status"] == "RETRY"
    for second in range(10, 20):
        if store.btc_report_delivery(report.report_id)["status"] == "ACKNOWLEDGED":
            break
        assert worker.run_once_sync(owner="fixture", now=close + timedelta(seconds=second))
    assert store.btc_report_delivery(report.report_id)["status"] == "ACKNOWLEDGED"


def test_telegram_ambiguous_ack_is_not_blindly_retried(tmp_path):
    settings = _settings(
        tmp_path,
        telegram_reports_enabled=True,
        telegram_bot_token="fixture-token",
        telegram_chat_id="fixture-chat",
    )
    store = Store(settings.database_path)
    close = datetime(2026, 11, 28, 10, 0, tzinfo=UTC)
    _seed(store, close)
    report = BTCReportService(store, settings).generate(
        close, generated_at=close + timedelta(seconds=5)
    )
    worker = TelegramReportWorker(
        store, settings, transport=FakeTelegramTransport(outcomes=["UNKNOWN"])
    )
    assert worker.run_once_sync(owner="fixture", now=close + timedelta(seconds=6))
    assert store.btc_report_delivery(report.report_id)["status"] == "RECEIPT_UNKNOWN"
    assert not worker.run_once_sync(owner="fixture", now=close + timedelta(seconds=30))


@pytest.mark.asyncio
async def test_telegram_429_exposes_provider_retry_after():
    def handler(request: httpx.Request) -> httpx.Response:
        assert "fixture-token" in str(request.url)
        return httpx.Response(
            429,
            json={"ok": False, "parameters": {"retry_after": 17}},
            request=request,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        transport = TelegramBotTransport(client)
        with pytest.raises(TelegramTransientError) as error:
            await transport.send(token="fixture-token", chat_id="fixture-chat", text="fixture")
    assert error.value.retry_after_seconds == 17


def test_split_only_on_section_boundaries_and_seven_day_schedule_unique():
    sections = tuple(f"Section {index}\n" + ("x" * 900) for index in range(1, 8))
    parts = split_telegram_sections(sections, maximum_length=2000)
    assert len(parts) > 1
    assert all(len(part) <= 2000 for part in parts)
    assert "Section 1" in parts[0]
    start = datetime(2026, 11, 1, tzinfo=UTC)
    slots = {start + timedelta(minutes=5 * index) for index in range(7 * 24 * 12)}
    assert len(slots) == 2016


def test_telegram_truncation_reserves_numbered_part_header():
    parts = split_telegram_sections(("A" * 2000, "B" * 2000), maximum_length=256)
    assert len(parts) == 2
    assert all(len(part) <= 256 for part in parts)
    assert all("complete report remains in dashboard" in part for part in parts)


@pytest.mark.asyncio
async def test_seven_day_recovery_accounts_for_2016_slots_without_phone_flood(tmp_path):
    settings = _settings(tmp_path)
    store = Store(settings.database_path)
    service = BTCReportService(store, settings)
    start = datetime(2026, 11, 1, 0, 5, tzinfo=UTC)
    _seed(store, start)
    service.generate(start, generated_at=start + timedelta(seconds=5))
    final = start + timedelta(minutes=5 * 2015)

    assert await BTCReportScheduler(store, settings).run_once(
        owner="fixture", now=final + timedelta(seconds=5)
    )
    status = store.btc_report_schedule_status(limit=5)
    assert status["slots"] == {"DEGRADED": 1, "GENERATED": 1, "MISSED": 2014}
    assert sum(status["slots"].values()) == 2016
    assert status["deliveries"] == {"SUPPRESSED": 2}


def test_authenticated_latest_history_and_delivery_api(tmp_path):
    settings = _settings(tmp_path)
    store = Store(settings.database_path)
    close = datetime(2026, 11, 28, 10, 0, tzinfo=UTC)
    _seed(store, close)
    report = BTCReportService(store, settings).generate(
        close, generated_at=close + timedelta(seconds=5), mode=BTCReportMode.REPLAY
    )
    client = TestClient(create_app(settings, store))
    assert client.get("/api/reports/btc/latest").status_code == 401
    auth = ("operator", "fixture-password")
    latest = client.get("/api/reports/btc/latest", auth=auth)
    assert latest.status_code == 200
    assert latest.json()["report_id"] == report.report_id
    assert len(client.get("/api/reports/btc/history", auth=auth).json()) == 1
    status = client.get("/api/reports/btc/status", auth=auth)
    assert status.status_code == 200
    assert status.json()["slots"] == {"GENERATED": 1}
    assert status.json()["deliveries"] == {"SUPPRESSED": 1}
    delivery = client.get(f"/api/reports/btc/{report.report_id}/delivery", auth=auth)
    assert delivery.status_code == 200


def test_stop_discards_retries_and_paused_slots_across_restart(tmp_path):
    settings = _settings(
        tmp_path,
        telegram_reports_enabled=True,
        telegram_bot_token="fixture",
        telegram_chat_id="chat",
    )
    store = Store(settings.database_path)
    service = BTCReportService(store, settings)
    close = datetime(2026, 11, 28, 10, tzinfo=UTC)
    first = service.generate(close, generated_at=close + timedelta(seconds=5))
    worker = TelegramReportWorker(store, settings, transport=FakeTelegramTransport(["TRANSIENT"]))
    assert worker.run_once_sync(owner="w", now=close + timedelta(seconds=6))
    store.set_btc_alerts_enabled(False, now=close + timedelta(seconds=7))
    restarted = Store(settings.database_path)
    assert not restarted.btc_alert_control()["enabled"]
    paused_close = close + timedelta(minutes=5)
    paused = service.generate(paused_close, generated_at=paused_close + timedelta(seconds=5))
    assert not worker.run_once_sync(owner="w", now=paused_close)
    restarted.set_btc_alerts_enabled(True, now=paused_close + timedelta(seconds=6))
    assert not worker.run_once_sync(owner="w", now=paused_close + timedelta(seconds=7))
    for report in (first, paused):
        assert store.btc_report_delivery(report.report_id)["status"] == "SUPPRESSED"
    next_close = paused_close + timedelta(minutes=5)
    service.generate(next_close, generated_at=next_close + timedelta(seconds=5))
    assert worker.run_once_sync(owner="w", now=next_close + timedelta(seconds=6))


def test_alert_control_requires_authenticated_request(tmp_path):
    settings = _settings(tmp_path)
    client = TestClient(create_app(settings, Store(settings.database_path)))
    url = "/api/reports/btc/alerts"
    assert client.put(url, json={"enabled": False}).status_code == 401
    auth = ("operator", "fixture-password")
    assert client.get(url, auth=auth).json()["enabled"] is True
    stopped = client.put(url, auth=auth, json={"enabled": False}).json()
    assert stopped["enabled"] is False
    assert client.put(url, auth=auth, json={"enabled": False}).json() == stopped
    assert client.get(url, auth=auth).json() == stopped
    assert client.put(url, auth=auth, json={"enabled": True}).json()["enabled"]


@pytest.mark.parametrize("outcome", ["ACKNOWLEDGED", "RETRY"])
def test_stop_during_multipart_delivery_preserves_receipt_and_blocks_retries(tmp_path, outcome):
    settings = _settings(
        tmp_path,
        telegram_reports_enabled=True,
        telegram_bot_token="fixture",
        telegram_chat_id="chat",
        telegram_report_max_message_length=1500,
        telegram_report_delivery_format="HTML_COMPATIBILITY",
    )
    store = Store(settings.database_path)
    close = datetime(2026, 11, 28, 10, tzinfo=UTC)
    _seed(store, close)
    report = BTCReportService(store, settings).generate(
        close, generated_at=close + timedelta(seconds=5)
    )
    part = store.claim_btc_report_part("w", now=close, lease_seconds=30)
    assert store.btc_part_can_send(part)
    store.set_btc_alerts_enabled(False, now=close)
    store.set_btc_alerts_enabled(True, now=close + timedelta(seconds=1))
    assert not store.btc_part_can_send(part)
    store.finish_btc_report_part(part, status=outcome, now=close + timedelta(seconds=2))
    delivery = store.btc_report_delivery(report.report_id)
    assert delivery["status"] == "SUPPRESSED"
    assert delivery["parts"][0]["status"] == (
        "ACKNOWLEDGED" if outcome == "ACKNOWLEDGED" else "SUPPRESSED"
    )
    assert (
        store.claim_btc_report_part("w", now=close + timedelta(minutes=1), lease_seconds=30) is None
    )
