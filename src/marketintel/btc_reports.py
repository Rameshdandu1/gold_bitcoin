"""Immutable five-minute BTC assessment reports and durable Telegram delivery.

The report is an observation product.  It never creates or confirms a candidate,
and it is deliberately independent of the paid-AI and trading feature flags.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import sys
import tempfile
import uuid
import zlib
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING, Literal, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

from marketintel.btc_telegram import (
    TelegramDeliveryPayload,
    TelegramPayloadType,
    render_telegram_report,
)
from marketintel.config import Settings
from marketintel.delta import DeltaDataIntegrityError, parse_book_message, parse_trade_message
from marketintel.features import FeatureIntegrityError, resample_closed_candles, structure_events
from marketintel.models import Candle

if TYPE_CHECKING:
    from marketintel.storage import Store

IST = timezone(timedelta(hours=5, minutes=30), name="IST")
REPORT_SCHEMA_VERSION = "1"
REPORT_RULES_VERSION = "btc-5m-v2"
TELEGRAM_API = "https://api.telegram.org"


class BTCReportMode(StrEnum):
    ORIGINAL_LIVE = "ORIGINAL_LIVE"
    BACKFILL = "BACKFILL"
    REVISION = "REVISION"
    REPLAY = "REPLAY"


class BTCReportStatus(StrEnum):
    GENERATED = "GENERATED"
    DEGRADED = "DEGRADED"
    MISSED = "MISSED"


class SourceProvenance(BaseModel):
    model_config = ConfigDict(frozen=True)

    source: str
    venue: str
    instrument: str
    unit: str
    window_start_utc: datetime | None = None
    window_end_utc: datetime | None = None
    effective_at_utc: datetime | None = None
    observed_at_utc: datetime | None = None
    received_at_utc: datetime | None = None
    freshness: Literal["FRESH", "STALE", "INCOMPLETE", "UNAVAILABLE"]
    coverage: str

    @model_validator(mode="after")
    def aware_timestamps(self) -> SourceProvenance:
        values = (
            self.window_start_utc,
            self.window_end_utc,
            self.effective_at_utc,
            self.observed_at_utc,
            self.received_at_utc,
        )
        if any(value is not None and value.utcoffset() is None for value in values):
            raise ValueError("Source timestamps must be timezone aware")
        return self


class ReportContextItem(BaseModel):
    """Typed point-in-time context retained for delivery rendering."""

    model_config = ConfigDict(frozen=True)

    source: str
    venue: str
    instrument: str
    metric: str
    value: str
    unit: str
    evidence_reference: str | None = None
    window_start_utc: datetime | None = None
    window_end_utc: datetime | None = None
    effective_at_utc: datetime
    observed_at_utc: datetime | None = None
    received_at_utc: datetime
    freshness: Literal["FRESH", "STALE", "INCOMPLETE", "UNAVAILABLE"]
    coverage: str = "unspecified"
    source_url: str

    @model_validator(mode="after")
    def aware_timestamps(self) -> ReportContextItem:
        values = (
            self.window_start_utc,
            self.window_end_utc,
            self.effective_at_utc,
            self.observed_at_utc,
            self.received_at_utc,
        )
        if any(value is not None and value.utcoffset() is None for value in values):
            raise ValueError("Report context timestamps must be timezone aware")
        return self


class HorizonCoverage(BaseModel):
    """Point-in-time eligibility evidence for a derived report horizon."""

    model_config = ConfigDict(frozen=True)

    state: Literal[
        "FRESH",
        "WARMING_UP",
        "MISSING",
        "STALE",
        "GAPPED",
        "FAILED",
        "AFTER_CUTOFF",
    ]
    actual_count: int = Field(ge=0)
    required_count: int = Field(default=50, ge=1)
    latest_eligible_close_utc: datetime | None = None
    last_fetch_attempt_utc: datetime | None = None
    last_fetch_success_utc: datetime | None = None
    reason: str

    @model_validator(mode="after")
    def aware_timestamps(self) -> HorizonCoverage:
        for value in (
            self.latest_eligible_close_utc,
            self.last_fetch_attempt_utc,
            self.last_fetch_success_utc,
        ):
            if value is not None and value.utcoffset() is None:
                raise ValueError("Horizon coverage timestamps must be timezone aware")
        return self


class BTCFiveMinuteReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    schema_version: Literal["1"] = REPORT_SCHEMA_VERSION
    rules_version: str = REPORT_RULES_VERSION
    report_id: str = Field(min_length=32)
    asset: Literal["BTC"] = "BTC"
    symbol: str
    cadence_minutes: Literal[5] = 5
    scheduled_close_utc: datetime
    market_cutoff_utc: datetime
    publication_cutoff_utc: datetime
    generated_at_utc: datetime
    display_time_ist: str
    mode: BTCReportMode
    status: BTCReportStatus
    evidence_digest: str = Field(min_length=64, max_length=64)
    previous_report_id: str | None = None
    last_bias_change_utc: datetime | None = None
    source_quality: Literal["FRESH", "STALE", "INCOMPLETE", "UNAVAILABLE"]
    short_bias: Literal["BULLISH", "BEARISH", "NEUTRAL", "UNAVAILABLE"]
    medium_bias: Literal["BULLISH", "BEARISH", "NEUTRAL", "UNAVAILABLE"]
    slow_bias: Literal["BULLISH", "BEARISH", "NEUTRAL", "UNAVAILABLE"]
    context_bias: Literal["BULLISH", "BEARISH", "NEUTRAL", "UNAVAILABLE"]
    posture: Literal["WATCH_LONG", "WATCH_SHORT", "WAIT", "UNAVAILABLE"]
    agreement: str
    comparison_summary: str
    indicators: dict[str, str | None]
    levels: dict[str, str | None]
    source_provenance: tuple[SourceProvenance, ...]
    context_items: tuple[ReportContextItem, ...] = ()
    horizon_coverage: dict[str, HorizonCoverage] = Field(default_factory=dict)
    optional_coverage: dict[str, str] = Field(default_factory=dict)
    required_failures: tuple[str, ...] = ()
    advisories: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    sections: tuple[str, ...]
    rendered_text: str

    @model_validator(mode="after")
    def validate_point_in_time_contract(self) -> BTCFiveMinuteReport:
        for value in (
            self.scheduled_close_utc,
            self.market_cutoff_utc,
            self.publication_cutoff_utc,
            self.generated_at_utc,
            self.last_bias_change_utc,
        ):
            if value is not None and value.utcoffset() is None:
                raise ValueError("Report timestamps must be timezone aware")
        scheduled = self.scheduled_close_utc.astimezone(UTC)
        if scheduled.second or scheduled.microsecond or scheduled.minute % 5:
            raise ValueError("scheduled_close_utc must be aligned to five minutes")
        if self.market_cutoff_utc != self.scheduled_close_utc:
            raise ValueError("market cutoff must equal the scheduled close")
        if self.publication_cutoff_utc < self.market_cutoff_utc:
            raise ValueError("publication cutoff cannot precede the market cutoff")
        if self.generated_at_utc < self.publication_cutoff_utc:
            raise ValueError("report cannot be generated before the publication cutoff")
        if len(self.sections) != 7:
            raise ValueError("BTC report requires exactly seven sections")
        if self.rendered_text != "\n\n".join(self.sections):
            raise ValueError("rendered_text must be the deterministic section join")
        return self


def _aware(value: datetime, name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone aware")
    return value.astimezone(UTC)


def aligned_report_slot(now: datetime, *, grace_seconds: int = 5) -> datetime:
    """Latest publication slot whose grace period has elapsed."""
    current = _aware(now, "now") - timedelta(seconds=grace_seconds)
    return current.replace(minute=(current.minute // 5) * 5, second=0, microsecond=0)


def _decimal(value: float | Decimal) -> Decimal:
    return Decimal(str(value))


def _fmt(value: Decimal | None, places: int = 2) -> str | None:
    if value is None:
        return None
    return f"{value:.{places}f}"


def _ema(values: Sequence[Decimal], periods: int) -> Decimal | None:
    if periods < 1 or len(values) < periods:
        return None
    current = sum(values[:periods], Decimal("0")) / Decimal(periods)
    multiplier = Decimal("2") / Decimal(periods + 1)
    for value in values[periods:]:
        current = (value - current) * multiplier + current
    return current


def _ema_series(values: Sequence[Decimal], periods: int) -> list[Decimal | None]:
    output: list[Decimal | None] = [None] * len(values)
    if len(values) < periods:
        return output
    current = sum(values[:periods], Decimal("0")) / Decimal(periods)
    output[periods - 1] = current
    multiplier = Decimal("2") / Decimal(periods + 1)
    for index in range(periods, len(values)):
        current = (values[index] - current) * multiplier + current
        output[index] = current
    return output


def _rsi(values: Sequence[Decimal], periods: int = 14) -> Decimal | None:
    if len(values) < periods + 1:
        return None
    changes = [current - previous for previous, current in zip(values, values[1:], strict=False)]
    gains = [max(change, Decimal("0")) for change in changes]
    losses = [max(-change, Decimal("0")) for change in changes]
    average_gain = sum(gains[:periods], Decimal("0")) / Decimal(periods)
    average_loss = sum(losses[:periods], Decimal("0")) / Decimal(periods)
    for gain, loss in zip(gains[periods:], losses[periods:], strict=True):
        average_gain = (average_gain * (periods - 1) + gain) / Decimal(periods)
        average_loss = (average_loss * (periods - 1) + loss) / Decimal(periods)
    if average_loss == 0:
        return Decimal("100") if average_gain > 0 else Decimal("50")
    strength = average_gain / average_loss
    return Decimal("100") - Decimal("100") / (Decimal("1") + strength)


def _atr(candles: Sequence[Candle], periods: int = 14) -> Decimal | None:
    if len(candles) < periods + 1:
        return None
    ranges: list[Decimal] = []
    for previous, current in zip(candles[-periods - 1 : -1], candles[-periods:], strict=True):
        high = _decimal(current.high)
        low = _decimal(current.low)
        previous_close = _decimal(previous.close)
        ranges.append(max(high - low, abs(high - previous_close), abs(low - previous_close)))
    return sum(ranges, Decimal("0")) / Decimal(periods)


def _macd_histogram(values: Sequence[Decimal]) -> Decimal | None:
    fast = _ema_series(values, 12)
    slow = _ema_series(values, 26)
    macd: list[Decimal] = []
    for left, right in zip(fast, slow, strict=True):
        if left is not None and right is not None:
            macd.append(left - right)
    if len(macd) < 9:
        return None
    signal = _ema(macd, 9)
    return macd[-1] - signal if signal is not None else None


def _bollinger(values: Sequence[Decimal], periods: int = 20) -> tuple[Decimal, Decimal] | None:
    if len(values) < periods:
        return None
    window = values[-periods:]
    mean = sum(window, Decimal("0")) / Decimal(periods)
    variance = sum(((value - mean) ** 2 for value in window), Decimal("0")) / Decimal(periods)
    deviation = Decimal(str(math.sqrt(float(variance))))
    return mean + deviation * 2, mean - deviation * 2


def _relative_volume(candles: Sequence[Candle], periods: int = 20) -> Decimal | None:
    if len(candles) < periods + 1:
        return None
    prior = [_decimal(row.volume_contracts) for row in candles[-periods - 1 : -1]]
    baseline = sum(prior, Decimal("0")) / Decimal(periods)
    return _decimal(candles[-1].volume_contracts) / baseline if baseline > 0 else None


def _bias(candles: Sequence[Candle]) -> str:
    closes = [_decimal(row.close) for row in candles]
    ema20 = _ema(closes, 20)
    ema50 = _ema(closes, 50)
    histogram = _macd_histogram(closes)
    if ema20 is None or ema50 is None or histogram is None:
        return "UNAVAILABLE"
    if closes[-1] > ema20 > ema50 and histogram > 0:
        return "BULLISH"
    if closes[-1] < ema20 < ema50 and histogram < 0:
        return "BEARISH"
    return "NEUTRAL"


def _structured_bias(candles: Sequence[Candle]) -> str:
    """Mirrored EMA plus confirmed non-repainting structure rule."""
    closes = [_decimal(row.close) for row in candles]
    ema20 = _ema(closes, 20)
    ema50 = _ema(closes, 50)
    if ema20 is None or ema50 is None:
        return "UNAVAILABLE"
    events = structure_events(candles)
    latest_high = next(
        (event.kind.value for event in reversed(events) if event.kind.value in {"HH", "LH"}),
        None,
    )
    latest_low = next(
        (event.kind.value for event in reversed(events) if event.kind.value in {"HL", "LL"}),
        None,
    )
    if closes[-1] > ema20 > ema50 and latest_high == "HH" and latest_low == "HL":
        return "BULLISH"
    if closes[-1] < ema20 < ema50 and latest_high == "LH" and latest_low == "LL":
        return "BEARISH"
    return "NEUTRAL"


def _continuous_suffix(candles: Sequence[Candle], *, minutes: int) -> list[Candle]:
    ordered = sorted(candles, key=lambda row: row.open_time)
    if not ordered:
        return []
    start = len(ordered) - 1
    interval = timedelta(minutes=minutes)
    while start > 0 and ordered[start].open_time - ordered[start - 1].open_time == interval:
        start -= 1
    return ordered[start:]


def _horizon_coverage(
    candles: Sequence[Candle],
    *,
    minutes: int,
    expected_latest_close: datetime,
    health: dict | None,
    fetch_health: dict | None,
    arrived_after_cutoff: bool,
    empty_reason: str,
) -> HorizonCoverage:
    ordered = sorted(candles, key=lambda row: row.open_time)
    latest_close = ordered[-1].open_time + timedelta(minutes=minutes) if ordered else None
    attempt = (
        datetime.fromisoformat(fetch_health["last_attempt_at_utc"])
        if fetch_health and fetch_health.get("last_attempt_at_utc")
        else None
    )
    success = (
        datetime.fromisoformat(fetch_health["last_success_at_utc"])
        if fetch_health and fetch_health.get("last_success_at_utc")
        else None
    )
    common = {
        "actual_count": len(ordered),
        "required_count": 50,
        "latest_eligible_close_utc": latest_close,
        "last_fetch_attempt_utc": attempt,
        "last_fetch_success_utc": success,
    }
    if not ordered:
        if arrived_after_cutoff:
            return HorizonCoverage(
                state="AFTER_CUTOFF", reason="data arrived after cutoff", **common
            )
        if health and health.get("state") == "UNAVAILABLE":
            return HorizonCoverage(state="FAILED", reason="failed request", **common)
        return HorizonCoverage(state="MISSING", reason=empty_reason, **common)
    if latest_close is None or latest_close < expected_latest_close:
        if arrived_after_cutoff:
            return HorizonCoverage(
                state="AFTER_CUTOFF", reason="data arrived after cutoff", **common
            )
        return HorizonCoverage(
            state="STALE",
            reason=(
                "stale tail; latest eligible close "
                f"{latest_close.astimezone(UTC).isoformat() if latest_close else 'unavailable'}"
            ),
            **common,
        )
    relevant = ordered[-min(50, len(ordered)) :]
    interval = timedelta(minutes=minutes)
    if any(
        current.open_time - previous.open_time != interval
        for previous, current in zip(relevant, relevant[1:], strict=False)
    ):
        return HorizonCoverage(state="GAPPED", reason="internal gap in required window", **common)
    if len(ordered) < 50:
        return HorizonCoverage(
            state="WARMING_UP",
            reason=f"warming up; {len(ordered)}/50 eligible candles",
            **common,
        )
    return HorizonCoverage(state="FRESH", reason="complete and current", **common)


def _optional_source_state(
    *,
    enabled: bool,
    credential_present: bool,
    observation_sources: set[str],
    accepted_sources: set[str],
    health: dict | None,
) -> str:
    if not enabled:
        return "DISABLED"
    if not credential_present:
        return "MISSING_CREDENTIALS"
    if observation_sources & accepted_sources:
        return "AVAILABLE"
    if health is not None:
        detail = str(health.get("detail", "")).lower()
        if health.get("state") == "ACCESS_DENIED":
            return "ACCESS_DENIED"
        if "403" in detail or "401" in detail or "access" in detail or "entitle" in detail:
            return "ACCESS_DENIED"
        if health.get("state") == "UNAVAILABLE":
            return "FAILED"
        if health.get("state") == "STALE":
            return "STALE"
    return "NO_ELIGIBLE_OBSERVATION"


def split_telegram_sections(
    sections: Sequence[str],
    *,
    maximum_length: int = 3900,
    report_label: str = "BTC 5-minute report",
) -> tuple[str, ...]:
    """Pack whole report sections into bounded plain-text Telegram messages."""
    if maximum_length < 256:
        raise ValueError("maximum_length is too small for a readable report")
    truncation_notice = "\n[Section truncated for Telegram; complete report remains in dashboard.]"
    normalized_label = report_label.strip()
    if not normalized_label or "\n" in normalized_label:
        raise ValueError("report_label must be one non-empty line")
    header_reserve = len(f"{normalized_label} (9999/9999)\n")
    payload_limit = maximum_length - header_reserve
    parts: list[str] = []
    current = ""
    for original in sections:
        section = original
        if len(section) > payload_limit:
            available = payload_limit - len(truncation_notice)
            prefix = section[:available]
            boundary = max(prefix.rfind("\n"), prefix.rfind(" "))
            if boundary >= available // 2:
                prefix = prefix[:boundary]
            section = prefix.rstrip() + truncation_notice
        candidate = section if not current else current + "\n\n" + section
        if len(candidate) <= payload_limit:
            current = candidate
        else:
            parts.append(current)
            current = section
    if current:
        parts.append(current)
    total = len(parts)
    if total > 1:
        parts = [
            f"{normalized_label} ({index}/{total})\n{part}" for index, part in enumerate(parts, 1)
        ]
        if any(len(part) > maximum_length for part in parts):
            raise ValueError("Part numbering exceeds the Telegram message bound")
    return tuple(parts)


def _level(candles: Sequence[Candle], high: bool) -> Decimal | None:
    if not candles:
        return None
    values = (_decimal(row.high) if high else _decimal(row.low) for row in candles[-20:])
    return max(values) if high else min(values)


def _return_percent(candles: Sequence[Candle], bars: int) -> Decimal | None:
    if bars < 1 or len(candles) < bars + 1:
        return None
    start = _decimal(candles[-bars - 1].close)
    if start <= 0:
        return None
    return (_decimal(candles[-1].close) - start) / start * Decimal("100")


def _numeric_change(current: str | None, previous: str | None) -> str:
    if current is None or previous is None:
        return "unavailable"
    difference = Decimal(current) - Decimal(previous)
    state = "unchanged" if difference == 0 else "changed"
    return f"{previous} -> {current} ({difference:+f}; {state})"


def binance_net_taker_quote_flow(
    total_quote_volume: Decimal, taker_buy_quote_volume: Decimal
) -> Decimal:
    """Fixed-window Binance flow: 2 * taker-buy quote volume - total quote volume."""
    if (
        total_quote_volume < 0
        or taker_buy_quote_volume < 0
        or taker_buy_quote_volume > total_quote_volume
    ):
        raise ValueError("Binance quote volumes must be non-negative and internally consistent")
    return taker_buy_quote_volume * Decimal("2") - total_quote_volume


def long_liquidation_share(
    long_liquidations: Decimal, short_liquidations: Decimal
) -> Decimal | None:
    if long_liquidations < 0 or short_liquidations < 0:
        raise ValueError("Liquidations must be non-negative")
    total = long_liquidations + short_liquidations
    return long_liquidations / total if total > 0 else None


def _trade_flow(trades: Sequence, requested: int) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    rows = list(trades[-requested:])
    buy = sum((trade.contracts for trade in rows if trade.aggressor == "BUY"), Decimal("0"))
    sell = sum((trade.contracts for trade in rows if trade.aggressor == "SELL"), Decimal("0"))
    elapsed = (
        Decimal(str((rows[-1].event_time_utc - rows[0].event_time_utc).total_seconds()))
        if len(rows) > 1
        else Decimal("0")
    )
    return buy, sell, buy - sell, max(elapsed, Decimal("0"))


def _taker_ratio(total: str | None, net: str | None) -> str | None:
    if total is None or net is None:
        return None
    total_value = Decimal(total)
    net_value = Decimal(net)
    buy = (total_value + net_value) / Decimal("2")
    sell = (total_value - net_value) / Decimal("2")
    if buy < 0 or sell <= 0:
        return None
    return _fmt(buy / sell, 4)


class BTCReportService:
    def __init__(self, store: Store, settings: Settings):
        self.store = store
        self.settings = settings

    def generate(
        self,
        scheduled_close: datetime,
        *,
        generated_at: datetime | None = None,
        mode: BTCReportMode = BTCReportMode.ORIGINAL_LIVE,
        revision: str | None = None,
    ) -> BTCFiveMinuteReport:
        close = _aware(scheduled_close, "scheduled_close")
        if close.second or close.microsecond or close.minute % 5:
            raise ValueError("scheduled_close must be aligned to five minutes")
        existing = self.store.btc_report_for_slot(close, mode.value, revision=revision)
        if existing is not None:
            return existing
        publication_cutoff = close + timedelta(seconds=self.settings.btc_report_grace_seconds)
        generated = _aware(generated_at or datetime.now(UTC), "generated_at")
        if generated < publication_cutoff:
            raise ValueError("generation attempted before the publication cutoff")
        candles_5m = self.store.latest_rest_candles(
            symbol=self.settings.btc_symbol,
            resolution="5m",
            through=publication_cutoff,
            limit=5000,
        )
        candles_1h = self.store.latest_rest_candles(
            symbol=self.settings.btc_symbol,
            resolution="1h",
            through=publication_cutoff,
            limit=5000,
        )
        candles_5m = [row for row in candles_5m if row.open_time + timedelta(minutes=5) <= close]
        candles_1h = [row for row in candles_1h if row.open_time + timedelta(hours=1) <= close]
        trade_tail = self.store.raw_events(
            symbol=self.settings.btc_symbol,
            channels=("trades",),
            end=close + timedelta(microseconds=1),
            received_end=publication_cutoff,
            limit=5000,
        )
        from marketintel.replay import replay_order_book, replay_trade_records

        evidence_errors: list[str] = []
        try:
            tail_trades = replay_trade_records(
                trade_tail, symbol=self.settings.btc_symbol, through=publication_cutoff
            )
        except (DeltaDataIntegrityError, ValueError, KeyError) as exc:
            tail_trades = []
            evidence_errors.append(f"Executed-trade replay failed closed: {type(exc).__name__}.")
        trades = [
            trade for trade in tail_trades if trade.event_time_utc >= close - timedelta(minutes=5)
        ]
        buy_contracts = sum(
            (trade.contracts for trade in trades if trade.aggressor == "BUY"), Decimal("0")
        )
        sell_contracts = sum(
            (trade.contracts for trade in trades if trade.aggressor == "SELL"), Decimal("0")
        )
        flow_500 = _trade_flow(tail_trades, 500)
        flow_5000 = _trade_flow(tail_trades, 5000)
        book_events = self.store.book_replay_events(
            symbol=self.settings.btc_symbol,
            through=publication_cutoff,
            event_through=close,
        )
        try:
            book = replay_order_book(
                book_events,
                symbol=self.settings.btc_symbol,
                max_age_seconds=self.settings.delta_book_max_age_seconds,
                through=publication_cutoff,
            )
        except (DeltaDataIntegrityError, ValueError, KeyError) as exc:
            book = replay_order_book((), symbol=self.settings.btc_symbol, through=close)
            evidence_errors.append(f"Order-book replay failed closed: {type(exc).__name__}.")
        book_top = book.top_of_book(now=publication_cutoff)
        context_rows = self.store.btc_context_as_of(publication_cutoff)
        context_enabled = {
            "binance_spot": self.settings.binance_context_enabled,
            "binance_futures": self.settings.binance_futures_context_enabled,
            "coinbase_spot": self.settings.coinbase_context_enabled,
            "alternative_me": self.settings.alternative_me_context_enabled,
            "marketaux": self.settings.marketaux_context_enabled
            and bool(self.settings.marketaux_api_key.get_secret_value()),
            "fred": self.settings.fred_context_enabled
            and bool(self.settings.fred_api_key.get_secret_value()),
            "coinglass": self.settings.coinglass_enabled and bool(self.settings.coinglass_api_key),
        }
        context_health = {
            name: self.store.source_health_as_of(f"btc_context:{name}", through=publication_cutoff)
            for name in (
                "binance_spot",
                "binance_futures",
                "coinbase_spot",
                "alternative_me",
                "marketaux",
                "fred",
                "coinglass",
            )
        }

        def context_health_name(source: str) -> str | None:
            if source.startswith("binance_spot"):
                return "binance_spot"
            if source.startswith("binance_usdm"):
                return "binance_futures"
            return {
                "coinbase_exchange_rest_candles": "coinbase_spot",
                "alternative_me_fng": "alternative_me",
                "marketaux_news": "marketaux",
                "fred_series_observations": "fred",
                "coinglass_v4": "coinglass",
            }.get(source)

        def eligible_context_row(row: dict) -> bool:
            if row.get("freshness") != "FRESH":
                return False
            health_name = context_health_name(str(row["source"]))
            if health_name and not context_enabled[health_name]:
                return False
            health = context_health.get(health_name) if health_name else None
            return health is None or health.get("state") in {
                "AVAILABLE",
                "VALID",
                "CONNECTED",
            }

        eligible_context_rows = [row for row in context_rows if eligible_context_row(row)]

        def context_value(source: str, metric: str) -> str | None:
            row = next(
                (
                    item
                    for item in eligible_context_rows
                    if item["source"] == source and item["metric"] == metric
                ),
                None,
            )
            return str(row["value"]) if row is not None else None

        try:
            candles_4h = resample_closed_candles(
                candles_1h, target_resolution="4h", through=publication_cutoff
            )
        except FeatureIntegrityError:
            candles_4h = []

        hourly_source = f"delta_btc_hourly:{self.settings.btc_symbol}"
        hourly_health = self.store.source_health_as_of(hourly_source, through=publication_cutoff)
        hourly_fetch_health = self.store.source_health_as_of(
            f"delta_btc_hourly_fetch:{self.settings.btc_symbol}",
            through=publication_cutoff,
        )
        hourly_after_cutoff = self.store.rest_candle_arrived_after(
            symbol=self.settings.btc_symbol,
            resolution="1h",
            publication_cutoff=publication_cutoff,
            observed_through=generated,
            eligible_through=close,
        )
        expected_hourly_close = close.replace(minute=0, second=0, microsecond=0)
        expected_four_hour_close = expected_hourly_close.replace(
            hour=(expected_hourly_close.hour // 4) * 4
        )
        one_hour_coverage = _horizon_coverage(
            candles_1h,
            minutes=60,
            expected_latest_close=expected_hourly_close,
            health=hourly_health,
            fetch_health=hourly_fetch_health,
            arrived_after_cutoff=hourly_after_cutoff,
            empty_reason="missing history",
        )
        four_hour_coverage = _horizon_coverage(
            candles_4h,
            minutes=240,
            expected_latest_close=expected_four_hour_close,
            health=hourly_health,
            fetch_health=hourly_fetch_health,
            arrived_after_cutoff=hourly_after_cutoff,
            empty_reason="missing hourly history",
        )
        horizon_coverage = {
            "1h": one_hour_coverage,
            "4h": four_hour_coverage,
        }
        eligible_hourly = (
            _continuous_suffix(candles_1h, minutes=60) if one_hour_coverage.state == "FRESH" else []
        )
        eligible_four_hour = (
            _continuous_suffix(candles_4h, minutes=240)
            if four_hour_coverage.state == "FRESH"
            else []
        )

        latest = candles_5m[-1] if candles_5m else None
        complete_latest = bool(latest and latest.open_time + timedelta(minutes=5) == close)
        closes = [_decimal(row.close) for row in candles_5m]
        ema20 = _ema(closes, 20)
        ema50 = _ema(closes, 50)
        rsi = _rsi(closes)
        macd = _macd_histogram(closes)
        atr = _atr(candles_5m)
        bands = _bollinger(closes)
        rvol = _relative_volume(candles_5m)
        short_bias = _bias(candles_5m) if complete_latest else "UNAVAILABLE"
        one_hour_bias = _structured_bias(eligible_hourly)
        four_hour_bias = _structured_bias(eligible_four_hour)
        if one_hour_bias == four_hour_bias and one_hour_bias in {"BULLISH", "BEARISH"}:
            context_bias = one_hour_bias
        elif "UNAVAILABLE" in {one_hour_bias, four_hour_bias}:
            context_bias = "UNAVAILABLE"
        else:
            context_bias = "NEUTRAL"
        if short_bias == context_bias == "BULLISH":
            posture = "WATCH_LONG"
            agreement = "5m and 1h/4h rules align bullish; this is uncalibrated observation."
        elif short_bias == context_bias == "BEARISH":
            posture = "WATCH_SHORT"
            agreement = "5m and 1h/4h rules align bearish; this is uncalibrated observation."
        elif "UNAVAILABLE" in {short_bias, context_bias}:
            posture = "UNAVAILABLE"
            agreement = "Required closed-candle context is unavailable or incomplete."
        else:
            posture = "WAIT"
            agreement = "Timeframe rules do not align; no directional posture is published."

        day = close.date()
        today = [row for row in candles_5m if row.open_time.date() == day]
        previous = [row for row in candles_5m if row.open_time.date() < day]
        previous_day = max((row.open_time.date() for row in previous), default=None)
        prior_day = [row for row in previous if row.open_time.date() == previous_day]
        levels = {
            "session_open": _fmt(_decimal(today[0].open)) if today else None,
            "session_high": _fmt(max((_decimal(row.high) for row in today), default=None)),
            "session_low": _fmt(min((_decimal(row.low) for row in today), default=None)),
            "previous_close": _fmt(_decimal(prior_day[-1].close)) if prior_day else None,
            "swing_high_20": _fmt(_level(candles_5m, True)),
            "swing_low_20": _fmt(_level(candles_5m, False)),
        }
        indicators = {
            "close": _fmt(_decimal(latest.close)) if latest else None,
            "delta_volume_contracts_5m": (
                _fmt(_decimal(latest.volume_contracts), 4) if latest else None
            ),
            "rsi_14": _fmt(rsi),
            "ema_20": _fmt(ema20),
            "ema_50": _fmt(ema50),
            "macd_12_26_9_histogram": _fmt(macd, 4),
            "atr_14": _fmt(atr),
            "bollinger_upper_20_2": _fmt(bands[0]) if bands else None,
            "bollinger_lower_20_2": _fmt(bands[1]) if bands else None,
            "relative_volume_20": _fmt(rvol, 3),
            "delta_buy_contracts_5m": _fmt(buy_contracts, 4) if trades else None,
            "delta_sell_contracts_5m": _fmt(sell_contracts, 4) if trades else None,
            "delta_net_taker_contracts_5m": (
                _fmt(buy_contracts - sell_contracts, 4) if trades else None
            ),
            "best_bid": _fmt(book_top[0]) if book_top else None,
            "best_ask": _fmt(book_top[1]) if book_top else None,
            "delta_last_500_contracts": _fmt(flow_500[2], 4) if tail_trades else None,
            "delta_last_500_elapsed_seconds": _fmt(flow_500[3], 3) if tail_trades else None,
            "delta_last_5000_contracts": _fmt(flow_5000[2], 4) if tail_trades else None,
            "delta_last_5000_elapsed_seconds": (_fmt(flow_5000[3], 3) if tail_trades else None),
            "return_1h_percent": _fmt(_return_percent(candles_5m, 12), 3),
            "return_4h_percent": _fmt(_return_percent(candles_5m, 48), 3),
            "return_24h_percent": _fmt(_return_percent(candles_5m, 288), 3),
            "high_24h": (
                _fmt(max((_decimal(row.high) for row in candles_5m[-288:]), default=None))
                if len(candles_5m) >= 288
                else None
            ),
            "low_24h": (
                _fmt(min((_decimal(row.low) for row in candles_5m[-288:]), default=None))
                if len(candles_5m) >= 288
                else None
            ),
            "atr_4h_14": _fmt(_atr(eligible_four_hour), 2),
            "binance_spot_close": context_value("binance_spot_rest_klines", "spot_close"),
            "binance_spot_net_flow_5m": context_value(
                "binance_spot_rest_klines", "spot_net_taker_quote_flow_5m"
            ),
            "binance_spot_quote_volume_5m": context_value(
                "binance_spot_rest_klines", "spot_quote_volume_5m"
            ),
            "binance_spot_net_flow_1h": context_value(
                "binance_spot_rest_klines", "spot_net_taker_quote_flow_1h"
            ),
            "binance_spot_net_flow_24h": context_value(
                "binance_spot_rest_klines", "spot_net_taker_quote_flow_24h"
            ),
            "binance_spot_high_24h": context_value("binance_spot_24h_ticker", "rolling_24h_high"),
            "binance_spot_low_24h": context_value("binance_spot_24h_ticker", "rolling_24h_low"),
            "binance_spot_volume_24h": context_value(
                "binance_spot_24h_ticker", "rolling_24h_quote_volume"
            ),
            "coinbase_spot_close": context_value("coinbase_exchange_rest_candles", "spot_close"),
            "fear_and_greed": context_value("alternative_me_fng", "fear_and_greed"),
            "binance_open_interest": context_value("binance_usdm_open_interest", "open_interest"),
            "binance_funding_estimate": context_value(
                "binance_usdm_premium_index", "funding_rate_current_estimate"
            ),
            "binance_funding_settled": context_value(
                "binance_usdm_funding_history", "funding_rate_latest_settled"
            ),
            "binance_funding_interval_hours": context_value(
                "binance_usdm_funding_info", "funding_interval_hours"
            ),
            "binance_futures_net_flow_5m": context_value(
                "binance_usdm_rest_klines", "futures_net_taker_quote_flow_5m"
            ),
            "binance_futures_quote_volume_5m": context_value(
                "binance_usdm_rest_klines", "futures_quote_volume_5m"
            ),
            "aggregate_open_interest_usd": context_value("coinglass_v4", "open_interest_usd"),
            "oi_weighted_funding": context_value("coinglass_v4", "oi_weighted_funding_rate_close"),
        }
        indicators["binance_spot_taker_ratio_5m"] = _taker_ratio(
            indicators["binance_spot_quote_volume_5m"],
            indicators["binance_spot_net_flow_5m"],
        )
        indicators["binance_futures_taker_ratio_5m"] = _taker_ratio(
            indicators["binance_futures_quote_volume_5m"],
            indicators["binance_futures_net_flow_5m"],
        )
        required_failures: list[str] = []
        required_failures.extend(evidence_errors)
        if not complete_latest:
            required_failures.append(
                "The scheduled 5m candle is absent; no partial candle was used."
            )
        if one_hour_coverage.state != "FRESH":
            required_failures.append(
                "1–4h context unavailable · "
                f"{one_hour_coverage.actual_count}/50 closed hourly candles · "
                f"{one_hour_coverage.reason}."
            )
        if four_hour_coverage.state != "FRESH":
            required_failures.append(
                "4–24h assessment unavailable · "
                f"{four_hour_coverage.actual_count}/50 complete four-hour candles · "
                f"{four_hour_coverage.reason}."
            )
        if not trades:
            required_failures.append(
                "No point-in-time executed-trade flow is available for this slot."
            )
        if book_top is None:
            required_failures.append(
                "No fresh, validated point-in-time Delta order book is available: "
                f"{book.quality(now=publication_cutoff)[1]}."
            )
        observed_sources = {row["source"] for row in eligible_context_rows}
        enabled_binance_health = [
            health
            for enabled, health in (
                (self.settings.binance_context_enabled, context_health["binance_spot"]),
                (
                    self.settings.binance_futures_context_enabled,
                    context_health["binance_futures"],
                ),
            )
            if enabled and health is not None
        ]

        def health_priority(health: dict) -> tuple[int, str]:
            detail = str(health.get("detail", "")).lower()
            state = health.get("state")
            if state == "ACCESS_DENIED" or any(
                marker in detail for marker in ("403", "401", "access", "entitle")
            ):
                priority = 3
            elif state == "UNAVAILABLE":
                priority = 2
            elif state == "STALE":
                priority = 1
            else:
                priority = 0
            return priority, str(health.get("heartbeat_at_utc", ""))

        binance_health = (
            max(enabled_binance_health, key=health_priority) if enabled_binance_health else None
        )
        optional_coverage = {
            "binance": _optional_source_state(
                enabled=(
                    self.settings.binance_context_enabled
                    or self.settings.binance_futures_context_enabled
                ),
                credential_present=True,
                observation_sources=observed_sources,
                accepted_sources={
                    "binance_spot_rest_klines",
                    "binance_spot_24h_ticker",
                    "binance_usdm_open_interest",
                    "binance_usdm_premium_index",
                    "binance_usdm_funding_history",
                    "binance_usdm_funding_info",
                    "binance_usdm_rest_klines",
                },
                health=binance_health,
            ),
            "coinbase": _optional_source_state(
                enabled=self.settings.coinbase_context_enabled,
                credential_present=True,
                observation_sources=observed_sources,
                accepted_sources={"coinbase_exchange_rest_candles"},
                health=context_health["coinbase_spot"],
            ),
            "alternative_me": _optional_source_state(
                enabled=self.settings.alternative_me_context_enabled,
                credential_present=True,
                observation_sources=observed_sources,
                accepted_sources={"alternative_me_fng"},
                health=context_health["alternative_me"],
            ),
            "coinglass": _optional_source_state(
                enabled=self.settings.coinglass_enabled,
                credential_present=bool(self.settings.coinglass_api_key),
                observation_sources=observed_sources,
                accepted_sources={"coinglass_v4"},
                health=context_health["coinglass"],
            ),
            "marketaux": _optional_source_state(
                enabled=self.settings.marketaux_context_enabled,
                credential_present=bool(self.settings.marketaux_api_key.get_secret_value()),
                observation_sources=observed_sources,
                accepted_sources={"marketaux_news"},
                health=context_health["marketaux"],
            ),
            "fred": _optional_source_state(
                enabled=self.settings.fred_context_enabled,
                credential_present=bool(self.settings.fred_api_key.get_secret_value()),
                observation_sources=observed_sources,
                accepted_sources={"fred_series_observations"},
                health=context_health["fred"],
            ),
        }
        advisories = (
            "The posture is deterministic and uncalibrated; it is not a probability or advice.",
        )
        warnings = list(required_failures)
        quality = "FRESH" if not required_failures else "INCOMPLETE"
        prior_any = self.store.previous_btc_report(close)
        previous_report = self.store.btc_report_at_close(close - timedelta(minutes=5))
        if previous_report is None and prior_any is None:
            comparison = "No prior scheduled report is available."
        elif previous_report is None:
            comparison = (
                "The immediately preceding scheduled report is missing; "
                "comparable changes are unavailable."
            )
        else:
            price_change = _numeric_change(
                indicators["close"], previous_report.indicators.get("close")
            )
            rvol_change = _numeric_change(
                indicators["relative_volume_20"],
                previous_report.indicators.get("relative_volume_20"),
            )
            macd_change = _numeric_change(
                indicators["macd_12_26_9_histogram"],
                previous_report.indicators.get("macd_12_26_9_histogram"),
            )
            spot_flow_change = _numeric_change(
                indicators["binance_spot_net_flow_5m"],
                previous_report.indicators.get("binance_spot_net_flow_5m"),
            )
            futures_flow_change = _numeric_change(
                indicators["binance_futures_net_flow_5m"],
                previous_report.indicators.get("binance_futures_net_flow_5m"),
            )
            taker_ratio_change = _numeric_change(
                indicators["binance_spot_taker_ratio_5m"],
                previous_report.indicators.get("binance_spot_taker_ratio_5m"),
            )
            oi_change = _numeric_change(
                indicators["binance_open_interest"],
                previous_report.indicators.get("binance_open_interest"),
            )
            comparison = (
                "Previous slot "
                f"{previous_report.scheduled_close_utc.isoformat()}: "
                f"bias {previous_report.short_bias} -> {short_bias}; "
                f"posture {previous_report.posture} -> {posture}. "
                f"Price {price_change}; RVOL {rvol_change}; "
                f"spot flow {spot_flow_change}; futures flow {futures_flow_change}; "
                f"spot taker ratio {taker_ratio_change}; OI {oi_change}; "
                f"5m MACD histogram {macd_change}."
            )
        bias_change = self.store.latest_btc_bias_change(close, short_bias)
        evidence = {
            "schema_version": REPORT_SCHEMA_VERSION,
            "rules_version": REPORT_RULES_VERSION,
            "symbol": self.settings.btc_symbol,
            "scheduled_close_utc": close.isoformat(),
            "market_cutoff_utc": close.isoformat(),
            "publication_cutoff_utc": publication_cutoff.isoformat(),
            "candles_5m": [row.model_dump(mode="json") for row in candles_5m],
            "candles_1h": [row.model_dump(mode="json") for row in candles_1h],
            "trade_event_ids": [event.event_id for event in trade_tail],
            "book_event_ids": [event.event_id for event in book_events],
            "context_observations": context_rows,
            "horizon_coverage": {
                key: value.model_dump(mode="json") for key, value in horizon_coverage.items()
            },
            "optional_coverage": optional_coverage,
        }
        canonical = json.dumps(evidence, sort_keys=True, separators=(",", ":"))
        evidence_digest = hashlib.sha256(canonical.encode()).hexdigest()
        identity = "|".join(
            (
                "BTC",
                "5m",
                close.isoformat(),
                mode.value,
                revision or "original",
                REPORT_SCHEMA_VERSION,
                REPORT_RULES_VERSION,
            )
        )
        report_id = hashlib.sha256(identity.encode()).hexdigest()
        latest_available = max(
            (row.available_at_utc for row in candles_5m if row.available_at_utc is not None),
            default=None,
        )
        provenance_rows = [
            SourceProvenance(
                source=(latest.source if latest else "delta_india_rest_v2_history_candles"),
                venue="Delta Exchange India",
                instrument=self.settings.btc_symbol,
                unit="USD per BTC; volume in verified contract units",
                window_start_utc=candles_5m[0].open_time if candles_5m else None,
                window_end_utc=close,
                effective_at_utc=close,
                observed_at_utc=latest.open_time + timedelta(minutes=5) if latest else None,
                received_at_utc=latest_available,
                freshness="FRESH" if complete_latest else "INCOMPLETE",
                coverage=(
                    f"{len(candles_5m)} closed 5m candles; "
                    f"{one_hour_coverage.actual_count} closed 1h candles; "
                    f"{four_hour_coverage.actual_count} complete 4h candles"
                ),
            )
        ]
        for context in eligible_context_rows:
            provenance_rows.append(
                SourceProvenance(
                    source=context["source"],
                    venue=context["venue"],
                    instrument=context["instrument"],
                    unit=context["unit"],
                    window_start_utc=(
                        datetime.fromisoformat(context["window_start_utc"])
                        if context.get("window_start_utc")
                        else None
                    ),
                    window_end_utc=(
                        datetime.fromisoformat(context["window_end_utc"])
                        if context.get("window_end_utc")
                        else None
                    ),
                    effective_at_utc=datetime.fromisoformat(context["effective_at_utc"]),
                    observed_at_utc=(
                        datetime.fromisoformat(context["observed_at_utc"])
                        if context.get("observed_at_utc")
                        else None
                    ),
                    received_at_utc=datetime.fromisoformat(context["received_at_utc"]),
                    freshness=context["freshness"],
                    coverage=context["coverage"],
                )
            )
        if not eligible_context_rows:
            provenance_rows.append(
                SourceProvenance(
                    source="optional_context_sources",
                    venue="Binance/Coinbase/CoinGlass/Marketaux/Alternative.me/FRED",
                    instrument="BTC and macro context",
                    unit="source-specific",
                    freshness="UNAVAILABLE",
                    coverage="Disabled by default or credentials/entitlements not verified",
                )
            )
        provenance = tuple(provenance_rows)
        context_items = tuple(
            ReportContextItem(
                source=row["source"],
                venue=row["venue"],
                instrument=row["instrument"],
                metric=row["metric"],
                value=str(row["value"]),
                unit=row["unit"],
                evidence_reference=row.get("observation_id"),
                window_start_utc=(
                    datetime.fromisoformat(row["window_start_utc"])
                    if row.get("window_start_utc")
                    else None
                ),
                window_end_utc=(
                    datetime.fromisoformat(row["window_end_utc"])
                    if row.get("window_end_utc")
                    else None
                ),
                effective_at_utc=datetime.fromisoformat(row["effective_at_utc"]),
                observed_at_utc=(
                    datetime.fromisoformat(row["observed_at_utc"])
                    if row.get("observed_at_utc")
                    else None
                ),
                received_at_utc=datetime.fromisoformat(row["received_at_utc"]),
                freshness=row["freshness"],
                coverage=row.get("coverage", "unspecified"),
                source_url=row.get("source_url", ""),
            )
            for row in eligible_context_rows[:32]
        )
        context_summary = tuple(
            f"{row['source']} {row['metric']}={str(row['value'])[:180]} {row['unit']} "
            f"(effective {row['effective_at_utc']})"
            for row in eligible_context_rows[:8]
            if row["source"] in {"marketaux_news", "fred_series_observations", "alternative_me_fng"}
        )
        sections = self._sections(
            close=close,
            display_time_ist=close.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
            quality=quality,
            short_bias=short_bias,
            medium_bias=one_hour_bias,
            slow_bias=four_hour_bias,
            context_bias=context_bias,
            posture=posture,
            agreement=agreement,
            indicators=indicators,
            levels=levels,
            comparison=comparison,
            provenance=provenance,
            warnings=tuple(warnings),
            advisories=advisories,
            horizon_coverage=horizon_coverage,
            optional_coverage=optional_coverage,
            previous_bias=previous_report.short_bias if previous_report else None,
            last_bias_change=bias_change,
            context_summary=context_summary,
        )
        report = BTCFiveMinuteReport(
            report_id=report_id,
            symbol=self.settings.btc_symbol,
            scheduled_close_utc=close,
            market_cutoff_utc=close,
            publication_cutoff_utc=publication_cutoff,
            generated_at_utc=generated,
            display_time_ist=close.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S %Z"),
            mode=mode,
            status=(BTCReportStatus.GENERATED if complete_latest else BTCReportStatus.DEGRADED),
            evidence_digest=evidence_digest,
            previous_report_id=previous_report.report_id if previous_report else None,
            last_bias_change_utc=bias_change,
            source_quality=quality,
            short_bias=short_bias,
            medium_bias=one_hour_bias,
            slow_bias=four_hour_bias,
            context_bias=context_bias,
            posture=posture,
            agreement=agreement,
            comparison_summary=comparison,
            indicators=indicators,
            levels=levels,
            source_provenance=provenance,
            context_items=context_items,
            horizon_coverage=horizon_coverage,
            optional_coverage=optional_coverage,
            required_failures=tuple(required_failures),
            advisories=advisories,
            warnings=tuple(warnings),
            sections=sections,
            rendered_text="\n\n".join(sections),
        )
        telegram = render_telegram_report(
            report,
            previous_report,
            maximum_text_length=self.settings.telegram_report_max_message_length,
        )
        if self.settings.telegram_report_delivery_format == "HTML_COMPATIBILITY":
            payloads = telegram.fallback
            fallback_payloads: tuple[TelegramDeliveryPayload, ...] = ()
        else:
            payloads = telegram.primary
            fallback_payloads = telegram.fallback
        destination = (
            f"telegram:{self.settings.telegram_chat_id}"
            if self.settings.telegram_chat_id
            else "telegram:unconfigured"
        )
        return self.store.persist_btc_report(
            report,
            destination_id=destination,
            payloads=payloads,
            fallback_payloads=fallback_payloads,
            delivery_enabled=(
                self.settings.telegram_reports_enabled
                and bool(self.settings.telegram_bot_token.get_secret_value())
                and bool(self.settings.telegram_chat_id)
                and mode is BTCReportMode.ORIGINAL_LIVE
            ),
            revision=revision,
        )

    @staticmethod
    def _sections(**facts) -> tuple[str, ...]:
        indicators = facts["indicators"]
        levels = facts["levels"]
        unavailable = "unavailable"
        funding_interval = indicators["binance_funding_interval_hours"]
        funding_interval_text = (
            f"per {funding_interval}h interval" if funding_interval else "interval unavailable"
        )
        hourly = facts["horizon_coverage"]["1h"]
        four_hour = facts["horizon_coverage"]["4h"]

        def horizon_summary(coverage: HorizonCoverage, unit: str) -> str:
            unavailable = " unavailable" if coverage.state != "FRESH" else ""
            return (
                f"{unavailable} · {coverage.actual_count}/{coverage.required_count} {unit} · "
                f"{coverage.state} · {coverage.reason}"
            )

        def horizon_evidence(label: str, coverage: HorizonCoverage, unit: str) -> str:
            def value(timestamp: datetime | None) -> str:
                return timestamp.astimezone(UTC).isoformat() if timestamp else "none"

            return (
                f"- {label}: {coverage.actual_count}/{coverage.required_count} {unit}; "
                f"state={coverage.state}; latest eligible close="
                f"{value(coverage.latest_eligible_close_utc)}; fetch attempt="
                f"{value(coverage.last_fetch_attempt_utc)}; fetch success="
                f"{value(coverage.last_fetch_success_utc)}; reason={coverage.reason}"
            )

        hourly_reason = horizon_summary(hourly, "closed hourly candles")
        four_hour_reason = horizon_summary(four_hour, "complete four-hour candles")
        previous_bias = facts["previous_bias"] or "no prior"
        if facts["last_bias_change"] is None:
            since_change = "last verified bias change unavailable"
        else:
            elapsed = facts["close"] - facts["last_bias_change"]
            since_change = f"last change {int(elapsed.total_seconds() // 60)}m ago"
        if facts["short_bias"] == facts["context_bias"]:
            contrary = "No contrary timeframe rule is currently verified."
        else:
            contrary = (
                f"Strongest contrary observation: 5m={facts['short_bias']} while "
                f"1h/4h={facts['context_bias']}."
            )
        return (
            "1. ASSESSMENT\n"
            f"{facts['display_time_ist']} | {previous_bias} -> {facts['short_bias']} | "
            f"{facts['posture']}. {since_change}. "
            f"4-24h={facts['slow_bias']}{four_hour_reason}; "
            f"1-4h={facts['medium_bias']}{hourly_reason}; "
            f"quality={facts['quality']}; agreement={facts['agreement']}",
            "2. LATEST DATA\n"
            f"Delta India BTCUSD close={indicators['close'] or unavailable} USD/BTC; "
            f"returns 1h/4h/24h={indicators['return_1h_percent'] or unavailable}/"
            f"{indicators['return_4h_percent'] or unavailable}/"
            f"{indicators['return_24h_percent'] or unavailable}%; "
            f"24h high/low={indicators['high_24h'] or unavailable}/"
            f"{indicators['low_24h'] or unavailable}; "
            f"RSI(14)={indicators['rsi_14'] or unavailable}; "
            f"EMA20={indicators['ema_20'] or unavailable}; "
            f"EMA50={indicators['ema_50'] or unavailable}; "
            f"MACD histogram={indicators['macd_12_26_9_histogram'] or unavailable}; "
            f"ATR(14)={indicators['atr_14'] or unavailable}; "
            f"4h ATR(14)={indicators['atr_4h_14'] or unavailable}; "
            f"Bollinger={indicators['bollinger_lower_20_2'] or unavailable}.."
            f"{indicators['bollinger_upper_20_2'] or unavailable}; "
            f"RVOL={indicators['relative_volume_20'] or unavailable}; "
            f"Delta 5m buy/sell/net={indicators['delta_buy_contracts_5m'] or unavailable}/"
            f"{indicators['delta_sell_contracts_5m'] or unavailable}/"
            f"{indicators['delta_net_taker_contracts_5m'] or unavailable}; "
            f"last-500 net/elapsed={indicators['delta_last_500_contracts'] or unavailable}/"
            f"{indicators['delta_last_500_elapsed_seconds'] or unavailable} seconds; "
            f"last-5000 net/elapsed={indicators['delta_last_5000_contracts'] or unavailable}/"
            f"{indicators['delta_last_5000_elapsed_seconds'] or unavailable} seconds; "
            f"book={indicators['best_bid'] or unavailable}/"
            f"{indicators['best_ask'] or unavailable}. "
            f"Binance BTCUSDT={indicators['binance_spot_close'] or unavailable} USDT/BTC; "
            f"Binance rolling 24h high/low/volume="
            f"{indicators['binance_spot_high_24h'] or unavailable}/"
            f"{indicators['binance_spot_low_24h'] or unavailable}/"
            f"{indicators['binance_spot_volume_24h'] or unavailable} USDT; "
            f"spot net flow 5m/1h/24h="
            f"{indicators['binance_spot_net_flow_5m'] or unavailable}/"
            f"{indicators['binance_spot_net_flow_1h'] or unavailable}/"
            f"{indicators['binance_spot_net_flow_24h'] or unavailable} USDT; "
            f"spot taker buy/sell ratio 5m="
            f"{indicators['binance_spot_taker_ratio_5m'] or unavailable}; "
            f"Coinbase BTC-USD={indicators['coinbase_spot_close'] or unavailable} USD/BTC; "
            f"Binance USD-M OI={indicators['binance_open_interest'] or unavailable} contracts; "
            f"aggregate OI={indicators['aggregate_open_interest_usd'] or unavailable} USD; "
            f"futures 5m net flow={indicators['binance_futures_net_flow_5m'] or unavailable} "
            f"USDT; futures taker ratio="
            f"{indicators['binance_futures_taker_ratio_5m'] or unavailable}; "
            f"funding settled/estimate="
            f"{indicators['binance_funding_settled'] or unavailable}/"
            f"{indicators['binance_funding_estimate'] or unavailable} "
            f"({funding_interval_text}); "
            f"OI-weighted funding={indicators['oi_weighted_funding'] or unavailable}; "
            f"Fear & Greed={indicators['fear_and_greed'] or unavailable}.",
            "3. CHANGES VS PRIOR\n" + facts["comparison"],
            "4. INTERPRETATION\n"
            + facts["agreement"]
            + " "
            + contrary
            + " No candidate confirmation, probability or execution instruction is implied.",
            "5. KEY LEVELS\n"
            f"Session open={levels['session_open'] or unavailable}; "
            f"high={levels['session_high'] or unavailable}; "
            f"low={levels['session_low'] or unavailable}; "
            f"previous close={levels['previous_close'] or unavailable}; "
            f"20-bar swing={levels['swing_low_20'] or unavailable}.."
            f"{levels['swing_high_20'] or unavailable}. Reassess after a completed 5m "
            "close beyond a stored swing level with complete, corroborating flow; an "
            "intra-candle touch alone does not qualify.",
            "6. INSTITUTIONAL / MACRO / NEWS\n"
            "Binance taker flow, cross-venue pricing, CoinGlass, news, sentiment and FRED macro "
            "are included only when independently configured, entitled and point-in-time valid. "
            "DXY and FedWatch probabilities are unavailable without an entitled "
            "timestamped source.\n"
            + (
                "\n".join(f"- {line[:240]}" for line in facts["context_summary"][:4])
                if facts["context_summary"]
                else "- No entitled macro/news observations are available at this boundary."
            )
            + "\n"
            + "\n".join(
                f"- {source.source[:60]}: {source.freshness}; {source.coverage[:180]}"
                for source in facts["provenance"][:6]
            )
            + "\nHorizon evidence:\n"
            + horizon_evidence("1h", hourly, "closed hourly candles")
            + "\n"
            + horizon_evidence("4h", four_hour, "complete four-hour candles")
            + "\nOptional coverage: "
            + "; ".join(
                f"{source}={state}" for source, state in sorted(facts["optional_coverage"].items())
            ),
            "7. CONCLUSION / POSTURE\n"
            f"{facts['posture']} - deterministic, uncalibrated research observation only. "
            "Automatic trading is absent.\n"
            + "\n".join(f"- {message}" for message in (*facts["warnings"], *facts["advisories"])),
        )


class TelegramTransientError(RuntimeError):
    def __init__(self, message: str, *, retry_after_seconds: int | None = None):
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class TelegramReceiptUnknown(RuntimeError):
    pass


class TelegramFormatRejected(RuntimeError):
    """Telegram definitively rejected the selected structured message format."""


class TelegramTransport(Protocol):
    async def send(
        self,
        *,
        token: str,
        chat_id: str,
        payload: TelegramDeliveryPayload | None = None,
        text: str | None = None,
    ) -> str: ...


class TelegramBotTransport:
    def __init__(self, client: httpx.AsyncClient | None = None):
        self.client = client

    async def send(
        self,
        *,
        token: str,
        chat_id: str,
        payload: TelegramDeliveryPayload | None = None,
        text: str | None = None,
    ) -> str:
        if payload is None:
            if text is None:
                raise ValueError("Telegram payload is required")
            payload = TelegramDeliveryPayload(
                format_version="btc-telegram-plain-v1",
                payload_type=TelegramPayloadType.PLAIN_TEXT_V1,
                content=text,
            )
        method = "sendMessage"
        body: dict[str, object] = {"chat_id": chat_id}
        if payload.payload_type is TelegramPayloadType.RICH_BLOCKS_V1:
            method = "sendRichMessage"
            try:
                rich_message = json.loads(payload.content)
            except (TypeError, ValueError) as exc:
                raise ValueError("Persisted Telegram rich payload is invalid JSON") from exc
            if not isinstance(rich_message, dict):
                raise ValueError("Persisted Telegram rich payload must be an object")
            body["rich_message"] = rich_message
        else:
            body["text"] = payload.content
            body["link_preview_options"] = {"is_disabled": True}
            if payload.payload_type is TelegramPayloadType.HTML_V1:
                body["parse_mode"] = "HTML"
        owned = self.client is None
        client = self.client or httpx.AsyncClient(timeout=10)
        try:
            response = await client.post(
                f"{TELEGRAM_API}/bot{token}/{method}",
                json=body,
            )
        except (httpx.ConnectTimeout, httpx.PoolTimeout, httpx.ConnectError) as exc:
            raise TelegramTransientError("Telegram connection failed") from exc
        except httpx.RequestError as exc:
            raise TelegramReceiptUnknown(
                "Telegram request failed after dispatch may have started"
            ) from exc
        finally:
            if owned:
                await client.aclose()
        if response.status_code == 429 or response.status_code >= 500:
            retry_after: int | None = None
            try:
                retry_after = int(response.json().get("parameters", {}).get("retry_after"))
            except (AttributeError, TypeError, ValueError):
                header = response.headers.get("Retry-After")
                retry_after = int(header) if header and header.isdigit() else None
            raise TelegramTransientError(
                f"telegram_http_{response.status_code}", retry_after_seconds=retry_after
            )
        if payload.payload_type is TelegramPayloadType.RICH_BLOCKS_V1 and response.status_code in {
            400,
            404,
            405,
        }:
            try:
                description = str(response.json().get("description", ""))
            except (AttributeError, TypeError, ValueError):
                description = response.text
            normalized = description.casefold()
            explicit_markers = (
                "sendrichmessage",
                "rich_message",
                "rich message",
                "rich block",
                "method not found",
                "method is not available",
            )
            if any(marker in normalized for marker in explicit_markers):
                raise TelegramFormatRejected(
                    f"telegram_rich_format_rejected_{response.status_code}"
                )
        response.raise_for_status()
        try:
            payload = response.json()
        except ValueError as exc:
            raise TelegramReceiptUnknown("Telegram success response was not valid JSON") from exc
        if not isinstance(payload, dict):
            raise TelegramReceiptUnknown("Telegram success response was not an object")
        if not payload.get("ok"):
            raise RuntimeError("telegram_rejected_message")
        message_id = payload.get("result", {}).get("message_id")
        if message_id is None:
            raise TelegramReceiptUnknown("Telegram response omitted message_id")
        return str(message_id)


class FakeTelegramTransport:
    """Recorded test transport; it never performs network I/O."""

    def __init__(self, outcomes: Sequence[str] = ("fixture-message",)):
        self.outcomes = list(outcomes)
        self.sent: list[str] = []
        self.sent_payloads: list[TelegramDeliveryPayload] = []

    async def send(
        self,
        *,
        token: str,
        chat_id: str,
        payload: TelegramDeliveryPayload | None = None,
        text: str | None = None,
    ) -> str:
        if payload is None:
            if text is None:
                raise ValueError("Telegram payload is required")
            payload = TelegramDeliveryPayload(
                format_version="btc-telegram-plain-v1",
                payload_type=TelegramPayloadType.PLAIN_TEXT_V1,
                content=text,
            )
        self.sent.append(payload.content)
        self.sent_payloads.append(payload)
        outcome = self.outcomes.pop(0) if self.outcomes else "fixture-message"
        if outcome == "TRANSIENT":
            raise TelegramTransientError("fixture transient failure")
        if outcome == "UNKNOWN":
            raise TelegramReceiptUnknown("fixture ambiguous timeout")
        if outcome == "FORMAT_REJECTED":
            raise TelegramFormatRejected("fixture rich-format rejection")
        return outcome


class TelegramReportWorker:
    def __init__(
        self,
        store: Store,
        settings: Settings,
        *,
        transport: TelegramTransport | None = None,
        clock: Callable[[], datetime] | None = None,
    ):
        self.store = store
        self.settings = settings
        self.transport = transport or TelegramBotTransport()
        self.clock = clock or (lambda: datetime.now(UTC))

    async def run_once(self, *, owner: str, now: datetime | None = None) -> bool:
        current = _aware(now or self.clock(), "now")
        if not self.settings.telegram_reports_enabled:
            return False
        token = self.settings.telegram_bot_token.get_secret_value()
        chat = self.settings.telegram_chat_id
        if not token or not chat:
            return False
        part = self.store.claim_btc_report_part(
            owner,
            now=current,
            lease_seconds=self.settings.telegram_report_lease_seconds,
        )
        if part is None:
            return False
        if part["destination_id"] != f"telegram:{chat}":
            self.store.finish_btc_report_part(
                part, status="FAILED", now=current, error="configured destination changed"
            )
            return True
        if not self.store.btc_part_can_send(part):
            return False
        payload = TelegramDeliveryPayload(
            format_version=part["format_version"],
            payload_type=TelegramPayloadType(part["payload_type"]),
            content=part["text"],
        )
        try:
            receipt = await self.transport.send(token=token, chat_id=chat, payload=payload)
        except TelegramFormatRejected as exc:
            self.store.activate_btc_report_fallback(part, now=current, error=type(exc).__name__)
        except TelegramReceiptUnknown as exc:
            self.store.finish_btc_report_part(
                part, status="RECEIPT_UNKNOWN", now=current, error=type(exc).__name__
            )
        except TelegramTransientError as exc:
            attempts = part["attempts"] + 1
            if attempts >= self.settings.telegram_report_max_attempts:
                self.store.finish_btc_report_part(
                    part, status="FAILED", now=current, error=type(exc).__name__
                )
            else:
                self.store.finish_btc_report_part(
                    part,
                    status="RETRY",
                    now=current,
                    retry_at=current
                    + timedelta(
                        seconds=min(
                            exc.retry_after_seconds
                            if exc.retry_after_seconds is not None
                            else 2**attempts,
                            300,
                        )
                    ),
                    error=type(exc).__name__,
                )
        except Exception as exc:
            self.store.finish_btc_report_part(
                part, status="FAILED", now=current, error=type(exc).__name__
            )
        else:
            self.store.finish_btc_report_part(
                part, status="ACKNOWLEDGED", now=current, receipt_id=receipt
            )
        return True

    def run_once_sync(self, *, owner: str, now: datetime | None = None) -> bool:
        return asyncio.run(self.run_once(owner=owner, now=now))


class BTCReportScheduler:
    """Clock-aligned scheduler that publishes only the current due live slot."""

    def __init__(
        self,
        store: Store,
        settings: Settings,
        *,
        clock: Callable[[], datetime] | None = None,
        delivery_worker: TelegramReportWorker | None = None,
    ):
        self.store = store
        self.settings = settings
        self.clock = clock or (lambda: datetime.now(UTC))
        self.service = BTCReportService(store, settings)
        self.delivery_worker = delivery_worker or TelegramReportWorker(store, settings)

    async def run_once(self, *, owner: str, now: datetime | None = None) -> bool:
        current = _aware(now or self.clock(), "now")
        if not self.settings.btc_five_minute_reports_enabled:
            return False
        due = aligned_report_slot(current, grace_seconds=self.settings.btc_report_grace_seconds)
        if self.store.btc_report_for_slot(due, BTCReportMode.ORIGINAL_LIVE.value) is None:
            previous = self.store.latest_btc_report()
            if previous is not None and previous.mode is BTCReportMode.ORIGINAL_LIVE:
                cursor = previous.scheduled_close_utc + timedelta(minutes=5)
                missed: list[datetime] = []
                while cursor < due:
                    missed.append(cursor)
                    cursor += timedelta(minutes=5)
                if missed:
                    self.store.record_missed_btc_slots(
                        missed,
                        observed_at=current,
                        detail="Scheduler recovered after outage; no reconstructed live delivery",
                    )
            report = self.service.generate(
                due, generated_at=current, mode=BTCReportMode.ORIGINAL_LIVE
            )
            self.store.set_status(
                "btc_five_minute_report_worker",
                report.status.value,
                f"Published {report.report_id} for {due.isoformat()}; "
                f"source_quality={report.source_quality}",
            )
            await self.delivery_worker.run_once(owner=owner, now=current)
            return True
        return await self.delivery_worker.run_once(owner=owner, now=current)

    async def run_forever(self, *, owner: str) -> None:
        while True:
            await self.run_once(owner=owner)
            now = _aware(self.clock(), "now")
            next_close = aligned_report_slot(
                now, grace_seconds=self.settings.btc_report_grace_seconds
            ) + timedelta(minutes=5, seconds=self.settings.btc_report_grace_seconds)
            await asyncio.sleep(max((next_close - now).total_seconds(), 0.25))


async def _collect_delta_inputs(store: Store, settings: Settings, close: datetime) -> None:
    """Fetch only public Delta candles needed by the report; no private API is used."""
    from marketintel.delta import DeltaREST

    rest = DeltaREST(settings.delta_rest_url)
    for resolution, span in (("5m", timedelta(hours=26)), ("1h", timedelta(days=12))):
        rows = await rest.historical_candles(settings.btc_symbol, resolution, close - span, close)
        available = datetime.now(UTC)
        store.journal_rest_candles(
            source="delta_india_rest_v2_history_candles",
            symbol=settings.btc_symbol,
            resolution=resolution,
            request_start=close - span,
            request_end=close,
            response_available_at=available,
            candles=rows,
        )


async def main() -> None:
    from marketintel.storage import Store

    parser = argparse.ArgumentParser(description="Generate immutable BTC five-minute reports")
    parser.add_argument("--once", action="store_true", help="Generate one clock-aligned report")
    parser.add_argument("--preview", action="store_true", help="Print text; never send Telegram")
    parser.add_argument(
        "--fixture-preview",
        action="store_true",
        help="Render a labelled synthetic fixture in an isolated temporary database",
    )
    parser.add_argument(
        "--telegram-preview",
        action="store_true",
        help="With --fixture-preview, print exact rich JSON and HTML fallback without sending",
    )
    parser.add_argument("--collect-public-delta", action="store_true")
    parser.add_argument("--scheduled-close", help="ISO-8601 UTC close for deterministic replay")
    parser.add_argument("--mode", choices=[item.value for item in BTCReportMode], default="REPLAY")
    args = parser.parse_args()
    if args.telegram_preview and not args.fixture_preview:
        parser.error("--telegram-preview requires --fixture-preview")
    settings = Settings()
    if args.fixture_preview:
        close = datetime(2026, 11, 28, 10, 0, tzinfo=UTC)
        with tempfile.TemporaryDirectory(prefix="btc-report-fixture-") as directory:
            fixture_settings = settings.model_copy(
                update={
                    "database_path": f"{directory}/fixture.sqlite3",
                    "btc_five_minute_reports_enabled": True,
                    "telegram_reports_enabled": False,
                }
            )
            fixture_store = Store(fixture_settings.database_path)

            def fixture_candles(
                resolution: str, count: int, through: datetime, available: datetime
            ) -> list[Candle]:
                minutes = {"5m": 5, "1h": 60}[resolution]
                start = through - timedelta(minutes=count * minutes)
                rows = []
                for index in range(count):
                    opened = start + timedelta(minutes=index * minutes)
                    price = 60_000 + index * 3
                    rows.append(
                        Candle(
                            symbol="BTCUSD",
                            resolution=resolution,
                            open_time=opened,
                            open=price - 1,
                            high=price + 4,
                            low=price - 3,
                            close=price + 2,
                            volume_contracts=100 + index % 9,
                            source="OFFLINE_FIXTURE_NOT_LIVE",
                            available_at_utc=available,
                        )
                    )
                return rows

            def seed_current_delta_core(slot_close: datetime) -> None:
                event_time = slot_close - timedelta(seconds=1)
                micros = int(event_time.timestamp() * 1_000_000)
                trade, _ = parse_trade_message(
                    {
                        "type": "trades",
                        "sy": "BTCUSD",
                        "p": "60000",
                        "s": "1",
                        "r": "t",
                        "t": micros,
                        "ts": micros + 100,
                    },
                    received_at=slot_close + timedelta(seconds=1),
                )
                fixture_store.append_raw_event(trade)
                asks = [["60010", "2"]]
                bids = [["59990", "3"]]
                checksum = zlib.crc32(b"60010:2|59990:3") & 0xFFFFFFFF
                book = parse_book_message(
                    {
                        "type": "ob_updates",
                        "action": "snapshot",
                        "sy": "BTCUSD",
                        "a": asks,
                        "b": bids,
                        "seq": int(slot_close.timestamp()),
                        "cs": checksum,
                        "ts": micros,
                    },
                    received_at=slot_close + timedelta(seconds=1),
                )
                fixture_store.append_raw_event(book)

            initial_5m = fixture_candles("5m", 320, close, close + timedelta(seconds=2))
            fixture_store.journal_rest_candles(
                source="OFFLINE_FIXTURE_NOT_LIVE",
                symbol="BTCUSD",
                resolution="5m",
                request_start=initial_5m[0].open_time,
                request_end=close,
                response_available_at=close + timedelta(seconds=2),
                candles=initial_5m,
            )
            seed_current_delta_core(close)
            before = BTCReportService(fixture_store, fixture_settings).generate(
                close,
                generated_at=close + timedelta(seconds=5),
                mode=BTCReportMode.REPLAY,
                revision="offline-fixture-before-hourly-v2",
            )

            backfill_available = close + timedelta(minutes=2)
            hourly = fixture_candles("1h", 240, close, backfill_available)
            fixture_store.journal_rest_candles(
                source="OFFLINE_FIXTURE_NOT_LIVE",
                symbol="BTCUSD",
                resolution="1h",
                request_start=hourly[0].open_time,
                request_end=close,
                response_available_at=backfill_available,
                candles=hourly,
            )
            fixture_store.record_source_status(
                "delta_btc_hourly:BTCUSD",
                "AVAILABLE",
                "offline fixture hourly history complete",
                occurred_at=backfill_available,
            )
            next_close = close + timedelta(minutes=5)
            next_5m = fixture_candles("5m", 1, next_close, next_close + timedelta(seconds=2))
            fixture_store.journal_rest_candles(
                source="OFFLINE_FIXTURE_NOT_LIVE",
                symbol="BTCUSD",
                resolution="5m",
                request_start=close,
                request_end=next_close,
                response_available_at=next_close + timedelta(seconds=2),
                candles=next_5m,
            )
            seed_current_delta_core(next_close)
            after = BTCReportService(fixture_store, fixture_settings).generate(
                next_close,
                generated_at=next_close + timedelta(seconds=5),
                mode=BTCReportMode.REPLAY,
                revision="offline-fixture-after-hourly-v2",
            )
            if args.telegram_preview:
                if hasattr(sys.stdout, "reconfigure"):
                    sys.stdout.reconfigure(encoding="utf-8")
                for label, report, previous in (
                    ("DEGRADED", before, None),
                    ("HEALTHY", after, before),
                ):
                    rendered = render_telegram_report(
                        report,
                        previous,
                        maximum_text_length=settings.telegram_report_max_message_length,
                    )
                    print(f"=== {label} TELEGRAM RICH JSON ===")
                    print(rendered.primary[0].content)
                    for index, part in enumerate(rendered.fallback, 1):
                        print(
                            f"\n=== {label} TELEGRAM HTML FALLBACK "
                            f"{index}/{len(rendered.fallback)} ==="
                        )
                        print(part.content)
                return
            print("=== OFFLINE FIXTURE BEFORE HOURLY BACKFILL ===")
            print(before.rendered_text)
            print("\n=== OFFLINE FIXTURE AFTER HOURLY BACKFILL ===")
            print(after.rendered_text)
        return
    store = Store(settings.database_path)
    now = datetime.now(UTC)
    close = (
        _aware(datetime.fromisoformat(args.scheduled_close), "scheduled_close")
        if args.scheduled_close
        else aligned_report_slot(now, grace_seconds=settings.btc_report_grace_seconds)
    )
    if args.collect_public_delta:
        if not settings.live_ingestion_enabled:
            raise SystemExit("LIVE_INGESTION_ENABLED must be true for public Delta collection")
        await _collect_delta_inputs(store, settings, close)
    if args.preview or args.scheduled_close or args.mode != BTCReportMode.REPLAY.value:
        report = BTCReportService(store, settings).generate(
            close,
            generated_at=max(now, close + timedelta(seconds=settings.btc_report_grace_seconds)),
            mode=BTCReportMode(args.mode),
        )
        if args.preview:
            print(report.rendered_text)
        if args.once and not args.preview:
            await TelegramReportWorker(store, settings).run_once(
                owner=f"btc-report-{uuid.uuid4().hex}"
            )
        return
    scheduler = BTCReportScheduler(store, settings)
    owner = f"btc-report-{uuid.uuid4().hex}"
    if args.once:
        await scheduler.run_once(owner=owner, now=now)
    else:
        enabled_context = any(
            (
                settings.binance_context_enabled,
                settings.binance_futures_context_enabled,
                settings.coinbase_context_enabled,
                settings.alternative_me_context_enabled,
                settings.marketaux_context_enabled,
                settings.fred_context_enabled,
                settings.coinglass_enabled,
            )
        )
        if enabled_context:
            from marketintel.btc_context import BTCContextCollector

            await asyncio.gather(
                scheduler.run_forever(owner=owner),
                BTCContextCollector(store, settings).run_forever(),
            )
        else:
            await scheduler.run_forever(owner=owner)


if __name__ == "__main__":
    asyncio.run(main())
