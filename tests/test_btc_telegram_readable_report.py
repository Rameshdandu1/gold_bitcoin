"""Phone-readable Telegram rendering and durable delivery regressions."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from marketintel.btc_reports import (
    BTCFiveMinuteReport,
    BTCReportMode,
    BTCReportStatus,
    FakeTelegramTransport,
    HorizonCoverage,
    ReportContextItem,
    SourceProvenance,
    TelegramBotTransport,
    TelegramFormatRejected,
    TelegramReceiptUnknown,
    TelegramReportWorker,
    TelegramTransientError,
)
from marketintel.btc_telegram import (
    TELEGRAM_DELIVERY_FORMAT_VERSION,
    TelegramDeliveryPayload,
    TelegramPayloadType,
    render_telegram_report,
    telegram_html_text_length,
)
from marketintel.config import Settings
from marketintel.storage import Store


def _settings(tmp_path, **updates) -> Settings:
    values = {
        "database_path": tmp_path / "market.sqlite3",
        "research_database_path": tmp_path / "research.sqlite3",
        "paper_database_path": tmp_path / "paper.sqlite3",
        "operator_username": "operator",
        "operator_password": "fixture-password",
        "telegram_reports_enabled": True,
        "telegram_bot_token": "fixture-token",
        "telegram_chat_id": "fixture-chat",
    }
    values.update(updates)
    return Settings(**values)


def _coverage(state: str, *, reason: str = "complete and current") -> HorizonCoverage:
    return HorizonCoverage(
        state=state,
        actual_count=50 if state == "FRESH" else 0,
        required_count=50,
        latest_eligible_close_utc=(
            datetime(2026, 11, 29, 8, 0, tzinfo=UTC) if state == "FRESH" else None
        ),
        reason=reason,
    )


def _report(
    close: datetime,
    *,
    report_id: str,
    short_bias: str = "NEUTRAL",
    medium_bias: str = "BEARISH",
    slow_bias: str = "BEARISH",
    posture: str = "WAIT",
    source_quality: str = "FRESH",
    horizon_coverage: dict[str, HorizonCoverage] | None = None,
    optional_coverage: dict[str, str] | None = None,
    context_items: tuple[ReportContextItem, ...] = (),
) -> BTCFiveMinuteReport:
    indicators = {
        "close": "59327.50",
        "rsi_14": "44.20",
        "ema_20": "59410.00",
        "ema_50": "59525.00",
        "macd_12_26_9_histogram": "-12.3456",
        "atr_14": "125.50",
        "atr_4h_14": "807.93",
        "bollinger_upper_20_2": "59850.00",
        "bollinger_lower_20_2": "59010.00",
        "relative_volume_20": "1.250",
        "delta_volume_contracts_5m": "7601.0000",
        "delta_buy_contracts_5m": "3572.0000",
        "delta_sell_contracts_5m": "4029.0000",
        "delta_net_taker_contracts_5m": "-457.0000",
        "best_bid": "59327.00",
        "best_ask": "59327.50",
        "delta_last_500_contracts": "-120.0000",
        "delta_last_500_elapsed_seconds": "71.000",
        "delta_last_5000_contracts": "0.0000",
        "delta_last_5000_elapsed_seconds": "721.000",
        "return_1h_percent": "-0.199",
        "return_4h_percent": "0.053",
        "return_24h_percent": "-0.670",
        "high_24h": "59757.50",
        "low_24h": "58904.00",
        "binance_spot_close": "59331.10",
        "binance_spot_net_flow_5m": "-125000.25",
        "binance_spot_quote_volume_5m": "5000000",
        "binance_spot_net_flow_1h": "250000.50",
        "binance_spot_net_flow_24h": None,
        "binance_spot_high_24h": "59800",
        "binance_spot_low_24h": "58800",
        "binance_spot_volume_24h": "123456789.12",
        "binance_spot_taker_ratio_5m": "0.9512195122",
        "coinbase_spot_close": "59329.00",
        "binance_open_interest": "123456.789",
        "aggregate_open_interest_usd": "987654321.12",
        "binance_futures_net_flow_5m": "0",
        "binance_futures_quote_volume_5m": "1000000",
        "binance_futures_taker_ratio_5m": "1",
        "binance_funding_settled": "0.00000125",
        "binance_funding_estimate": "-0.00000075",
        "binance_funding_interval_hours": "8",
        "oi_weighted_funding": "0.015",
        "fear_and_greed": "27",
    }
    levels = {
        "session_open": "59600.00",
        "session_high": "59757.50",
        "session_low": "58904.00",
        "previous_close": "59728.00",
        "swing_high_20": "59550.00",
        "swing_low_20": "59110.00",
    }
    sections = tuple(f"{index}. plain text section" for index in range(1, 8))
    coverage = horizon_coverage or {"1h": _coverage("FRESH"), "4h": _coverage("FRESH")}
    failures = tuple(
        f"{key} unavailable: {value.reason}"
        for key, value in coverage.items()
        if value.state != "FRESH"
    )
    return BTCFiveMinuteReport(
        report_id=report_id,
        symbol="BTCUSD",
        scheduled_close_utc=close,
        market_cutoff_utc=close,
        publication_cutoff_utc=close + timedelta(seconds=5),
        generated_at_utc=close + timedelta(seconds=5),
        display_time_ist="2026-11-29 13:40:00 IST",
        mode=BTCReportMode.ORIGINAL_LIVE,
        status=BTCReportStatus.GENERATED,
        evidence_digest="a" * 64,
        source_quality=source_quality,
        short_bias=short_bias,
        medium_bias=medium_bias,
        slow_bias=slow_bias,
        context_bias="BEARISH" if medium_bias == slow_bias == "BEARISH" else "NEUTRAL",
        posture=posture,
        agreement="The hourly trend is bearish while the broader assessment remains neutral.",
        comparison_summary="typed comparison fixture",
        indicators=indicators,
        levels=levels,
        source_provenance=(
            SourceProvenance(
                source="delta_india_rest_v2_history_candles",
                venue="Delta Exchange India",
                instrument="BTCUSD",
                unit="USD per BTC; contracts",
                received_at_utc=close + timedelta(seconds=2),
                freshness="FRESH",
                coverage="515 closed 5m candles",
            ),
        ),
        context_items=context_items,
        horizon_coverage=coverage,
        optional_coverage=optional_coverage
        or {
            "alternative_me": "AVAILABLE",
            "binance": "AVAILABLE",
            "coinglass": "AVAILABLE",
            "coinbase": "AVAILABLE",
            "fred": "DISABLED",
            "marketaux": "AVAILABLE",
        },
        required_failures=failures,
        advisories=("The posture is deterministic and uncalibrated.",),
        warnings=failures,
        sections=sections,
        rendered_text="\n\n".join(sections),
    )


def test_rich_report_uses_typed_previous_snapshot_tables_and_readable_units():
    previous_close = datetime(2026, 11, 29, 8, 5, tzinfo=UTC)
    close = previous_close + timedelta(minutes=5)
    previous = _report(
        previous_close,
        report_id="1" * 64,
        short_bias="BULLISH",
        medium_bias="NEUTRAL",
        slow_bias="NEUTRAL",
    )
    news = ReportContextItem(
        source="marketaux_news",
        venue="Marketaux",
        instrument="BTC-tagged news",
        metric="story:fixture",
        value=json.dumps(
            {
                "title": "Rates < steady & Bitcoin > threshold",
                "url": "https://example.com/news?id=1&asset=btc",
                "source": "Fixture News",
            }
        ),
        unit="story metadata",
        effective_at_utc=close - timedelta(minutes=30),
        received_at_utc=close - timedelta(minutes=20),
        freshness="FRESH",
        source_url="https://example.com/feed",
    )
    current = _report(close, report_id="2" * 64, context_items=(news,))

    rendered = render_telegram_report(current, previous, maximum_text_length=4096)

    assert len(rendered.primary) == 1
    primary = rendered.primary[0]
    assert primary.payload_type is TelegramPayloadType.RICH_BLOCKS_V1
    assert primary.format_version == TELEGRAM_DELIVERY_FORMAT_VERSION
    payload = json.loads(primary.content)
    assert "blocks" in payload
    serialized = json.dumps(payload, ensure_ascii=False)
    assert "BTC assessment — 29 November 2026, 1:40 PM IST" in serialized
    assert "Prior 4–24h bias" in serialized and "NEUTRAL" in serialized
    assert "4–24h bias" in serialized and "BEARISH" in serialized
    assert "1–4h context" in serialized and "5m bias" in serialized
    assert "3,572 contracts" in serialized
    assert "4,029 contracts" in serialized
    assert "457 contracts net sold" in serialized
    assert "5m MACD" in serialized
    assert "4h MACD" not in serialized
    assert "−0.199%" in serialized and "+0.053%" in serialized
    assert "+0.000125%" in serialized and "−0.000075%" in serialized
    assert "0 contracts" in serialized
    assert "Rates < steady & Bitcoin > threshold" in serialized
    assert "https://example.com/news?id=1&asset=btc" in serialized
    assert "|" not in serialized
    table_blocks = [block for block in payload["blocks"] if block["type"] == "table"]
    assert len(table_blocks) >= 4
    assert any(
        cell.get("align") == "right"
        for block in table_blocks
        for row in block["cells"]
        for cell in row
    )


def test_degraded_report_keeps_delta_values_and_condenses_missing_sources():
    close = datetime(2026, 11, 29, 8, 10, tzinfo=UTC)
    coverage = {
        "1h": _coverage("MISSING", reason="missing hourly history"),
        "4h": _coverage("MISSING", reason="missing hourly history"),
    }
    report = _report(
        close,
        report_id="3" * 64,
        medium_bias="UNAVAILABLE",
        slow_bias="UNAVAILABLE",
        posture="UNAVAILABLE",
        source_quality="INCOMPLETE",
        horizon_coverage=coverage,
        optional_coverage={
            "alternative_me": "FAILED",
            "binance": "ACCESS_DENIED",
            "coinglass": "MISSING_CREDENTIALS",
            "coinbase": "DISABLED",
            "fred": "DISABLED",
            "marketaux": "FAILED",
        },
    )

    rendered = render_telegram_report(report, None, maximum_text_length=4096)
    text = json.dumps(json.loads(rendered.primary[0].content), ensure_ascii=False)

    assert "$59,327.50" in text
    assert "Prior assessment unavailable" in text
    assert text.count("1–4h context unavailable: missing hourly history") == 1
    assert text.count("4–24h assessment unavailable: missing hourly history") == 1
    for source in ("Alternative.me", "Binance", "CoinGlass", "Coinbase", "FRED", "Marketaux"):
        assert text.count(source) == 1


def test_older_report_is_not_used_when_immediately_preceding_slot_is_missing():
    close = datetime(2026, 11, 29, 8, 10, tzinfo=UTC)
    older = _report(close - timedelta(minutes=10), report_id="a" * 64, slow_bias="BULLISH")
    current = _report(close, report_id="b" * 64, slow_bias="BEARISH")

    rendered = render_telegram_report(current, older, maximum_text_length=4096)
    text = json.dumps(json.loads(rendered.primary[0].content), ensure_ascii=False)

    assert "Prior assessment unavailable" in text
    assert "Changes since prior slot" in text
    assert "BULLISH" not in text


def test_opposite_horizons_and_positive_or_zero_flow_remain_distinct():
    close = datetime(2026, 11, 29, 8, 10, tzinfo=UTC)
    previous = _report(close - timedelta(minutes=5), report_id="d" * 64, slow_bias="BULLISH")
    positive = _report(
        close,
        report_id="e" * 64,
        short_bias="BULLISH",
        medium_bias="BULLISH",
        slow_bias="BEARISH",
    )
    positive_payload = json.loads(render_telegram_report(positive, previous).primary[0].content)
    assessment = next(
        block
        for block in positive_payload["blocks"]
        if block.get("caption") == "Assessment horizons"
    )
    horizon_rows = {row[0]["text"]: row[1]["text"] for row in assessment["cells"][1:]}
    assert horizon_rows == {
        "Prior 4–24h bias": "BULLISH",
        "4–24h bias": "BEARISH",
        "1–4h context": "BULLISH",
        "5m bias": "BULLISH",
    }

    positive_indicators = dict(positive.indicators)
    positive_indicators.update(
        {
            "delta_buy_contracts_5m": "12",
            "delta_sell_contracts_5m": "7",
            "delta_net_taker_contracts_5m": "5",
        }
    )
    positive = positive.model_copy(update={"indicators": positive_indicators})
    positive_text = json.dumps(
        json.loads(render_telegram_report(positive, previous).primary[0].content),
        ensure_ascii=False,
    )
    assert "5 contracts net bought" in positive_text

    zero_indicators = dict(positive.indicators)
    zero_indicators.update(
        {
            "delta_buy_contracts_5m": "9",
            "delta_sell_contracts_5m": "9",
            "delta_net_taker_contracts_5m": "0",
        }
    )
    zero = positive.model_copy(update={"report_id": "f" * 64, "indicators": zero_indicators})
    zero_text = json.dumps(
        json.loads(render_telegram_report(zero, previous).primary[0].content),
        ensure_ascii=False,
    )
    assert "net taker flow was zero" in zero_text


def test_private_story_url_and_missing_funding_interval_are_explicitly_unavailable():
    close = datetime(2026, 11, 29, 8, 10, tzinfo=UTC)
    unsafe_story = ReportContextItem(
        source="marketaux_news",
        venue="Marketaux",
        instrument="BTC-tagged news",
        metric="story:unsafe",
        value=json.dumps(
            {
                "title": "Private fixture endpoint",
                "url": "https://127.0.0.1/internal",
                "source": "Fixture News",
            }
        ),
        unit="story metadata",
        effective_at_utc=close - timedelta(minutes=5),
        received_at_utc=close - timedelta(minutes=4),
        freshness="FRESH",
        source_url="https://example.com/feed",
    )
    report = _report(close, report_id="1" * 64, context_items=(unsafe_story,))
    indicators = dict(report.indicators)
    indicators["binance_funding_interval_hours"] = None
    report = report.model_copy(update={"indicators": indicators})

    text = json.dumps(
        json.loads(render_telegram_report(report, None).primary[0].content), ensure_ascii=False
    )

    assert "https://127.0.0.1/internal" not in text
    assert "Private fixture endpoint" in text
    assert "Fixture News" in text
    assert "released 29 Nov 2026 1:35 PM IST" in text
    assert "last verified 29 Nov 2026 1:36 PM IST" in text
    assert "Unavailableh interval" not in text
    assert "interval unavailable" in text


def test_html_fallback_is_bounded_valid_and_never_uses_markdown_tables():
    close = datetime(2026, 11, 29, 8, 10, tzinfo=UTC)
    long_news = ReportContextItem(
        source="marketaux_news",
        venue="Marketaux",
        instrument="BTC",
        metric="story:long",
        value=json.dumps(
            {
                "title": "<headline & evidence> " + "long " * 200,
                "url": "https://example.com/story?a=1&b=2",
                "source": "Fixture",
            }
        ),
        unit="story metadata",
        effective_at_utc=close - timedelta(minutes=1),
        received_at_utc=close,
        freshness="FRESH",
        source_url="https://example.com/feed",
    )
    report = _report(close, report_id="4" * 64, context_items=(long_news,))

    rendered = render_telegram_report(report, None, maximum_text_length=512)

    assert len(rendered.fallback) > 1
    for part in rendered.fallback:
        assert part.payload_type is TelegramPayloadType.HTML_V1
        assert telegram_html_text_length(part.content) <= 512
        assert " | " not in part.content
        ET.fromstring(f"<root>{part.content}</root>")
    assert all("part " in part.content for part in rendered.fallback)
    assert any("Latest market data" in part.content for part in rendered.fallback)
    close_part = next(
        part.content for part in rendered.fallback if "Delta India BTCUSD close" in part.content
    )
    assert "Indicator" in close_part and "Reading" in close_part


def test_persisted_rich_retry_is_byte_identical_and_legacy_text_still_sends(tmp_path):
    settings = _settings(tmp_path)
    store = Store(settings.database_path)
    close = datetime(2026, 11, 29, 8, 10, tzinfo=UTC)
    report = _report(close, report_id="5" * 64)
    rendered = render_telegram_report(report, None, maximum_text_length=4096)
    store.persist_btc_report(
        report,
        destination_id="telegram:fixture-chat",
        payloads=rendered.primary,
        fallback_payloads=rendered.fallback,
        delivery_enabled=True,
    )
    transport = FakeTelegramTransport(["TRANSIENT", "rich-receipt"])
    worker = TelegramReportWorker(store, settings, transport=transport)

    assert worker.run_once_sync(owner="fixture", now=close + timedelta(seconds=6))
    assert worker.run_once_sync(owner="fixture", now=close + timedelta(seconds=8))
    assert len(transport.sent_payloads) == 2
    assert transport.sent_payloads[0] == transport.sent_payloads[1]
    delivery = store.btc_report_delivery(report.report_id)
    assert delivery["status"] == "ACKNOWLEDGED"
    assert delivery["parts"][0]["payload_type"] == "RICH_BLOCKS_V1"
    assert delivery["parts"][0]["format_version"] == TELEGRAM_DELIVERY_FORMAT_VERSION
    assert delivery["total_parts"] == len(delivery["parts"]) == 1
    assert delivery["parts"][0]["part_index"] == 0
    assert all(part["status"] == "FALLBACK_READY" for part in delivery["audit_alternatives"])

    legacy_close = close + timedelta(minutes=5)
    legacy = _report(legacy_close, report_id="6" * 64)
    store.persist_btc_report(
        legacy,
        destination_id="telegram:fixture-chat",
        parts=("legacy queued plain text",),
        delivery_enabled=True,
    )
    legacy_transport = FakeTelegramTransport(["legacy-receipt"])
    legacy_worker = TelegramReportWorker(store, settings, transport=legacy_transport)
    assert legacy_worker.run_once_sync(owner="legacy", now=legacy_close + timedelta(seconds=6))
    assert legacy_transport.sent_payloads[0].payload_type is TelegramPayloadType.PLAIN_TEXT_V1
    assert legacy_transport.sent_payloads[0].content == "legacy queued plain text"


def test_pre_0010_queued_plain_text_migrates_and_remains_deliverable(tmp_path):
    settings = _settings(tmp_path)
    store = Store(settings.database_path)
    close = datetime(2026, 11, 29, 8, 10, tzinfo=UTC)
    report = _report(close, report_id="c" * 64)
    store.persist_btc_report(
        report,
        destination_id="telegram:fixture-chat",
        parts=("queued before readable-delivery migration",),
        delivery_enabled=True,
    )

    with sqlite3.connect(settings.database_path) as connection:
        connection.executescript("""
            DROP INDEX btc_report_delivery_claim;
            ALTER TABLE btc_report_delivery_parts RENAME TO btc_report_delivery_parts_0010;
            CREATE TABLE btc_report_delivery_parts (
                delivery_id TEXT NOT NULL REFERENCES btc_report_deliveries(delivery_id),
                part_index INTEGER NOT NULL,
                text_digest TEXT NOT NULL,
                text TEXT NOT NULL,
                status TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                retry_at_utc TEXT,
                lease_owner TEXT,
                lease_expires_at_utc TEXT,
                receipt_id TEXT,
                last_error TEXT,
                updated_at_utc TEXT NOT NULL,
                PRIMARY KEY (delivery_id, part_index)
            );
            INSERT INTO btc_report_delivery_parts
                SELECT delivery_id, part_index, text_digest, text, status, attempts,
                       retry_at_utc, lease_owner, lease_expires_at_utc, receipt_id,
                       last_error, updated_at_utc
                FROM btc_report_delivery_parts_0010;
            DROP TABLE btc_report_delivery_parts_0010;
            CREATE INDEX btc_report_delivery_claim
                ON btc_report_delivery_parts (status, retry_at_utc, lease_expires_at_utc);
            DELETE FROM schema_migrations
                WHERE migration_id='0010_btc_readable_telegram_delivery';
        """)

    migrated_store = Store(settings.database_path)
    migrated = migrated_store.btc_report_delivery(report.report_id)
    assert migrated["parts"][0]["format_version"] == "btc-telegram-plain-v1"
    assert migrated["parts"][0]["payload_type"] == "PLAIN_TEXT_V1"
    transport = FakeTelegramTransport(["legacy-migrated-receipt"])
    worker = TelegramReportWorker(migrated_store, settings, transport=transport)

    assert worker.run_once_sync(owner="legacy-migration", now=close + timedelta(seconds=6))
    assert transport.sent_payloads[0].content == "queued before readable-delivery migration"
    assert migrated_store.btc_report_delivery(report.report_id)["status"] == "ACKNOWLEDGED"


def test_definitive_rejection_activates_persisted_html_but_timeout_never_does(tmp_path):
    settings = _settings(tmp_path)
    store = Store(settings.database_path)
    close = datetime(2026, 11, 29, 8, 10, tzinfo=UTC)
    report = _report(close, report_id="7" * 64)
    rendered = render_telegram_report(report, None, maximum_text_length=1000)
    store.persist_btc_report(
        report,
        destination_id="telegram:fixture-chat",
        payloads=rendered.primary,
        fallback_payloads=rendered.fallback,
        delivery_enabled=True,
    )
    transport = FakeTelegramTransport(["FORMAT_REJECTED", *("fallback" for _ in rendered.fallback)])
    worker = TelegramReportWorker(store, settings, transport=transport)
    assert worker.run_once_sync(owner="fixture", now=close + timedelta(seconds=6))
    delivery = store.btc_report_delivery(report.report_id)
    assert delivery["audit_alternatives"][0]["status"] == "FORMAT_REJECTED"
    assert all(part["status"] == "PENDING" for part in delivery["parts"])
    assert delivery["total_parts"] == len(delivery["parts"])
    assert [part["part_index"] for part in delivery["parts"]] == list(
        range(delivery["total_parts"])
    )
    for second in range(7, 30):
        if store.btc_report_delivery(report.report_id)["status"] == "ACKNOWLEDGED":
            break
        assert worker.run_once_sync(owner="fixture", now=close + timedelta(seconds=second))
    assert store.btc_report_delivery(report.report_id)["status"] == "ACKNOWLEDGED"
    assert transport.sent_payloads[0].payload_type is TelegramPayloadType.RICH_BLOCKS_V1
    assert all(
        payload.payload_type is TelegramPayloadType.HTML_V1
        for payload in transport.sent_payloads[1:]
    )

    timeout_close = close + timedelta(minutes=5)
    timeout_report = _report(timeout_close, report_id="8" * 64)
    timeout_rendered = render_telegram_report(timeout_report, report, maximum_text_length=1000)
    store.persist_btc_report(
        timeout_report,
        destination_id="telegram:fixture-chat",
        payloads=timeout_rendered.primary,
        fallback_payloads=timeout_rendered.fallback,
        delivery_enabled=True,
    )
    unknown = FakeTelegramTransport(["UNKNOWN"])
    unknown_worker = TelegramReportWorker(store, settings, transport=unknown)
    assert unknown_worker.run_once_sync(owner="unknown", now=timeout_close + timedelta(seconds=6))
    timeout_delivery = store.btc_report_delivery(timeout_report.report_id)
    assert timeout_delivery["status"] == "RECEIPT_UNKNOWN"
    assert timeout_delivery["total_parts"] == len(timeout_delivery["parts"]) == 1
    assert timeout_delivery["parts"][0]["status"] == "RECEIPT_UNKNOWN"
    assert all(
        part["status"] == "FALLBACK_READY" for part in timeout_delivery["audit_alternatives"]
    )
    assert not unknown_worker.run_once_sync(
        owner="unknown", now=timeout_close + timedelta(minutes=1)
    )


def test_restart_and_stop_suppress_activated_fallback_before_send(tmp_path):
    settings = _settings(tmp_path)
    store = Store(settings.database_path)
    close = datetime(2026, 11, 29, 8, 10, tzinfo=UTC)
    report = _report(close, report_id="9" * 64)
    rendered = render_telegram_report(report, None, maximum_text_length=1000)
    store.persist_btc_report(
        report,
        destination_id="telegram:fixture-chat",
        payloads=rendered.primary,
        fallback_payloads=rendered.fallback,
        delivery_enabled=True,
    )
    rejecting_worker = TelegramReportWorker(
        store, settings, transport=FakeTelegramTransport(["FORMAT_REJECTED"])
    )
    assert rejecting_worker.run_once_sync(owner="reject", now=close + timedelta(seconds=6))

    restarted_store = Store(settings.database_path)
    restarted_store.set_btc_alerts_enabled(False, now=close + timedelta(seconds=7))
    transport = FakeTelegramTransport(["must-not-send"])
    restarted_worker = TelegramReportWorker(restarted_store, settings, transport=transport)

    assert not restarted_worker.run_once_sync(owner="restart", now=close + timedelta(seconds=8))
    assert transport.sent_payloads == []
    delivery = restarted_store.btc_report_delivery(report.report_id)
    assert delivery["status"] == "SUPPRESSED"
    assert all(part["status"] == "SUPPRESSED" for part in delivery["parts"])


def test_restart_delivers_persisted_activated_fallback_when_still_enabled(tmp_path):
    settings = _settings(tmp_path)
    store = Store(settings.database_path)
    close = datetime(2026, 11, 29, 8, 10, tzinfo=UTC)
    report = _report(close, report_id="0" * 64)
    rendered = render_telegram_report(report, None, maximum_text_length=1000)
    store.persist_btc_report(
        report,
        destination_id="telegram:fixture-chat",
        payloads=rendered.primary,
        fallback_payloads=rendered.fallback,
        delivery_enabled=True,
    )
    rejecting_worker = TelegramReportWorker(
        store, settings, transport=FakeTelegramTransport(["FORMAT_REJECTED"])
    )
    assert rejecting_worker.run_once_sync(owner="reject", now=close + timedelta(seconds=6))

    restarted_store = Store(settings.database_path)
    fallback_transport = FakeTelegramTransport(
        [f"fallback-{index}" for index in range(len(rendered.fallback))]
    )
    restarted_worker = TelegramReportWorker(restarted_store, settings, transport=fallback_transport)
    for second in range(7, 7 + len(rendered.fallback)):
        assert restarted_worker.run_once_sync(
            owner="restart", now=close + timedelta(seconds=second)
        )

    delivery = restarted_store.btc_report_delivery(report.report_id)
    assert delivery["status"] == "ACKNOWLEDGED"
    assert all(part["status"] == "ACKNOWLEDGED" for part in delivery["parts"])
    assert all(
        payload.payload_type is TelegramPayloadType.HTML_V1
        for payload in fallback_transport.sent_payloads
    )


@pytest.mark.asyncio
async def test_transport_uses_rich_method_and_html_compatibility_path():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(requests)}})

    rich = TelegramDeliveryPayload(
        format_version=TELEGRAM_DELIVERY_FORMAT_VERSION,
        payload_type=TelegramPayloadType.RICH_BLOCKS_V1,
        content=json.dumps({"blocks": [{"type": "paragraph", "text": "fixture"}]}),
    )
    html = TelegramDeliveryPayload(
        format_version=TELEGRAM_DELIVERY_FORMAT_VERSION,
        payload_type=TelegramPayloadType.HTML_V1,
        content="<b>fixture</b>",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        transport = TelegramBotTransport(client)
        assert (
            await transport.send(token="fixture-token", chat_id="fixture-chat", payload=rich) == "1"
        )
        assert (
            await transport.send(token="fixture-token", chat_id="fixture-chat", payload=html) == "2"
        )

    assert requests[0].url.path.endswith("/sendRichMessage")
    assert json.loads(requests[0].content)["rich_message"]["blocks"][0]["text"] == "fixture"
    assert requests[1].url.path.endswith("/sendMessage")
    html_body = json.loads(requests[1].content)
    assert html_body["parse_mode"] == "HTML"
    assert html_body["text"] == "<b>fixture</b>"


@pytest.mark.asyncio
async def test_transport_falls_back_only_for_definitive_rich_method_rejection():
    rich = TelegramDeliveryPayload(
        format_version=TELEGRAM_DELIVERY_FORMAT_VERSION,
        payload_type=TelegramPayloadType.RICH_BLOCKS_V1,
        content=json.dumps({"blocks": [{"type": "paragraph", "text": "fixture"}]}),
    )

    def definitive(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"ok": False, "description": "Bad Request: sendRichMessage is not available"},
            request=request,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(definitive)) as client:
        with pytest.raises(TelegramFormatRejected):
            await TelegramBotTransport(client).send(
                token="fixture-token", chat_id="fixture-chat", payload=rich
            )

    def unrelated(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"ok": False, "description": "Bad Request: chat not found"},
            request=request,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(unrelated)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await TelegramBotTransport(client).send(
                token="fixture-token", chat_id="fixture-chat", payload=rich
            )

    def unrelated_not_found(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404,
            json={"ok": False, "description": "Not Found: invalid bot endpoint"},
            request=request,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(unrelated_not_found)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await TelegramBotTransport(client).send(
                token="fixture-token", chat_id="fixture-chat", payload=rich
            )


@pytest.mark.asyncio
async def test_transport_retries_only_proven_pre_dispatch_network_failures():
    payload = TelegramDeliveryPayload(
        format_version=TELEGRAM_DELIVERY_FORMAT_VERSION,
        payload_type=TelegramPayloadType.HTML_V1,
        content="<b>fixture</b>",
    )

    def connect_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("fixture connect timeout", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(connect_timeout)) as client:
        with pytest.raises(TelegramTransientError):
            await TelegramBotTransport(client).send(
                token="fixture-token", chat_id="fixture-chat", payload=payload
            )

    def read_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("fixture read timeout", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(read_timeout)) as client:
        with pytest.raises(TelegramReceiptUnknown):
            await TelegramBotTransport(client).send(
                token="fixture-token", chat_id="fixture-chat", payload=payload
            )

    def malformed_success(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not-json", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(malformed_success)) as client:
        with pytest.raises(TelegramReceiptUnknown):
            await TelegramBotTransport(client).send(
                token="fixture-token", chat_id="fixture-chat", payload=payload
            )


def test_public_fixture_telegram_preview_covers_degraded_and_healthy_flow():
    repository = Path(__file__).resolve().parents[1]
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(repository / "src")
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "marketintel.btc_reports",
            "--fixture-preview",
            "--telegram-preview",
        ],
        cwd=repository,
        env=environment,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )

    assert "=== DEGRADED TELEGRAM RICH JSON ===" in completed.stdout
    assert "=== HEALTHY TELEGRAM RICH JSON ===" in completed.stdout
    assert '"Core data quality: ","type":"bold"},"FRESH"' in completed.stdout
    assert "TELEGRAM HTML FALLBACK" in completed.stdout
