"""Point-in-time contracts for the independent BTC ten-minute publisher."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from marketintel.api import create_app
from marketintel.btc_reports import (
    BTCFiveMinuteReport,
    BTCReportMode,
    BTCReportStatus,
    HorizonCoverage,
    ReportContextItem,
    SourceProvenance,
    TelegramReceiptUnknown,
    TelegramTransientError,
)
from marketintel.btc_telegram import TelegramDeliveryPayload, TelegramPayloadType
from marketintel.btc_ten_minute_reports import (
    BTCTenMinuteChange,
    BTCTenMinuteMode,
    BTCTenMinuteReportService,
    BTCTenMinuteScheduler,
    BTCTenMinuteStatus,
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
    context_items: tuple[ReportContextItem, ...] = (),
    optional_coverage: dict[str, str] | None = None,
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
        context_items=context_items,
        horizon_coverage={"1h": _coverage(), "4h": _coverage()},
        optional_coverage=optional_coverage or {"binance": "DISABLED", "coinbase": "DISABLED"},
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

    def generate(offset_seconds: int):
        return BTCTenMinuteReportService(Store(settings.database_path), settings).generate(
            close, generated_at=close + timedelta(seconds=offset_seconds)
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        reports = list(pool.map(generate, (30, 31)))
    assert reports[0].report_id == reports[1].report_id
    assert reports[0].generated_at_utc == reports[1].generated_at_utc
    assert len(store.btc_ten_minute_report_history(limit=10)) == 1

    conflicting = reports[0].model_copy(update={"slow_bias": "BULLISH"})
    with pytest.raises(ValueError, match="immutable BTC ten-minute report conflict"):
        store.persist_btc_ten_minute_report(
            conflicting,
            destination_id="telegram:fixture",
            payloads=(
                TelegramDeliveryPayload(
                    format_version="btc-10m-plain-v1",
                    payload_type=TelegramPayloadType.PLAIN_TEXT_V1,
                    content=conflicting.rendered_text,
                ),
            ),
            delivery_enabled=False,
        )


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

    async def send(self, *, token: str, chat_id: str, payload):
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
    def __init__(
        self,
        *,
        unsupported: bool = False,
        unsupported_prose: bool = False,
        refusal: bool = False,
        delay: float = 0,
        returned_model: str | None = None,
        finish_reason: str = "completed",
        truncated: bool = False,
        error: Exception | None = None,
    ):
        self.unsupported = unsupported
        self.unsupported_prose = unsupported_prose
        self.refusal = refusal
        self.delay = delay
        self.returned_model = returned_model
        self.finish_reason = finish_reason
        self.truncated = truncated
        self.error = error
        self.calls = 0
        self.requests: list[dict] = []
        self.timeout_seconds: list[float] = []

    async def __call__(self, request_bytes: bytes, **kwargs) -> TenMinuteNarrationReply:
        self.calls += 1
        self.timeout_seconds.append(float(kwargs["timeout_seconds"]))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        request = __import__("json").loads(request_bytes)
        self.requests.append(request)
        deterministic = request["deterministic"]
        allowed = request["allowed_explanations"]
        event_ids = [event["event_id"] for event in request["events"]]
        parsed = TenMinuteNarrationOutput(
            report_id=request["report_id"],
            supporting_event_ids=(("0" * 64,) if self.unsupported else tuple(event_ids[:1])),
            confirmed_timeframe=deterministic["confirmed_timeframe"],
            broader_bias_effect=deterministic["broader_bias_effect"],
            what_changed=allowed["what_changed"],
            timeframe_explanation=allowed["timeframe_explanation"],
            broader_bias_explanation=allowed["broader_bias_explanation"],
            interpretation=(
                "Unsupported provider-authored price 999999 and order advice."
                if self.unsupported_prose
                else allowed["interpretation"]
            ),
        )
        return TenMinuteNarrationReply(
            parsed=parsed,
            returned_model=self.returned_model or kwargs["model"],
            response_id="fixture-response",
            finish_reason=self.finish_reason,
            usage=TokenUsage(input_tokens=100, output_tokens=50),
            refusal=self.refusal,
            truncated=self.truncated,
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


def test_degraded_current_original_preserves_facts_and_marks_report_degraded(tmp_path):
    settings = _settings(tmp_path)
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    for offset, identity in ((-10, "a"), (-5, "b")):
        _persist_original(
            store,
            _five_minute_report(close + timedelta(minutes=offset), report_id=identity * 64),
        )
    _persist_original(
        store,
        _five_minute_report(
            close,
            report_id="c" * 64,
            source_quality="INCOMPLETE",
            net_flow="-125",
        ),
    )

    report = BTCTenMinuteReportService(store, settings).generate(
        close, generated_at=close + timedelta(seconds=30)
    )

    assert report.status is BTCTenMinuteStatus.DEGRADED
    assert report.source_quality == "INCOMPLETE"
    assert report.indicators["close"] == "59530.00"
    assert report.indicators["delta_net_taker_contracts_5m"] == "-125"
    assert "current five-minute original is degraded" in " ".join(report.limitations).lower()


def test_non_live_modes_never_enter_live_delivery(tmp_path):
    settings = _settings(
        tmp_path,
        btc_ten_minute_telegram_enabled=True,
        telegram_bot_token="fixture-token-not-live",
        telegram_chat_id="fixture-chat",
    )
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 12, 10, tzinfo=UTC)
    store.set_btc_ten_minute_alerts_enabled(True, now=close - timedelta(seconds=1))
    _persist_original(store, _five_minute_report(close, report_id="d" * 64))
    service = BTCTenMinuteReportService(store, settings)

    for mode, revision in (
        (BTCTenMinuteMode.REPLAY, "replay-v1"),
        (BTCTenMinuteMode.REVISION, "revision-v1"),
        (BTCTenMinuteMode.SYNTHETIC_PREVIEW, "preview-v1"),
    ):
        report = service.generate(
            close,
            generated_at=close + timedelta(seconds=30),
            mode=mode,
            revision=revision,
        )
        assert store.btc_ten_minute_report_delivery(report.report_id)["status"] == "SUPPRESSED"

    assert store.latest_btc_ten_minute_report() is None
    assert store.btc_ten_minute_report_history(limit=10) == []
    assert store.btc_ten_minute_report_status()["latest"] is None
    original = service.generate(close, generated_at=close + timedelta(seconds=30))
    assert store.btc_ten_minute_report_delivery(original.report_id)["status"] == "PENDING"
    assert store.latest_btc_ten_minute_report().report_id == original.report_id


@pytest.mark.parametrize("case", ["incomplete", "late"])
def test_incomplete_or_late_15m_candles_cannot_create_level_events(tmp_path, case):
    settings = _settings(tmp_path / case)
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 12, 30, tzinfo=UTC)
    _persist_original(
        store,
        _five_minute_report(close - timedelta(minutes=10), report_id="e" * 64),
    )
    _persist_original(
        store,
        _five_minute_report(close, report_id="f" * 64, net_flow="-500", rvol="1.5"),
    )
    available = close + timedelta(seconds=6 if case == "late" else 2)
    rows = [
        Candle(
            symbol="BTCUSD",
            resolution="5m",
            open_time=close - timedelta(minutes=15 - index * 5),
            open=59510,
            high=59560,
            low=59400,
            close=59420,
            volume_contracts=100,
            source="OFFLINE_FIXTURE_NOT_LIVE",
            available_at_utc=available,
        )
        for index in range(2 if case == "incomplete" else 3)
    ]
    store.journal_rest_candles(
        source="OFFLINE_FIXTURE_NOT_LIVE",
        symbol="BTCUSD",
        resolution="5m",
        request_start=rows[0].open_time,
        request_end=close,
        response_available_at=available,
        candles=rows,
    )

    report = BTCTenMinuteReportService(store, settings).generate(
        close, generated_at=close + timedelta(seconds=30)
    )

    assert not [event for event in report.events if event.timeframe == "15m"]
    assert report.change_classification is BTCTenMinuteChange.UNCHANGED


def test_source_coverage_distinguishes_collected_disabled_and_unverified_sources(tmp_path):
    settings = _settings(tmp_path)
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 12, 40, tzinfo=UTC)
    context_items = (
        ReportContextItem(
            source="binance_spot_rest_klines",
            venue="Binance",
            instrument="BTCUSDT",
            metric="spot_close",
            value="59531",
            unit="USDT per BTC",
            evidence_reference="a" * 64,
            window_start_utc=close - timedelta(minutes=10),
            window_end_utc=close - timedelta(minutes=5),
            effective_at_utc=close - timedelta(minutes=5),
            received_at_utc=close + timedelta(seconds=2),
            freshness="FRESH",
            coverage="1/1 complete 5m kline",
            source_url="https://data-api.binance.vision",
        ),
        ReportContextItem(
            source="marketaux_news",
            venue="Marketaux",
            instrument="BTC-tagged news",
            metric="story:fixture",
            value="fixture story",
            unit="story metadata",
            effective_at_utc=close - timedelta(hours=2),
            received_at_utc=close - timedelta(hours=1),
            freshness="STALE",
            source_url="https://api.marketaux.com/v1",
        ),
        ReportContextItem(
            source="fred_series_observations",
            venue="Federal Reserve Bank of St. Louis",
            instrument="DGS10",
            metric="fred:DGS10",
            value="4.25",
            unit="percent",
            evidence_reference="b" * 64,
            effective_at_utc=close - timedelta(days=1),
            received_at_utc=close - timedelta(hours=1),
            freshness="FRESH",
            coverage="Latest applicable released session",
            source_url="https://api.stlouisfed.org/fred/series/observations",
        ),
    )
    original = _five_minute_report(
        close,
        report_id="1" * 63 + "a",
        context_items=context_items,
        optional_coverage={
            "binance": "AVAILABLE",
            "coinbase": "DISABLED",
            "marketaux": "AVAILABLE",
            "fred": "AVAILABLE",
        },
    )
    original = original.model_copy(
        update={"indicators": {**original.indicators, "binance_spot_close": "59531"}}
    )
    _persist_original(store, original)

    report = BTCTenMinuteReportService(store, settings).generate(
        close, generated_at=close + timedelta(seconds=30)
    )
    coverage = {(row.provider, row.metric): row for row in report.source_coverage}

    binance = coverage[("Binance", "spot_close")]
    assert binance.evidence_state == "FRESH"
    assert binance.verification_state == "COLLECTED_IN_ORIGINAL"
    assert binance.evidence_reference == "a" * 64
    assert binance.window_start_utc == close - timedelta(minutes=10)
    assert coverage[("Marketaux", "story:fixture")].evidence_state == "STALE"
    assert coverage[("FRED", "fred:DGS10")].evidence_state == "CARRIED_FORWARD"
    assert coverage[("Coinbase Exchange", "spot_close")].evidence_state == "NEVER_ENABLED"
    assert coverage[("CoinGlass", "liquidations")].evidence_state == "UNAVAILABLE"
    assert ("Delta Exchange India", "binance_spot_close") not in coverage
    assert coverage[("Farside Investors", "us_spot_btc_etf_flow")].evidence_state == "UNAVAILABLE"
    assert (
        coverage[("Farside Investors", "us_spot_btc_etf_flow")].verification_state
        == "UNVERIFIED_INTERFACE"
    )


def test_pre_0011_database_upgrades_once_and_preserves_existing_reports(tmp_path):
    settings = _settings(tmp_path)
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 12, 50, tzinfo=UTC)
    original = _five_minute_report(close, report_id="2" * 63 + "a")
    _persist_original(store, original)
    tables = (
        "btc_ten_minute_delivery_parts",
        "btc_ten_minute_deliveries",
        "btc_ten_minute_narration_claims",
        "btc_ten_minute_schedule_slots",
        "btc_ten_minute_reports",
        "btc_ten_minute_alert_control",
    )
    with sqlite3.connect(settings.database_path) as conn:
        for table in tables:
            conn.execute(f"DROP TABLE {table}")
        conn.execute(
            "DELETE FROM schema_migrations WHERE migration_id=?",
            ("0011_btc_ten_minute_bias_reports",),
        )

    upgraded = Store(settings.database_path)

    assert upgraded.migration_ids().count("0011_btc_ten_minute_bias_reports") == 1
    assert upgraded.latest_btc_report().report_id == original.report_id
    assert upgraded.btc_ten_minute_alert_control() == {
        "enabled": False,
        "changed_at": None,
        "revision": 0,
    }
    assert (
        Store(settings.database_path).migration_ids().count("0011_btc_ten_minute_bias_reports") == 1
    )


@pytest.mark.asyncio
async def test_telegram_sends_one_readable_assessment_and_retries_identical_bytes(tmp_path):
    settings = _settings(
        tmp_path,
        btc_ten_minute_telegram_enabled=True,
        telegram_bot_token="fixture-token-not-live",
        telegram_chat_id="fixture-chat",
        telegram_report_max_attempts=3,
        telegram_report_max_message_length=512,
    )
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 13, 0, tzinfo=UTC)
    store.set_btc_ten_minute_alerts_enabled(True, now=close - timedelta(seconds=1))
    _persist_original(store, _five_minute_report(close, report_id="3" * 63 + "a"))
    report = BTCTenMinuteReportService(store, settings).generate(
        close, generated_at=close + timedelta(seconds=30)
    )
    delivery = store.btc_ten_minute_report_delivery(report.report_id)
    assert delivery["total_parts"] == 1
    transport = _FakeTelegramTransport([TelegramTransientError("fixture retry"), "receipt-1"])
    worker = BTCTenMinuteTelegramWorker(store, settings, transport=transport)
    assert await worker.run_once(owner="fixture", now=close + timedelta(seconds=31))
    assert not await worker.run_once(owner="fixture", now=close + timedelta(seconds=32))
    assert await worker.run_once(owner="fixture", now=close + timedelta(seconds=33))
    assert not await worker.run_once(owner="fixture", now=close + timedelta(minutes=10))
    first, retry = [call[2] for call in transport.calls]
    assert first == retry
    assert first.payload_type == TelegramPayloadType.RICH_BLOCKS_V1
    assert report.current_original_id not in first.content
    assert "micro-USD" not in first.content
    assert "BTC assessment — 2 December 2026, 6:30 PM IST" in first.content
    assert "$59,530.00" in first.content
    blocks = json.loads(first.content)["blocks"]
    assert blocks[0]["type"] == "heading"
    assert any(b["type"] == "table" for b in blocks)
    assert len(report.rendered_text) > settings.telegram_report_max_message_length
    assert store.btc_ten_minute_report_delivery(report.report_id)["status"] == "ACKNOWLEDGED"


@pytest.mark.asyncio
async def test_telegram_stops_after_configured_max_attempts(tmp_path):
    settings = _settings(
        tmp_path,
        btc_ten_minute_telegram_enabled=True,
        telegram_bot_token="fixture-token-not-live",
        telegram_chat_id="fixture-chat",
        telegram_report_max_attempts=2,
    )
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 13, 10, tzinfo=UTC)
    store.set_btc_ten_minute_alerts_enabled(True, now=close - timedelta(seconds=1))
    _persist_original(store, _five_minute_report(close, report_id="4" * 63 + "a"))
    report = BTCTenMinuteReportService(store, settings).generate(
        close, generated_at=close + timedelta(seconds=30)
    )
    transport = _FakeTelegramTransport(
        [TelegramTransientError("first"), TelegramTransientError("second")]
    )
    worker = BTCTenMinuteTelegramWorker(store, settings, transport=transport)

    assert await worker.run_once(owner="fixture", now=close + timedelta(seconds=31))
    assert await worker.run_once(owner="fixture", now=close + timedelta(seconds=33))

    delivery = store.btc_ten_minute_report_delivery(report.report_id)
    assert delivery["status"] == "FAILED"
    assert delivery["parts"][0]["attempts"] == 2
    assert not await worker.run_once(owner="fixture", now=close + timedelta(minutes=1))


def test_ten_minute_api_negative_bounds_and_alert_independence(tmp_path):
    settings = _settings(tmp_path)
    store = Store(settings.database_path)
    client = TestClient(create_app(settings, store=store))
    auth = ("operator", "fixture-password")

    assert client.get("/api/reports/btc/10m/latest", auth=auth).status_code == 404
    assert client.get("/api/reports/btc/10m/missing/delivery", auth=auth).status_code == 404
    assert client.get("/api/reports/btc/10m/history?limit=0", auth=auth).status_code == 422
    assert client.get("/api/reports/btc/10m/history?offset=-1", auth=auth).status_code == 422
    assert client.get("/api/reports/btc/10m/status?limit=501", auth=auth).status_code == 422

    assert (
        client.put("/api/reports/btc/alerts", auth=auth, json={"enabled": True}).status_code == 200
    )
    assert client.get("/api/reports/btc/10m/alerts", auth=auth).json()["enabled"] is False
    started = client.put("/api/reports/btc/10m/alerts", auth=auth, json={"enabled": True}).json()
    assert started["enabled"] is True
    assert client.get("/api/reports/btc/alerts", auth=auth).json()["enabled"] is True


@pytest.mark.asyncio
async def test_narration_rolling_thirty_day_limit_makes_zero_provider_calls(tmp_path):
    settings = _narration_settings(tmp_path, btc_ten_minute_narration_call_limit_30_days=1)
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 13, 20, tzinfo=UTC)
    assert store.reserve_provider_budget(
        run_id="fixture-prior-narration",
        provider="OPENAI_REPORT_NARRATION",
        attempt_number=1,
        now=close - timedelta(days=1),
        input_tokens=1,
        output_tokens=1,
        cost_microusd=1,
        provider_call_limit=10,
        total_call_limit=10,
        total_cost_limit_microusd=100_000,
    )
    _persist_original(store, _five_minute_report(close, report_id="5" * 63 + "a"))
    transport = _FakeNarrationTransport()

    report = await BTCTenMinuteReportService(
        store,
        settings,
        narration_transport=transport,
        clock=lambda: close + timedelta(seconds=31),
    ).generate_with_optional_narration(close, generated_at=close + timedelta(seconds=30))

    assert transport.calls == 0
    assert report.narration.status == "BUDGET_DENIED"
    assert "30-day" in report.narration.reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "transport", "expected_status", "reason_fragment"),
    [
        (
            "model-mismatch",
            _FakeNarrationTransport(returned_model="gpt-unconfigured"),
            "INVALID_OUTPUT",
            "model identity",
        ),
        (
            "incomplete",
            _FakeNarrationTransport(finish_reason="incomplete", truncated=True),
            "INVALID_OUTPUT",
            "did not complete",
        ),
        (
            "dispatch-error",
            _FakeNarrationTransport(error=RuntimeError("fixture transport failure")),
            "DISPATCH_UNKNOWN",
            "outcome is unknown",
        ),
    ],
)
async def test_narration_model_incomplete_and_dispatch_fail_closed(
    tmp_path, case, transport, expected_status, reason_fragment
):
    settings = _narration_settings(tmp_path / case)
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 13, 30, tzinfo=UTC)
    _persist_original(store, _five_minute_report(close, report_id=case[0] * 64))

    report = await BTCTenMinuteReportService(
        store,
        settings,
        narration_transport=transport,
        clock=lambda: close + timedelta(seconds=31),
    ).generate_with_optional_narration(close, generated_at=close + timedelta(seconds=30))

    assert transport.calls == 1
    assert report.narration.source == "FACTUAL_TEMPLATE"
    assert report.narration.status == expected_status
    assert reason_fragment in report.narration.reason
    assert store.btc_ten_minute_narration_claim(report.report_id)["state"] == expected_status


def test_fixture_preview_runs_offline_and_renders_both_states():
    repository = Path(__file__).resolve().parents[1]
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(repository / "src")

    completed = subprocess.run(
        [sys.executable, "-m", "marketintel.btc_ten_minute_reports", "--fixture-preview"],
        cwd=repository,
        env=environment,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )

    assert "=== OFFLINE FIXTURE: UNCHANGED ===" in completed.stdout
    assert "=== OFFLINE FIXTURE: CONFIRMED TIMEFRAME EVENT ===" in completed.stdout
    assert "forecast confidence uncalibrated" in completed.stdout
    assert "Observation only; not advice" in completed.stdout


def test_preview_refuses_original_live_and_does_not_mutate_history(tmp_path):
    settings = _settings(tmp_path)
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 14, 10, tzinfo=UTC)
    _persist_original(store, _five_minute_report(close, report_id="9" * 63 + "e"))
    repository = Path(__file__).resolve().parents[1]
    environment = os.environ.copy()
    environment.update(
        {
            "PYTHONPATH": str(repository / "src"),
            "DATABASE_PATH": str(settings.database_path),
            "BTC_TEN_MINUTE_TELEGRAM_ENABLED": "false",
            "BTC_TEN_MINUTE_NARRATION_ENABLED": "false",
        }
    )

    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "marketintel.btc_ten_minute_reports",
            "--preview",
            "--scheduled-close",
            close.isoformat(),
            "--mode",
            "ORIGINAL_LIVE",
        ],
        cwd=repository,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )

    assert completed.returncode == 2
    assert "ORIGINAL_LIVE publication is scheduler-only" in completed.stderr
    assert store.latest_btc_ten_minute_report() is None


def test_new_fifteen_minute_close_is_first_evaluated_at_following_ten_minute_slot(tmp_path):
    settings = _settings(tmp_path)
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 14, 20, tzinfo=UTC)
    baseline = close - timedelta(minutes=10)
    _persist_original(
        store,
        _five_minute_report(baseline, report_id="a" * 63 + "1"),
    )
    _persist_original(
        store,
        _five_minute_report(
            close - timedelta(minutes=5),
            report_id="a" * 63 + "2",
            net_flow="-500",
            rvol="1.5",
        ),
    )
    _persist_original(
        store,
        _five_minute_report(
            close,
            report_id="b" * 63 + "1",
            net_flow="500",
            rvol="0.8",
        ),
    )
    rows = tuple(
        Candle(
            symbol="BTCUSD",
            resolution="5m",
            open_time=datetime(2026, 12, 2, 14, minute, tzinfo=UTC),
            open=59500,
            high=59520,
            low=59400,
            close=59420,
            volume_contracts=100,
            source="OFFLINE_FIXTURE_NOT_LIVE",
            available_at_utc=close + timedelta(seconds=2),
        )
        for minute in (0, 5, 10)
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

    report = BTCTenMinuteReportService(store, settings).generate(
        close, generated_at=close + timedelta(seconds=30)
    )

    event = next(
        item for item in report.events if item.event_type == "CONFIRMED_15M_SUPPORT_BREAKDOWN"
    )
    assert event.close_time_utc == datetime(2026, 12, 2, 14, 15, tzinfo=UTC)
    assert report.confirmed_timeframe == "15m"


def test_neutral_news_does_not_corroborate_directional_transition(tmp_path):
    settings = _settings(tmp_path)
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 14, 30, tzinfo=UTC)
    _persist_original(
        store,
        _five_minute_report(
            close - timedelta(minutes=10),
            report_id="c" * 63 + "1",
            slow_bias="NEUTRAL",
        ),
    )
    news = ReportContextItem(
        source="marketaux_news",
        venue="Marketaux",
        instrument="BTC-tagged news",
        metric="story:neutral",
        value="Neutral fixture headline",
        unit="story metadata",
        effective_at_utc=close - timedelta(minutes=1),
        received_at_utc=close - timedelta(seconds=30),
        freshness="FRESH",
        source_url="https://api.marketaux.com/v1",
    )
    _persist_original(
        store,
        _five_minute_report(
            close,
            report_id="d" * 63 + "1",
            slow_bias="BEARISH",
            context_items=(news,),
        ),
    )

    report = BTCTenMinuteReportService(store, settings).generate(
        close, generated_at=close + timedelta(seconds=30)
    )

    assert any(item.event_type == "NEW_VERIFIED_CATALYST" for item in report.events)
    assert report.change_classification is BTCTenMinuteChange.CONFIRMED_STRUCTURE_CHANGE
    assert not report.material_bias_transition


def test_developing_five_minute_event_is_not_exposed_as_confirmed_timeframe(tmp_path):
    settings = _settings(tmp_path)
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 14, 40, tzinfo=UTC)
    _persist_original(
        store,
        _five_minute_report(
            close - timedelta(minutes=10),
            report_id="e" * 63 + "1",
            short_bias="NEUTRAL",
        ),
    )
    _persist_original(
        store,
        _five_minute_report(
            close,
            report_id="f" * 63 + "1",
            short_bias="BEARISH",
        ),
    )

    report = BTCTenMinuteReportService(store, settings).generate(
        close, generated_at=close + timedelta(seconds=30)
    )

    assert report.change_classification is BTCTenMinuteChange.DEVELOPING
    assert report.confirmed_timeframe is None


@pytest.mark.asyncio
async def test_expired_narration_deadline_makes_zero_provider_calls(tmp_path):
    settings = _narration_settings(tmp_path)
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 14, 50, tzinfo=UTC)
    _persist_original(store, _five_minute_report(close, report_id="1" * 63 + "e"))
    transport = _FakeNarrationTransport()
    started = close + timedelta(
        seconds=(
            settings.btc_ten_minute_wait_seconds
            + settings.btc_ten_minute_narration_deadline_seconds
        )
    )

    report = await BTCTenMinuteReportService(
        store,
        settings,
        narration_transport=transport,
        clock=lambda: started,
    ).generate_with_optional_narration(close, generated_at=started)

    assert transport.calls == 0
    assert report.narration.status == "TIMEOUT"
    assert store.budget_status(now=started)["reserved_calls"] == 0


@pytest.mark.asyncio
async def test_provider_prose_outside_allowlist_is_rejected(tmp_path):
    settings = _narration_settings(tmp_path)
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 15, 0, tzinfo=UTC)
    _persist_original(store, _five_minute_report(close, report_id="2" * 63 + "e"))
    transport = _FakeNarrationTransport(unsupported_prose=True)

    report = await BTCTenMinuteReportService(
        store,
        settings,
        narration_transport=transport,
        clock=lambda: close + timedelta(seconds=31),
    ).generate_with_optional_narration(close, generated_at=close + timedelta(seconds=30))

    assert report.narration.status == "INVALID_OUTPUT"
    assert report.narration.source == "FACTUAL_TEMPLATE"
    assert "999999" not in report.rendered_text


@pytest.mark.asyncio
async def test_ten_minute_telegram_uses_configured_destination_and_retry_after(tmp_path):
    settings = _settings(
        tmp_path,
        btc_ten_minute_telegram_enabled=True,
        telegram_bot_token="fixture-token-not-live",
        telegram_chat_id="fixture-chat",
    )
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 15, 10, tzinfo=UTC)
    store.set_btc_ten_minute_alerts_enabled(True, now=close - timedelta(seconds=1))
    _persist_original(store, _five_minute_report(close, report_id="3" * 63 + "e"))
    report = BTCTenMinuteReportService(store, settings).generate(
        close, generated_at=close + timedelta(seconds=30)
    )
    transport = _FakeTelegramTransport(
        [TelegramTransientError("fixture throttle", retry_after_seconds=120)]
    )

    assert await BTCTenMinuteTelegramWorker(store, settings, transport=transport).run_once(
        owner="fixture", now=close + timedelta(seconds=31)
    )

    assert transport.calls[0][:2] == ("fixture-token-not-live", "fixture-chat")
    part = store.btc_ten_minute_report_delivery(report.report_id)["parts"][0]
    assert part["status"] == "RETRY"
    assert datetime.fromisoformat(part["retry_at_utc"]) == close + timedelta(seconds=151)


def test_off_grid_break_without_exact_close_participation_stays_developing(tmp_path):
    settings = _settings(tmp_path)
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 15, 20, tzinfo=UTC)
    _persist_original(
        store,
        _five_minute_report(close - timedelta(minutes=10), report_id="4" * 63 + "e"),
    )
    _persist_original(
        store,
        _five_minute_report(
            close,
            report_id="5" * 63 + "e",
            net_flow="-500",
            rvol="1.5",
        ),
    )
    rows = tuple(
        Candle(
            symbol="BTCUSD",
            resolution="5m",
            open_time=datetime(2026, 12, 2, 15, minute, tzinfo=UTC),
            open=59500,
            high=59520,
            low=59400,
            close=59420,
            volume_contracts=100,
            source="OFFLINE_FIXTURE_NOT_LIVE",
            available_at_utc=close + timedelta(seconds=2),
        )
        for minute in (0, 5, 10)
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

    report = BTCTenMinuteReportService(store, settings).generate(
        close, generated_at=close + timedelta(seconds=30)
    )

    assert not [item for item in report.events if item.event_type.startswith("CONFIRMED_15M_")]
    assert any(item.event_type == "DEVELOPING_SUPPORT_BREACH" for item in report.events)


@pytest.mark.asyncio
async def test_near_deadline_narration_uses_only_remaining_time(tmp_path):
    settings = _narration_settings(tmp_path, btc_ten_minute_narration_deadline_seconds=2)
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 15, 30, tzinfo=UTC)
    _persist_original(store, _five_minute_report(close, report_id="6" * 63 + "e"))
    transport = _FakeNarrationTransport(delay=2)
    started = close + timedelta(seconds=settings.btc_ten_minute_wait_seconds + 1)

    report = await BTCTenMinuteReportService(
        store,
        settings,
        narration_transport=transport,
        clock=lambda: started,
    ).generate_with_optional_narration(close, generated_at=started)

    assert transport.calls == 1
    assert transport.timeout_seconds[0] < 1
    assert report.narration.status == "TIMEOUT"
    assert report.generated_at_utc <= report.publication_deadline_utc


@pytest.mark.asyncio
async def test_deadline_during_budget_reservation_skips_provider_and_publishes_fallback(tmp_path):
    settings = _narration_settings(tmp_path)
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 15, 30, tzinfo=UTC)
    _persist_original(store, _five_minute_report(close, report_id="6" * 63 + "f"))
    started = close + timedelta(seconds=settings.btc_ten_minute_wait_seconds)
    clock_values = iter(
        (
            started + timedelta(seconds=1),
            close
            + timedelta(
                seconds=(
                    settings.btc_ten_minute_wait_seconds
                    + settings.btc_ten_minute_narration_deadline_seconds
                    + 1
                )
            ),
        )
    )
    transport = _FakeNarrationTransport()

    report = await BTCTenMinuteReportService(
        store,
        settings,
        narration_transport=transport,
        clock=lambda: next(clock_values),
    ).generate_with_optional_narration(close, generated_at=started)

    assert transport.calls == 0
    assert report.narration.status == "TIMEOUT"
    assert report.narration.actual_cost_microusd == 0
    claim = store.btc_ten_minute_narration_claim(report.report_id)
    assert claim["state"] == "TIMEOUT"
    assert claim["failure_code"] == "DEADLINE_DURING_RESERVATION"


@pytest.mark.asyncio
async def test_narration_request_includes_previous_state_and_exposes_estimated_cost(tmp_path):
    settings = _narration_settings(tmp_path)
    store = Store(settings.database_path)
    previous_close = datetime(2026, 12, 2, 15, 30, tzinfo=UTC)
    current_close = previous_close + timedelta(minutes=10)
    _persist_original(
        store,
        _five_minute_report(
            previous_close,
            report_id="7" * 63 + "e",
            medium_bias="BULLISH",
            slow_bias="BULLISH",
        ),
    )
    previous = BTCTenMinuteReportService(store, settings).generate(
        previous_close,
        generated_at=previous_close + timedelta(seconds=30),
    )
    _persist_original(store, _five_minute_report(current_close, report_id="8" * 63 + "e"))
    transport = _FakeNarrationTransport()

    report = await BTCTenMinuteReportService(
        store,
        settings,
        narration_transport=transport,
        clock=lambda: current_close + timedelta(seconds=31),
    ).generate_with_optional_narration(
        current_close,
        generated_at=current_close + timedelta(seconds=30),
    )

    assert transport.requests[0]["previous_published_state"] == {
        "change_classification": previous.change_classification.value,
        "medium_bias": "BULLISH",
        "posture": previous.posture,
        "slow_bias": "BULLISH",
    }
    assert report.previous_published_slow_bias == "BULLISH"
    assert report.narration.estimated_cost_microusd is not None
    assert "estimated/actual cost=" in report.rendered_text
    assert report.narration.source == "OPENAI_VALIDATED_EXPLANATION"


@pytest.mark.asyncio
async def test_late_scheduler_slot_is_missed_even_when_upstream_original_exists(tmp_path):
    settings = _settings(tmp_path)
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 16, 0, tzinfo=UTC)
    _persist_original(store, _five_minute_report(close, report_id="9" * 63 + "f"))
    scheduler = BTCTenMinuteScheduler(store, settings)

    assert not await scheduler.run_once(
        owner="late-start",
        now=close + timedelta(minutes=9),
    )
    assert store.btc_ten_minute_slot_is_missed(close)
    assert store.btc_ten_minute_report_for_slot(close, BTCTenMinuteMode.ORIGINAL_LIVE.value) is None


@pytest.mark.asyncio
async def test_missing_telegram_secret_leaves_queued_delivery_pending(tmp_path):
    configured = _settings(
        tmp_path,
        btc_ten_minute_telegram_enabled=True,
        telegram_bot_token="fixture-token-not-live",
        telegram_chat_id="fixture-chat",
    )
    store = Store(configured.database_path)
    close = datetime(2026, 12, 2, 16, 10, tzinfo=UTC)
    store.set_btc_ten_minute_alerts_enabled(True, now=close - timedelta(seconds=1))
    _persist_original(store, _five_minute_report(close, report_id="a" * 63 + "f"))
    report = BTCTenMinuteReportService(store, configured).generate(
        close, generated_at=close + timedelta(seconds=30)
    )
    missing_secret = _settings(
        tmp_path,
        btc_ten_minute_telegram_enabled=True,
        telegram_bot_token="",
        telegram_chat_id="fixture-chat",
    )
    transport = _FakeTelegramTransport(["must-not-send"])

    assert not await BTCTenMinuteTelegramWorker(
        store, missing_secret, transport=transport
    ).run_once(owner="restart", now=close + timedelta(seconds=31))
    assert transport.calls == []
    assert store.btc_ten_minute_report_delivery(report.report_id)["status"] == "PENDING"


@pytest.mark.asyncio
async def test_upgrade_skips_old_fragment_and_sends_next_slots_message(tmp_path):
    settings = _settings(
        tmp_path,
        btc_ten_minute_telegram_enabled=True,
        telegram_bot_token="fixture",
        telegram_chat_id="fixture",
    )
    store = Store(settings.database_path)
    close = datetime(2026, 12, 2, 16, 30, tzinfo=UTC)
    store.set_btc_ten_minute_alerts_enabled(True, now=close - timedelta(minutes=1))
    service = BTCTenMinuteReportService(store, settings)
    _persist_original(store, _five_minute_report(close, report_id="a" * 64))
    old = service.generate(close, generated_at=close + timedelta(seconds=30), _persist=False)
    parts = tuple(
        TelegramDeliveryPayload(
            format_version="btc-10m-plain-v1",
            payload_type=TelegramPayloadType.PLAIN_TEXT_V1,
            content=part,
        )
        for part in ("legacy 1/2", "legacy 2/2")
    )
    store.persist_btc_ten_minute_report(
        old, destination_id="telegram:fixture", payloads=parts, delivery_enabled=True
    )
    transport = _FakeTelegramTransport(["old-part-1", "new-report"])
    worker = BTCTenMinuteTelegramWorker(store, settings, transport=transport)
    await worker.run_once(owner="test", now=close + timedelta(seconds=31))

    with sqlite3.connect(settings.database_path) as conn:
        conn.execute(
            "DELETE FROM schema_migrations WHERE migration_id=?",
            ("0012_btc_ten_minute_single_telegram",),
        )
    store = Store(settings.database_path)
    old_delivery = store.btc_ten_minute_report_delivery(old.report_id)
    assert old_delivery["status"] == "SUPPRESSED"
    assert [p["status"] for p in old_delivery["parts"]] == ["ACKNOWLEDGED", "SUPPRESSED"]
    assert old_delivery["parts"][0]["receipt_id"] == "old-part-1"

    next_close = close + timedelta(minutes=10)
    _persist_original(
        store, _five_minute_report(next_close, report_id="b" * 64, slow_bias="BEARISH")
    )
    report = service.generate(next_close, generated_at=next_close + timedelta(seconds=30))
    await worker.run_once(owner="test", now=next_close + timedelta(seconds=31))
    assert len(transport.calls) == 2
    payload = transport.calls[-1][2]
    assert "10:10 PM IST" in payload.content
    assert "Previous NEUTRAL → Current BEARISH" in payload.content
    assert "legacy" not in payload.content
    assert store.btc_ten_minute_report_delivery(report.report_id)["total_parts"] == 1
