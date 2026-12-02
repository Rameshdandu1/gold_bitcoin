"""Point-in-time contracts for the independent BTC ten-minute publisher."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from marketintel.api import create_app
from marketintel.btc_reports import (
    BTCFiveMinuteReport,
    BTCReportMode,
    BTCReportStatus,
    HorizonCoverage,
    SourceProvenance,
    TelegramReceiptUnknown,
)
from marketintel.btc_ten_minute_reports import (
    BTCTenMinuteChange,
    BTCTenMinuteReportService,
    BTCTenMinuteScheduler,
    BTCTenMinuteTelegramWorker,
    TenMinuteNarrationOutput,
    TenMinuteNarrationReply,
    aligned_ten_minute_slot,
)
from marketintel.config import Settings
from marketintel.models import Candle
from marketintel.review import TokenUsage
from marketintel.storage import Store


def _settings(tmp_path, **updates) -> Settings:
    values = {
        "database_path": tmp_path / "market.sqlite3",
        "research_database_path": tmp_path / "research.sqlite3",
        "paper_database_path": tmp_path / "paper.sqlite3",
        "operator_username": "operator",
        "operator_password": "fixture-password",
        "btc_ten_minute_reports_enabled": True,
        "btc_ten_minute_telegram_enabled": False,
    }
    values.update(updates)
    return Settings(**values)


def _coverage() -> HorizonCoverage:
    return HorizonCoverage(
        state="FRESH",
        actual_count=50,
        required_count=50,
        latest_eligible_close_utc=datetime(2026, 12, 2, 9, 0, tzinfo=UTC),
        reason="fixture coverage",
    )


def _five_minute_report(
    close: datetime,
    *,
    report_id: str,
    short_bias: str = "NEUTRAL",
    medium_bias: str = "NEUTRAL",
    slow_bias: str = "NEUTRAL",
    net_flow: str = "0",
    rvol: str = "1.000",
    source_quality: str = "FRESH",
) -> BTCFiveMinuteReport:
    sections = tuple(f"{index}. fixture" for index in range(1, 8))
    return BTCFiveMinuteReport(
        report_id=report_id,
        symbol="BTCUSD",
        scheduled_close_utc=close,
        market_cutoff_utc=close,
        publication_cutoff_utc=close + timedelta(seconds=5),
        generated_at_utc=close + timedelta(seconds=5),
        display_time_ist=close.astimezone().isoformat(),
        mode=BTCReportMode.ORIGINAL_LIVE,
        status=(
            BTCReportStatus.GENERATED if source_quality == "FRESH" else BTCReportStatus.DEGRADED
        ),
        evidence_digest=report_id,
        source_quality=source_quality,
        short_bias=short_bias,
        medium_bias=medium_bias,
        slow_bias=slow_bias,
        context_bias=(
            medium_bias
            if medium_bias == slow_bias and medium_bias in {"BULLISH", "BEARISH"}
            else "NEUTRAL"
        ),
        posture="WAIT",
        agreement="fixture",
        comparison_summary="fixture",
        indicators={
            "close": "59530.00",
            "relative_volume_20": rvol,
            "delta_net_taker_contracts_5m": net_flow,
            "delta_last_500_contracts": net_flow,
            "delta_last_5000_contracts": net_flow,
            "delta_last_500_elapsed_seconds": "60",
            "delta_last_5000_elapsed_seconds": "600",
            "return_1h_percent": "0.10",
            "return_4h_percent": "0.20",
            "return_24h_percent": "0.30",
            "high_24h": "60000",
            "low_24h": "59000",
            "atr_4h_14": "500",
        },
        levels={
            "session_open": "59400",
            "session_high": "60000",
            "session_low": "59000",
            "previous_close": "59300",
            "swing_high_20": "60000",
            "swing_low_20": "59475",
        },
        source_provenance=(
            SourceProvenance(
                source="OFFLINE_FIXTURE_NOT_LIVE",
                venue="Delta Exchange India",
                instrument="BTCUSD",
                unit="USD per BTC; contracts",
                received_at_utc=close + timedelta(seconds=2),
                freshness=("FRESH" if source_quality == "FRESH" else "INCOMPLETE"),
                coverage="fixture only",
            ),
        ),
        horizon_coverage={"1h": _coverage(), "4h": _coverage()},
        optional_coverage={"binance": "DISABLED", "coinbase": "DISABLED"},
        sections=sections,
        rendered_text="\n\n".join(sections),
    )


def _persist_original(store: Store, report: BTCFiveMinuteReport) -> None:
    store.persist_btc_report(
        report,
        destination_id="telegram:fixture",
        parts=(report.rendered_text,),
        delivery_enabled=False,
    )


def test_ten_minute_slot_uses_t_minus_ten_and_t_minus_five(tmp_path):
    settings = _settings(tmp_path)
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 9, 30, tzinfo=UTC)  # 15:00 IST
    _persist_original(
        store,
        _five_minute_report(
            close - timedelta(minutes=10),
            report_id="1" * 64,
            short_bias="BULLISH",
        ),
    )
    _persist_original(
        store,
        _five_minute_report(
            close - timedelta(minutes=5),
            report_id="2" * 64,
            short_bias="BEARISH",
            net_flow="-250",
        ),
    )
    _persist_original(
        store,
        _five_minute_report(
            close,
            report_id="3" * 64,
            short_bias="BULLISH",
            net_flow="100",
        ),
    )

    report = BTCTenMinuteReportService(store, settings).generate(
        close, generated_at=close + timedelta(seconds=30)
    )

    assert report.baseline_original_id == "1" * 64
    assert report.intermediate_original_id == "2" * 64
    assert report.current_original_id == "3" * 64
    assert report.change_classification is BTCTenMinuteChange.DEVELOPING
    assert "intensified" in report.what_changed.lower()
    assert report.display_time_ist.endswith("IST")


def test_missing_baseline_intermediate_and_current_are_distinct(tmp_path):
    settings = _settings(tmp_path)
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 9, 40, tzinfo=UTC)
    _persist_original(store, _five_minute_report(close, report_id="4" * 64))

    report = BTCTenMinuteReportService(store, settings).generate(
        close, generated_at=close + timedelta(seconds=30)
    )
    assert report.baseline_original_id is None
    assert report.intermediate_original_id is None
    assert "baseline" in " ".join(report.limitations).lower()
    assert "intermediate" in " ".join(report.limitations).lower()

    missed_close = close + timedelta(minutes=10)
    scheduler = BTCTenMinuteScheduler(store, settings)
    assert not scheduler.run_once_sync(owner="fixture", now=missed_close + timedelta(seconds=30))
    status = store.btc_ten_minute_report_status(limit=10)
    assert status["slots"]["MISSED"] == 1
    assert "upstream original" in status["recent"][0]["detail"].lower()


def test_material_transition_requires_two_independent_categories(tmp_path):
    settings = _settings(tmp_path)
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
    baseline = _five_minute_report(
        close - timedelta(minutes=10),
        report_id="5" * 64,
        medium_bias="NEUTRAL",
        slow_bias="NEUTRAL",
    )
    structure_only = _five_minute_report(
        close,
        report_id="6" * 64,
        medium_bias="BEARISH",
        slow_bias="NEUTRAL",
        net_flow="0",
    )
    _persist_original(store, baseline)
    _persist_original(store, structure_only)
    first = BTCTenMinuteReportService(store, settings).generate(
        close, generated_at=close + timedelta(seconds=30)
    )
    assert first.change_classification is BTCTenMinuteChange.CONFIRMED_STRUCTURE_CHANGE
    assert first.material_bias_transition is False
    assert first.confirmed_timeframe == "1h"

    next_close = close + timedelta(minutes=10)
    _persist_original(
        store,
        _five_minute_report(
            next_close,
            report_id="8" * 64,
            medium_bias="BULLISH",
            slow_bias="NEUTRAL",
            net_flow="500",
            rvol="1.500",
        ),
    )
    second = BTCTenMinuteReportService(store, settings).generate(
        next_close, generated_at=next_close + timedelta(seconds=30)
    )
    assert second.change_classification is BTCTenMinuteChange.MATERIAL_BIAS_TRANSITION
    assert second.material_bias_transition is True
    assert {event.category for event in second.events} >= {"PRICE_STRUCTURE", "PARTICIPATION"}


def test_support_recovery_and_confirmed_15m_break_are_distinct_and_deduplicated(tmp_path):
    close = datetime(2026, 12, 2, 9, 30, tzinfo=UTC)

    def scenario(name: str, *, final_close: int, flow: str, rvol: str):
        settings = _settings(tmp_path / name)
        store = Store(settings.database_path)
        baseline = _five_minute_report(
            close - timedelta(minutes=10), report_id=("b" if name == "recover" else "c") * 64
        )
        current = _five_minute_report(
            close,
            report_id=("d" if name == "recover" else "e") * 64,
            net_flow=flow,
            rvol=rvol,
        )
        _persist_original(store, baseline)
        _persist_original(store, current)
        rows = []
        for index, (low, candle_close) in enumerate(
            ((59500, 59510), (59450, 59490), (59480, final_close))
        ):
            opened = close - timedelta(minutes=15 - index * 5)
            rows.append(
                Candle(
                    symbol="BTCUSD",
                    resolution="5m",
                    open_time=opened,
                    open=59510,
                    high=59560,
                    low=min(low, candle_close - 10),
                    close=candle_close,
                    volume_contracts=100,
                    source="OFFLINE_FIXTURE_NOT_LIVE",
                    available_at_utc=close + timedelta(seconds=2),
                )
            )
        store.journal_rest_candles(
            source="OFFLINE_FIXTURE_NOT_LIVE",
            symbol="BTCUSD",
            resolution="5m",
            request_start=rows[0].open_time,
            request_end=close,
            response_available_at=close + timedelta(seconds=2),
            candles=rows,
        )
        return (
            settings,
            store,
            BTCTenMinuteReportService(store, settings).generate(
                close, generated_at=close + timedelta(seconds=30)
            ),
        )

    _, _, recovered = scenario("recover", final_close=59530, flow="50", rvol="1.0")
    assert any(event.event_type == "SUPPORT_TEST_RECOVERED" for event in recovered.events)
    assert recovered.change_classification is BTCTenMinuteChange.DEVELOPING
    assert "not a confirmed breakdown" in recovered.what_changed

    settings, store, broken = scenario("break", final_close=59420, flow="-500", rvol="1.5")
    breakdown = next(
        event for event in broken.events if event.event_type == "CONFIRMED_15M_SUPPORT_BREAKDOWN"
    )
    assert broken.change_classification is BTCTenMinuteChange.CONFIRMED_STRUCTURE_CHANGE
    assert broken.confirmed_timeframe == "15m"
    assert {event.category for event in broken.events} >= {"PRICE_STRUCTURE", "PARTICIPATION"}

    next_close = close + timedelta(minutes=10)
    _persist_original(
        store,
        _five_minute_report(next_close, report_id="f" * 64, net_flow="-100", rvol="1.0"),
    )
    next_report = BTCTenMinuteReportService(store, settings).generate(
        next_close, generated_at=next_close + timedelta(seconds=30)
    )
    assert breakdown.event_id not in {event.event_id for event in next_report.events}


def test_concurrent_generation_is_one_immutable_original(tmp_path):
    settings = _settings(tmp_path)
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 10, 20, tzinfo=UTC)
    _persist_original(store, _five_minute_report(close, report_id="9" * 64))

    def generate():
        return BTCTenMinuteReportService(Store(settings.database_path), settings).generate(
            close, generated_at=close + timedelta(seconds=30)
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        reports = list(pool.map(lambda _: generate(), range(2)))
    assert reports[0].report_id == reports[1].report_id
    assert len(store.btc_ten_minute_report_history(limit=10)) == 1


def test_authenticated_ten_minute_api_preserves_five_minute_endpoints(tmp_path):
    settings = _settings(tmp_path)
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 10, 30, tzinfo=UTC)
    _persist_original(store, _five_minute_report(close, report_id="a" * 64))
    report = BTCTenMinuteReportService(store, settings).generate(
        close, generated_at=close + timedelta(seconds=30)
    )
    client = TestClient(create_app(settings, store=store))
    auth = ("operator", "fixture-password")

    assert client.get("/api/reports/btc/10m/latest").status_code == 401
    assert (
        client.get("/api/reports/btc/10m/latest", auth=auth).json()["report_id"] == report.report_id
    )
    assert client.get("/api/reports/btc/10m/history", auth=auth).status_code == 200
    status = client.get("/api/reports/btc/10m/status", auth=auth)
    assert status.status_code == 200
    assert status.json()["last_expected_slot_utc"]
    assert status.json()["latest"]["current_original_id"] == "a" * 64
    assert (
        client.get(f"/api/reports/btc/10m/{report.report_id}/delivery", auth=auth).status_code
        == 200
    )
    assert client.get("/api/reports/btc/latest", auth=auth).status_code == 200


class _FakeTelegramTransport:
    def __init__(self, outcomes: list[object]):
        self.outcomes = outcomes
        self.calls: list[object] = []

    async def send(self, token: str, chat_id: str, *, payload):
        self.calls.append((token, chat_id, payload))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return str(outcome)


@pytest.mark.asyncio
async def test_ten_minute_telegram_unknown_receipt_is_not_resent_after_restart(tmp_path):
    settings = _settings(
        tmp_path,
        btc_ten_minute_telegram_enabled=True,
        telegram_bot_token="fixture-token-not-live",
        telegram_chat_id="fixture-chat",
    )
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 10, 40, tzinfo=UTC)
    store.set_btc_alerts_enabled(True, now=close - timedelta(seconds=2))
    store.set_btc_ten_minute_alerts_enabled(True, now=close - timedelta(seconds=1))
    assert store.btc_alert_control()["enabled"] is True
    _persist_original(store, _five_minute_report(close, report_id="7" * 64))
    report = BTCTenMinuteReportService(store, settings).generate(
        close, generated_at=close + timedelta(seconds=30)
    )
    transport = _FakeTelegramTransport([TelegramReceiptUnknown("fixture ambiguity")])

    assert await BTCTenMinuteTelegramWorker(store, settings, transport=transport).run_once(
        owner="first-process", now=close + timedelta(seconds=31)
    )
    delivery = store.btc_ten_minute_report_delivery(report.report_id)
    assert delivery is not None
    assert delivery["status"] == "RECEIPT_UNKNOWN"
    assert delivery["parts"][0]["attempts"] == 1

    restarted = BTCTenMinuteTelegramWorker(
        Store(settings.database_path), settings, transport=transport
    )
    assert not await restarted.run_once(owner="fresh-process", now=close + timedelta(minutes=1))
    assert len(transport.calls) == 1


def test_ten_minute_operator_stop_fences_claim_without_changing_five_minute_preference(
    tmp_path,
):
    settings = _settings(
        tmp_path,
        btc_ten_minute_telegram_enabled=True,
        telegram_bot_token="fixture-token-not-live",
        telegram_chat_id="fixture-chat",
    )
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 10, 50, tzinfo=UTC)
    store.set_btc_alerts_enabled(True, now=close - timedelta(seconds=2))
    store.set_btc_ten_minute_alerts_enabled(True, now=close - timedelta(seconds=1))
    _persist_original(store, _five_minute_report(close, report_id="8" * 64))
    report = BTCTenMinuteReportService(store, settings).generate(
        close, generated_at=close + timedelta(seconds=30)
    )
    part = store.claim_btc_ten_minute_report_part(
        "claimed-before-stop", now=close + timedelta(seconds=31), lease_seconds=30
    )
    assert part is not None

    store.set_btc_ten_minute_alerts_enabled(False, now=close + timedelta(seconds=32))

    assert not store.btc_ten_minute_part_can_send(part)
    assert store.btc_ten_minute_report_delivery(report.report_id)["status"] == "SUPPRESSED"
    assert store.btc_alert_control()["enabled"] is True


def test_ten_minute_alignment_waits_for_bounded_upstream_deadline():
    assert aligned_ten_minute_slot(
        datetime(2026, 12, 2, 10, 0, 29, tzinfo=UTC), wait_seconds=30
    ) == datetime(2026, 12, 2, 9, 50, tzinfo=UTC)
    assert aligned_ten_minute_slot(
        datetime(2026, 12, 2, 10, 0, 30, tzinfo=UTC), wait_seconds=30
    ) == datetime(2026, 12, 2, 10, 0, tzinfo=UTC)


class _FakeNarrationTransport:
    def __init__(self, *, unsupported: bool = False, refusal: bool = False, delay: float = 0):
        self.unsupported = unsupported
        self.refusal = refusal
        self.delay = delay
        self.calls = 0

    async def __call__(self, request_bytes: bytes, **kwargs) -> TenMinuteNarrationReply:
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        request = __import__("json").loads(request_bytes)
        deterministic = request["deterministic"]
        event_ids = [event["event_id"] for event in request["events"]]
        parsed = TenMinuteNarrationOutput(
            report_id=request["report_id"],
            supporting_event_ids=(("0" * 64,) if self.unsupported else tuple(event_ids[:1])),
            confirmed_timeframe=deterministic["confirmed_timeframe"],
            broader_bias_effect=deterministic["broader_bias_effect"],
            what_changed="The deterministic comparison is unchanged.",
            timeframe_explanation="No closed timeframe confirmed a new event.",
            broader_bias_explanation="The broader deterministic bias did not change.",
            interpretation="Continue monitoring the recorded levels without creating a candidate.",
        )
        return TenMinuteNarrationReply(
            parsed=parsed,
            returned_model=kwargs["model"],
            response_id="fixture-response",
            finish_reason="completed",
            usage=TokenUsage(input_tokens=100, output_tokens=50),
            refusal=self.refusal,
        )


def _narration_settings(tmp_path, **updates) -> Settings:
    values = {
        "btc_ten_minute_narration_enabled": True,
        "btc_ten_minute_openai_model": "gpt-fixture",
        "openai_api_key": "fixture-not-a-real-key",
        "openai_input_microusd_per_million_tokens": 100,
        "openai_output_microusd_per_million_tokens": 200,
        "btc_ten_minute_narration_call_limit_per_day": 10,
        "btc_ten_minute_narration_call_limit_30_days": 100,
        "ai_total_call_limit_per_day": 10,
        "ai_total_cost_limit_microusd_per_day": 100_000,
    }
    values.update(updates)
    return _settings(tmp_path, **values)


@pytest.mark.asyncio
async def test_narration_missing_configuration_is_zero_call_factual_fallback(tmp_path):
    settings = _settings(tmp_path, btc_ten_minute_narration_enabled=True)
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 11, 0, tzinfo=UTC)
    _persist_original(store, _five_minute_report(close, report_id="1" * 63 + "b"))
    transport = _FakeNarrationTransport()

    report = await BTCTenMinuteReportService(
        store,
        settings,
        narration_transport=transport,
        clock=lambda: close + timedelta(seconds=31),
    ).generate_with_optional_narration(close, generated_at=close + timedelta(seconds=30))

    assert transport.calls == 0
    assert report.narration.source == "FACTUAL_TEMPLATE"
    assert report.narration.status == "MISSING_CONFIGURATION"
    assert store.budget_status(now=close)["reserved_calls"] == 0


@pytest.mark.asyncio
async def test_narration_single_claim_concurrent_workers_and_semantic_rejection(tmp_path):
    settings = _narration_settings(tmp_path / "success")
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 11, 10, tzinfo=UTC)
    _persist_original(store, _five_minute_report(close, report_id="2" * 63 + "b"))
    transport = _FakeNarrationTransport(delay=0.05)

    async def run(owner: str):
        service = BTCTenMinuteReportService(
            Store(settings.database_path),
            settings,
            narration_transport=transport,
            clock=lambda: close + timedelta(seconds=31),
        )
        return await service.generate_with_optional_narration(
            close,
            generated_at=close + timedelta(seconds=30),
            owner=owner,
        )

    first, second = await asyncio.gather(run("worker-a"), run("worker-b"))
    assert transport.calls == 1
    assert first.report_id == second.report_id
    assert first.narration.status == "SUCCEEDED"
    assert store.budget_status(now=close)["reserved_calls"] == 1
    assert store.btc_ten_minute_narration_claim(first.report_id)["state"] == "SUCCEEDED"

    rejected_settings = _narration_settings(tmp_path / "rejected")
    rejected_store = Store(rejected_settings.database_path)
    rejected_close = close + timedelta(minutes=10)
    _persist_original(
        rejected_store,
        _five_minute_report(rejected_close, report_id="3" * 63 + "b"),
    )
    rejected_transport = _FakeNarrationTransport(unsupported=True)
    rejected = await BTCTenMinuteReportService(
        rejected_store,
        rejected_settings,
        narration_transport=rejected_transport,
        clock=lambda: rejected_close + timedelta(seconds=31),
    ).generate_with_optional_narration(
        rejected_close, generated_at=rejected_close + timedelta(seconds=30)
    )
    assert rejected_transport.calls == 1
    assert rejected.narration.source == "FACTUAL_TEMPLATE"
    assert rejected.narration.status == "INVALID_OUTPUT"
    assert "unsupported" in rejected.narration.reason.lower()


@pytest.mark.asyncio
async def test_narration_shared_budget_denial_makes_zero_provider_calls(tmp_path):
    settings = _narration_settings(tmp_path, ai_total_call_limit_per_day=1)
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 11, 30, tzinfo=UTC)
    assert store.reserve_provider_budget(
        run_id="fixture-existing-use",
        provider="OPENAI",
        attempt_number=1,
        now=close,
        input_tokens=1,
        output_tokens=1,
        cost_microusd=1,
        provider_call_limit=10,
        total_call_limit=1,
        total_cost_limit_microusd=100_000,
    )
    _persist_original(store, _five_minute_report(close, report_id="4" * 63 + "b"))
    transport = _FakeNarrationTransport()
    report = await BTCTenMinuteReportService(
        store,
        settings,
        narration_transport=transport,
        clock=lambda: close + timedelta(seconds=31),
    ).generate_with_optional_narration(close, generated_at=close + timedelta(seconds=30))
    assert transport.calls == 0
    assert report.narration.status == "BUDGET_DENIED"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["refusal", "timeout"])
async def test_narration_refusal_and_timeout_publish_factual_fallback(tmp_path, case):
    settings = _narration_settings(tmp_path / case, btc_ten_minute_narration_deadline_seconds=2)
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 11, 40, tzinfo=UTC)
    _persist_original(
        store,
        _five_minute_report(close, report_id=("5" if case == "refusal" else "6") * 63 + "b"),
    )
    transport = _FakeNarrationTransport(
        refusal=case == "refusal", delay=3 if case == "timeout" else 0
    )
    report = await BTCTenMinuteReportService(
        store,
        settings,
        narration_transport=transport,
        clock=lambda: close + timedelta(seconds=31),
    ).generate_with_optional_narration(close, generated_at=close + timedelta(seconds=30))
    assert report.narration.source == "FACTUAL_TEMPLATE"
    assert report.narration.status == ("REFUSED" if case == "refusal" else "TIMEOUT")
    assert store.budget_status(now=close)["reserved_calls"] == 1
