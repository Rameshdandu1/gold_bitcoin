"""Typed phone-readable Telegram rendering for immutable BTC reports.

The renderer consumes report fields directly.  It never parses the legacy
semicolon-delimited ``rendered_text`` contract and performs no network I/O.
"""

from __future__ import annotations

import html
import ipaddress
import json
import re
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from marketintel.btc_reports import BTCFiveMinuteReport, ReportContextItem
    from marketintel.btc_ten_minute_reports import BTCTenMinuteReport


IST = timezone(timedelta(hours=5, minutes=30), name="IST")
TELEGRAM_DELIVERY_FORMAT_VERSION = "btc-telegram-readable-v1"
_TAG_PATTERN = re.compile(r"<[^>]+>")


class TelegramPayloadType(StrEnum):
    PLAIN_TEXT_V1 = "PLAIN_TEXT_V1"
    HTML_V1 = "HTML_V1"
    RICH_BLOCKS_V1 = "RICH_BLOCKS_V1"


class TelegramDeliveryPayload(BaseModel):
    """Exact immutable content selected for one Telegram delivery attempt."""

    model_config = ConfigDict(frozen=True)

    format_version: str = Field(min_length=1, max_length=80)
    payload_type: TelegramPayloadType
    content: str = Field(min_length=1)


class TelegramRenderedReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    primary: tuple[TelegramDeliveryPayload, ...]
    fallback: tuple[TelegramDeliveryPayload, ...] = ()


def telegram_html_text_length(value: str) -> int:
    """Telegram's sendMessage limit applies after HTML entity parsing."""
    return len(html.unescape(_TAG_PATTERN.sub("", value)))


def _decimal(value: str | None) -> Decimal | None:
    if value is None:
        return None
    try:
        parsed = Decimal(value)
    except (InvalidOperation, TypeError, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _signed(value: str | None, *, places: int, suffix: str = "") -> str:
    parsed = _decimal(value)
    if parsed is None:
        return "Unavailable"
    sign = "+" if parsed > 0 else "−" if parsed < 0 else ""
    return f"{sign}{abs(parsed):,.{places}f}{suffix}"


def _number(
    value: str | None,
    *,
    places: int = 2,
    prefix: str = "",
    suffix: str = "",
    trim: bool = False,
) -> str:
    parsed = _decimal(value)
    if parsed is None:
        return "Unavailable"
    rendered = f"{parsed:,.{places}f}"
    if trim and "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return f"{prefix}{rendered}{suffix}"


def _contracts(value: str | None) -> str:
    return _number(value, places=4, suffix=" contracts", trim=True)


def _money(value: str | None, currency: str = "USD") -> str:
    prefix = "$" if currency == "USD" else ""
    suffix = "" if currency == "USD" else f" {currency}"
    return _number(value, places=2, prefix=prefix, suffix=suffix)


def _funding_fraction(value: str | None) -> str:
    parsed = _decimal(value)
    if parsed is None:
        return "Unavailable"
    return _signed(str(parsed * Decimal("100")), places=6, suffix="%")


def _duration(value: str | None) -> str:
    parsed = _decimal(value)
    if parsed is None or parsed < 0:
        return "Unavailable"
    total = int(parsed)
    minutes, seconds = divmod(total, 60)
    if minutes:
        return f"{minutes}m {seconds}s"
    return f"{seconds}s"


def _long_ist(value: datetime) -> str:
    local = value.astimezone(IST)
    clock = local.strftime("%I:%M %p").lstrip("0")
    return f"{local.day} {local.strftime('%B %Y')}, {clock} IST"


def _short_ist(value: datetime | None) -> str:
    if value is None:
        return "Unavailable"
    local = value.astimezone(IST)
    return f"{local.strftime('%d %b %Y')} {local.strftime('%I:%M %p').lstrip('0')} IST"


def _age(as_of: datetime, received_at: datetime | None) -> str:
    if received_at is None:
        return "receipt time unavailable"
    seconds = max(int((as_of.astimezone(UTC) - received_at.astimezone(UTC)).total_seconds()), 0)
    if seconds < 60:
        return f"{seconds}s old"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {seconds}s old"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m old"


def _public_https_url(value: str) -> str | None:
    try:
        parsed = urlparse(value)
    except ValueError:
        return None
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return None
    host = parsed.hostname.rstrip(".").lower()
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return None
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return value
    return value if address.is_global else None


def _bold(text: str) -> dict[str, Any]:
    return {"type": "bold", "text": text}


def _url(text: str, url: str) -> dict[str, Any]:
    return {"type": "url", "text": text, "url": url}


def _paragraph(text: Any) -> dict[str, Any]:
    return {"type": "paragraph", "text": text}


def _heading(text: str, size: int = 3) -> dict[str, Any]:
    return {"type": "heading", "text": text, "size": size}


def _table(caption: str, headers: tuple[str, ...], rows: list[tuple[str, ...]]) -> dict[str, Any]:
    cells: list[list[dict[str, Any]]] = [
        [
            {
                "text": label,
                "is_header": True,
                "align": "right" if index else "left",
                "valign": "middle",
            }
            for index, label in enumerate(headers)
        ]
    ]
    for row in rows:
        cells.append(
            [
                {
                    "text": value,
                    "align": "right" if index else "left",
                    "valign": "top",
                }
                for index, value in enumerate(row)
            ]
        )
    return {
        "type": "table",
        "cells": cells,
        "is_bordered": True,
        "is_striped": True,
        "is_compact": True,
        "caption": caption,
    }


def _human_source(value: str) -> str:
    return {
        "alternative_me": "Alternative.me",
        "binance": "Binance",
        "coinglass": "CoinGlass",
        "coinbase": "Coinbase",
        "fred": "FRED",
        "marketaux": "Marketaux",
    }.get(value, value.replace("_", " ").title())


def _available(report: BTCFiveMinuteReport, source: str) -> bool:
    return report.optional_coverage.get(source) == "AVAILABLE"


def _news_items(
    report: BTCFiveMinuteReport, *, limit: int | None = 4
) -> list[tuple[ReportContextItem, dict[str, str]]]:
    output: list[tuple[ReportContextItem, dict[str, str]]] = []
    for item in report.context_items:
        if item.source != "marketaux_news":
            continue
        try:
            value = json.loads(item.value)
        except (TypeError, ValueError):
            continue
        if not isinstance(value, dict):
            continue
        title = str(value.get("title", "")).strip()
        if not title:
            continue
        output.append(
            (
                item,
                {
                    "title": title[:220],
                    "url": _public_https_url(str(value.get("url", ""))) or "",
                    "source": str(value.get("source", "Marketaux"))[:80],
                },
            )
        )
    return output[:limit]


def _posture_reason(report: BTCFiveMinuteReport) -> str:
    reason = report.agreement.strip()
    if not reason:
        return "No complete deterministic posture reason is available."
    return reason


def _reassessment_trigger(report: BTCFiveMinuteReport) -> str:
    low = report.levels.get("swing_low_20")
    high = report.levels.get("swing_high_20")
    if low is None or high is None:
        return "Reassess after the next complete five-minute close with restored required evidence."
    return (
        f"Reassess after a completed 5m close below {_money(low)} or above {_money(high)}, "
        "with complete corroborating flow; an intrabar touch alone does not qualify."
    )


def _comparison_rows(
    report: BTCFiveMinuteReport, previous: BTCFiveMinuteReport
) -> list[tuple[str, str, str]]:
    specifications = (
        ("Delta India BTCUSD close", "close", lambda value: _money(value)),
        ("Delta 5m net taker flow", "delta_net_taker_contracts_5m", _contracts),
        (
            "Binance spot 5m net taker flow",
            "binance_spot_net_flow_5m",
            lambda value: _number(value, places=2, suffix=" USDT"),
        ),
        (
            "Binance spot 5m taker ratio",
            "binance_spot_taker_ratio_5m",
            lambda value: _number(value, places=4, trim=True),
        ),
        (
            "Delta 5m RVOL (20)",
            "relative_volume_20",
            lambda value: _number(value, places=3, trim=True),
        ),
        ("Binance USD-M open interest", "binance_open_interest", _contracts),
        ("Delta 5m RSI (14)", "rsi_14", lambda value: _number(value, places=2)),
        (
            "Delta 5m MACD (12,26,9) histogram",
            "macd_12_26_9_histogram",
            lambda value: _number(value, places=4, trim=True),
        ),
    )
    rows: list[tuple[str, str, str]] = []
    for label, key, formatter in specifications:
        current_value = report.indicators.get(key)
        previous_value = previous.indicators.get(key)
        if current_value is None and previous_value is None:
            continue
        rows.append((label, formatter(previous_value), formatter(current_value)))
    return rows


def _rich_blocks(
    report: BTCFiveMinuteReport, previous: BTCFiveMinuteReport | None
) -> list[dict[str, Any]]:
    indicators = report.indicators
    blocks: list[dict[str, Any]] = [
        _heading(f"BTC assessment — {_long_ist(report.scheduled_close_utc)}", 1)
    ]
    assessment_rows = [
        (
            "Prior 4–24h bias",
            previous.slow_bias if previous is not None else "Prior assessment unavailable",
        ),
        ("4–24h bias", report.slow_bias),
        ("1–4h context", report.medium_bias),
        ("5m bias", report.short_bias),
    ]
    blocks.append(_table("Assessment horizons", ("Horizon", "Reading"), assessment_rows))
    blocks.append(_paragraph([_bold(f"Posture: {report.posture}. "), _posture_reason(report)]))
    blocks.append(_paragraph([_bold("Core data quality: "), report.source_quality]))
    for key, label in (("1h", "1–4h context"), ("4h", "4–24h assessment")):
        coverage = report.horizon_coverage.get(key)
        if coverage is not None and coverage.state != "FRESH":
            blocks.append(_paragraph(f"{label} unavailable: {coverage.reason}"))

    blocks.append(_heading("Latest market data"))
    price_rows = [
        ("Delta India BTCUSD close · 5m · USD/BTC", _money(indicators.get("close"))),
        ("Price change · 1h", _signed(indicators.get("return_1h_percent"), places=3, suffix="%")),
        ("Price change · 4h", _signed(indicators.get("return_4h_percent"), places=3, suffix="%")),
        ("Price change · 24h", _signed(indicators.get("return_24h_percent"), places=3, suffix="%")),
        (
            "Delta India BTCUSD range · rolling 24h",
            f"{_money(indicators.get('low_24h'))}–{_money(indicators.get('high_24h'))}",
        ),
        ("Delta 5m EMA (20)", _money(indicators.get("ema_20"))),
        ("Delta 5m EMA (50)", _money(indicators.get("ema_50"))),
        ("Delta 5m RSI (14)", _number(indicators.get("rsi_14"), places=2)),
        (
            "Delta 5m MACD (12,26,9) histogram",
            _number(indicators.get("macd_12_26_9_histogram"), places=4, trim=True),
        ),
        ("Delta 4h ATR (14)", _money(indicators.get("atr_4h_14"))),
    ]
    if _available(report, "binance") and indicators.get("binance_spot_close") is not None:
        price_rows.append(
            (
                "Binance BTCUSDT spot close · 5m · USDT/BTC",
                _money(indicators.get("binance_spot_close"), "USDT"),
            )
        )
    if _available(report, "coinbase") and indicators.get("coinbase_spot_close") is not None:
        price_rows.append(
            (
                "Coinbase BTC-USD spot close · 5m · USD/BTC",
                _money(indicators.get("coinbase_spot_close")),
            )
        )
    blocks.append(_table("Prices and returns", ("Indicator", "Reading"), price_rows))

    buy = _decimal(indicators.get("delta_buy_contracts_5m"))
    sell = _decimal(indicators.get("delta_sell_contracts_5m"))
    net = _decimal(indicators.get("delta_net_taker_contracts_5m"))
    flow_rows = [
        ("Delta executed volume · 5m", _contracts(indicators.get("delta_volume_contracts_5m"))),
        ("Delta buyer-initiated · 5m", _contracts(indicators.get("delta_buy_contracts_5m"))),
        ("Delta seller-initiated · 5m", _contracts(indicators.get("delta_sell_contracts_5m"))),
        ("Delta net taker flow · 5m", _contracts(indicators.get("delta_net_taker_contracts_5m"))),
        (
            "Delta last 500 trades · net / elapsed",
            f"{_contracts(indicators.get('delta_last_500_contracts'))} / "
            f"{_duration(indicators.get('delta_last_500_elapsed_seconds'))}",
        ),
        (
            "Delta last 5,000 trades · net / elapsed",
            f"{_contracts(indicators.get('delta_last_5000_contracts'))} / "
            f"{_duration(indicators.get('delta_last_5000_elapsed_seconds'))}",
        ),
        ("Delta 5m RVOL (20)", _number(indicators.get("relative_volume_20"), places=3, trim=True)),
    ]
    if _available(report, "binance"):
        if indicators.get("binance_spot_net_flow_5m") is not None:
            flow_rows.append(
                (
                    "Binance spot fixed-window net taker flow · 5m",
                    _number(indicators.get("binance_spot_net_flow_5m"), places=2, suffix=" USDT"),
                )
            )
        if indicators.get("binance_futures_net_flow_5m") is not None:
            flow_rows.append(
                (
                    "Binance USD-M fixed-window net taker flow · 5m",
                    _number(
                        indicators.get("binance_futures_net_flow_5m"), places=2, suffix=" USDT"
                    ),
                )
            )
    blocks.append(_table("Volume and flow", ("Indicator", "Reading"), flow_rows))

    derivative_rows: list[tuple[str, str]] = []
    if _available(report, "binance"):
        funding_interval_value = indicators.get("binance_funding_interval_hours")
        funding_interval = (
            f" per {_number(funding_interval_value, places=0, trim=True)}h interval"
            if funding_interval_value is not None
            else "; interval unavailable"
        )
        derivative_rows.extend(
            [
                (
                    "Binance USD-M open interest",
                    _contracts(indicators.get("binance_open_interest")),
                ),
                (
                    "Binance settled funding",
                    f"{_funding_fraction(indicators.get('binance_funding_settled'))}"
                    f"{funding_interval}",
                ),
                (
                    "Binance funding estimate",
                    f"{_funding_fraction(indicators.get('binance_funding_estimate'))}"
                    f"{funding_interval}",
                ),
            ]
        )
    if _available(report, "coinglass"):
        derivative_rows.extend(
            [
                (
                    "CoinGlass aggregate open interest",
                    _money(indicators.get("aggregate_open_interest_usd")),
                ),
                (
                    "CoinGlass OI-weighted funding · interval close",
                    _signed(indicators.get("oi_weighted_funding"), places=6, suffix="%"),
                ),
                ("Liquidations and long share", "Unavailable — no entitled stored observation"),
            ]
        )
    if _available(report, "alternative_me"):
        derivative_rows.append(
            ("Alternative.me Fear & Greed", indicators.get("fear_and_greed") or "Unavailable")
        )
    if derivative_rows:
        blocks.append(
            _table("Derivatives and sentiment", ("Indicator", "Reading"), derivative_rows)
        )

    previous_label = (
        _long_ist(previous.scheduled_close_utc) if previous is not None else "prior slot"
    )
    blocks.append(_heading(f"Changes since {previous_label}"))
    if previous is None:
        blocks.append(
            _paragraph(
                "The immediately preceding scheduled assessment is unavailable; "
                "like-for-like changes cannot be calculated."
            )
        )
    else:
        rows = _comparison_rows(report, previous)
        if rows:
            blocks.append(
                _table(
                    "Like-for-like scheduled snapshots", ("Indicator", "Previous", "Current"), rows
                )
            )
        else:
            blocks.append(
                _paragraph(
                    "No comparable typed readings are available for both scheduled snapshots."
                )
            )

    blocks.append(_heading("Market interpretation"))
    interpretation: list[tuple[str, str]] = []
    if buy is not None and sell is not None and net is not None:
        if net < 0:
            flow = (
                f"Sellers initiated {_contracts(str(sell))}; buyers initiated "
                f"{_contracts(str(buy))}; {_contracts(str(abs(net)))} net sold."
            )
        elif net > 0:
            flow = (
                f"Buyers initiated {_contracts(str(buy))}; sellers initiated "
                f"{_contracts(str(sell))}; {_contracts(str(net))} net bought."
            )
        else:
            flow = (
                f"Buyers and sellers each initiated {_contracts(str(buy))}; "
                "net taker flow was zero."
            )
        interpretation.append(("Executed order flow. ", flow))
    close_value = _decimal(indicators.get("close"))
    ema20 = _decimal(indicators.get("ema_20"))
    ema50 = _decimal(indicators.get("ema_50"))
    if close_value is not None and ema20 is not None and ema50 is not None:
        if close_value < ema20 and close_value < ema50:
            relation = "The 5m close was below both the 20-period and 50-period five-minute EMAs."
        elif close_value > ema20 and close_value > ema50:
            relation = "The 5m close was above both the 20-period and 50-period five-minute EMAs."
        else:
            relation = "The 5m close was between the 20-period and 50-period five-minute EMAs."
        interpretation.append(("Five-minute trend position. ", relation))
    interpretation.append(
        (
            "Timeframe context. ",
            f"The 1–4h context is {report.medium_bias}; the 4–24h assessment is "
            f"{report.slow_bias}. "
            "Five-minute evidence alone does not establish a four-hour reversal.",
        )
    )
    interpretation.append(("Deterministic posture. ", _posture_reason(report)))
    blocks.append(
        {
            "type": "list",
            "items": [
                {
                    "blocks": [_paragraph([_bold(label), detail])],
                    "value": index,
                    "type": "1",
                }
                for index, (label, detail) in enumerate(interpretation, 1)
            ],
        }
    )

    blocks.append(_heading("Key monitoring levels"))
    level_rows = [
        (
            _money(report.levels.get("swing_high_20")),
            "20-bar swing high · Delta 5m closes · 100-minute window",
        ),
        (
            _money(report.levels.get("swing_low_20")),
            "20-bar swing low · Delta 5m closes · 100-minute window",
        ),
        (_money(indicators.get("ema_20")), "EMA (20) · Delta 5m close series"),
        (_money(indicators.get("ema_50")), "EMA (50) · Delta 5m close series"),
        (_money(indicators.get("bollinger_upper_20_2")), "Upper Bollinger band (20,2) · Delta 5m"),
        (_money(indicators.get("bollinger_lower_20_2")), "Lower Bollinger band (20,2) · Delta 5m"),
        (_money(report.levels.get("session_high")), "UTC session high · observed Delta 5m candles"),
        (_money(report.levels.get("session_low")), "UTC session low · observed Delta 5m candles"),
        (
            _money(indicators.get("high_24h")),
            "Rolling 24h high · observed Delta 5m candles; not asserted resistance",
        ),
        (
            _money(indicators.get("low_24h")),
            "Rolling 24h low · observed Delta 5m candles; not asserted support",
        ),
    ]
    blocks.append(_table("Observed levels", ("BTC price", "Significance"), level_rows))

    blocks.append(_heading("Institutional, macro and news conditions"))
    conditions: list[dict[str, Any]] = []
    if _available(report, "binance"):
        conditions.append(
            _paragraph(
                "Binance derivatives context is shown only from stored observations that were "
                "fresh at publication. Funding and open interest are cross-venue context, not "
                "Delta account data."
            )
        )
    else:
        conditions.append(
            _paragraph(
                "Cross-venue derivatives coverage is unavailable; the consolidated source "
                "coverage section records the exact provider state."
            )
        )
    if _available(report, "coinglass"):
        conditions.append(
            _paragraph(
                "CoinGlass aggregate observations are cross-exchange and do not prove Delta "
                "India coverage. No liquidation map is inferred."
            )
        )
    news = _news_items(report)
    if news:
        for item, story in news:
            label: Any = story["title"]
            if story["url"]:
                label = _url(story["title"], story["url"])
            conditions.append(
                _paragraph(
                    [
                        label,
                        f" — {story['source']}; released {_short_ist(item.effective_at_utc)}; "
                        f"last verified {_short_ist(item.received_at_utc)}.",
                    ]
                )
            )
    else:
        state = report.optional_coverage.get("marketaux", "NO_ELIGIBLE_OBSERVATION")
        conditions.append(
            _paragraph(
                f"News coverage unavailable: {state}; no claim is made that nothing happened."
            )
        )
    macro = [item for item in report.context_items if item.source == "fred_series_observations"]
    if macro:
        for item in macro[:4]:
            source_url = _public_https_url(item.source_url)
            source_label: Any = _url(item.instrument, source_url) if source_url else item.instrument
            conditions.append(
                _paragraph(
                    [
                        source_label,
                        f": {item.value} {item.unit}; released "
                        f"{_short_ist(item.effective_at_utc)}; "
                        f"last verified {_short_ist(item.received_at_utc)}.",
                    ]
                )
            )
    else:
        conditions.append(
            _paragraph(
                "Macro coverage unavailable: "
                f"{report.optional_coverage.get('fred', 'NO_ELIGIBLE_OBSERVATION')}."
            )
        )
    blocks.extend(conditions)

    blocks.append(_heading("Conclusion and suggested posture"))
    blocks.append(_paragraph([_bold(f"{report.posture}. "), _posture_reason(report)]))
    blocks.append(
        _paragraph([_bold("Observable reassessment trigger. "), _reassessment_trigger(report)])
    )
    detail_blocks: list[dict[str, Any]] = []
    for key, coverage in report.horizon_coverage.items():
        detail_blocks.append(
            _paragraph(
                f"{key}: {coverage.actual_count}/{coverage.required_count}; {coverage.state}; "
                f"latest close {_short_ist(coverage.latest_eligible_close_utc)}."
            )
        )
    for source, state in sorted(report.optional_coverage.items()):
        detail_blocks.append(_paragraph(f"{_human_source(source)}: {state}"))
    for source in report.source_provenance[:8]:
        detail_blocks.append(
            _paragraph(
                f"{source.source}: {source.freshness}; "
                f"{_age(report.publication_cutoff_utc, source.received_at_utc)}; "
                f"{source.coverage[:180]}"
            )
        )
    horizon_markers = ("1h unavailable", "4h unavailable", "1–4h", "4–24h")
    for failure in report.required_failures:
        if not any(marker in failure for marker in horizon_markers):
            detail_blocks.append(_paragraph(f"Required evidence: {failure[:240]}"))
    for advisory in report.advisories[:2]:
        detail_blocks.append(_paragraph(f"Advisory: {advisory[:240]}"))
    blocks.append(
        {
            "type": "details",
            "summary": "Source coverage and feed ages",
            "blocks": detail_blocks,
            "is_open": False,
        }
    )
    blocks.append(
        {
            "type": "footer",
            "text": (
                "Deterministic market observation only · no probability · no order · "
                "automatic trading absent"
            ),
        }
    )
    return blocks


def _rich_text_html(value: Any) -> str:
    if isinstance(value, str):
        return html.escape(value, quote=True)
    if isinstance(value, list):
        return "".join(_rich_text_html(item) for item in value)
    if not isinstance(value, dict):
        return html.escape(str(value), quote=True)
    kind = value.get("type")
    text = _rich_text_html(value.get("text", ""))
    if kind == "bold":
        return f"<b>{text}</b>"
    if kind == "url":
        public = _public_https_url(str(value.get("url", "")))
        return f'<a href="{html.escape(public, quote=True)}">{text}</a>' if public else text
    return text


def _block_html_units(block: dict[str, Any]) -> list[str]:
    kind = block["type"]
    if kind == "heading":
        return [f"<b>{_rich_text_html(block['text'])}</b>"]
    if kind in {"paragraph", "footer"}:
        return [_rich_text_html(block["text"])]
    if kind == "table":
        headers = block["cells"][0]
        units: list[str] = []
        caption = _rich_text_html(block.get("caption", "Data"))
        for row in block["cells"][1:]:
            if len(row) == 2:
                rendered = (
                    f"<b>{caption}</b>\n"
                    f"<b>{_rich_text_html(headers[0]['text'])}</b>: "
                    f"{_rich_text_html(row[0]['text'])}\n"
                    f"<b>{_rich_text_html(headers[1]['text'])}</b>: "
                    f"{_rich_text_html(row[1]['text'])}"
                )
            else:
                rendered = (
                    f"<b>{caption}</b>\n"
                    f"<b>{_rich_text_html(headers[0]['text'])}</b>: "
                    f"{_rich_text_html(row[0]['text'])}\n"
                    f"<b>{_rich_text_html(headers[1]['text'])}</b>: "
                    f"{_rich_text_html(row[1]['text'])}\n"
                    f"<b>{_rich_text_html(headers[2]['text'])}</b>: "
                    f"{_rich_text_html(row[2]['text'])}"
                )
            units.append(rendered)
        return units or [f"<b>{_rich_text_html(block.get('caption', 'Data'))}</b>\nUnavailable"]
    if kind == "list":
        units = []
        for index, item in enumerate(block["items"], 1):
            content = "\n".join(
                unit for nested in item["blocks"] for unit in _block_html_units(nested)
            )
            units.append(f"<b>{index}.</b> {content}")
        return units
    if kind == "details":
        nested = [
            unit for nested_block in block["blocks"] for unit in _block_html_units(nested_block)
        ]
        if nested:
            nested[0] = f"<b>{_rich_text_html(block['summary'])}</b>\n{nested[0]}"
        return nested
    return []


def _safe_truncated_unit(unit: str, maximum_visible: int) -> str:
    if telegram_html_text_length(unit) <= maximum_visible:
        return unit
    plain = html.unescape(_TAG_PATTERN.sub("", unit))
    notice = "… [trimmed; complete report remains in dashboard]"
    keep = max(maximum_visible - len(notice), 1)
    return html.escape(plain[:keep].rstrip() + notice, quote=True)


def _split_html_blocks(blocks: list[dict[str, Any]], maximum_length: int) -> tuple[str, ...]:
    if maximum_length < 256:
        raise ValueError("maximum_length is too small for a readable report")
    units = [unit for block in blocks for unit in _block_html_units(block)]
    reserve = len("BTC assessment · part 9999/9999\n")
    payload_limit = maximum_length - reserve
    bounded = [_safe_truncated_unit(unit, payload_limit) for unit in units]
    parts: list[str] = []
    current = ""
    for unit in bounded:
        candidate = unit if not current else current + "\n\n" + unit
        if telegram_html_text_length(candidate) <= payload_limit:
            current = candidate
        else:
            if current:
                parts.append(current)
            current = unit
    if current:
        parts.append(current)
    if len(parts) == 1:
        return (parts[0],)
    total = len(parts)
    numbered = tuple(
        f"<b>BTC assessment · part {index}/{total}</b>\n{part}"
        for index, part in enumerate(parts, 1)
    )
    if any(telegram_html_text_length(part) > maximum_length for part in numbered):
        raise ValueError("Part numbering exceeds the Telegram post-parse text bound")
    return numbered


def render_telegram_report(
    report: BTCFiveMinuteReport,
    previous: BTCFiveMinuteReport | None,
    *,
    maximum_text_length: int = 3900,
) -> TelegramRenderedReport:
    """Render one native rich report plus deterministic HTML compatibility parts."""
    if previous is not None and (
        previous.scheduled_close_utc != report.scheduled_close_utc - timedelta(minutes=5)
    ):
        previous = None
    blocks = _rich_blocks(report, previous)
    rich_content = json.dumps(
        {"blocks": blocks, "skip_entity_detection": True},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    primary = (
        TelegramDeliveryPayload(
            format_version=TELEGRAM_DELIVERY_FORMAT_VERSION,
            payload_type=TelegramPayloadType.RICH_BLOCKS_V1,
            content=rich_content,
        ),
    )
    fallback = tuple(
        TelegramDeliveryPayload(
            format_version=TELEGRAM_DELIVERY_FORMAT_VERSION,
            payload_type=TelegramPayloadType.HTML_V1,
            content=part,
        )
        for part in _split_html_blocks(blocks, maximum_text_length)
    )
    return TelegramRenderedReport(primary=primary, fallback=fallback)


def render_ten_minute_telegram(
    assessment: BTCTenMinuteReport,
    current: BTCFiveMinuteReport,
    baseline: BTCFiveMinuteReport | None,
    intermediate: BTCFiveMinuteReport | None,
) -> TelegramDeliveryPayload:
    """One native rich message for the scheduled original and its exact ten-minute baseline."""
    prior = assessment.previous_published_slow_bias or "unavailable"
    blocks = [
        _heading(f"BTC assessment — {_long_ist(assessment.scheduled_close_utc)}", 1),
        _paragraph(_bold(f"Previous {prior} → Current {assessment.slow_bias}")),
        _paragraph("Forecast confidence: uncalibrated"),
    ]
    posture = assessment.posture.replace("_", " ")
    assessment_lines = (
        f"4–24-hour bias: {assessment.slow_bias}",
        f"1–4-hour bias: {assessment.medium_bias}",
        f"Posture: {posture}",
    )
    blocks.extend(_paragraph("• " + line) for line in assessment_lines)

    data = current.indicators
    readings = [
        ("Delta BTCUSD close", _money(data.get("close"))),
        (
            "Delta 1h / 4h / 24h change",
            " / ".join(
                _signed(data.get(f"return_{window}_percent"), places=2, suffix="%")
                for window in ("1h", "4h", "24h")
            ),
        ),
        ("Delta 24h high / low", f"{_money(data.get('high_24h'))} / {_money(data.get('low_24h'))}"),
        ("Delta 4h ATR", _money(data.get("atr_4h_14"))),
        ("Delta 5m relative volume", _number(data.get("relative_volume_20"), suffix="×")),
        ("Delta 5m net taker flow", _contracts(data.get("delta_net_taker_contracts_5m"))),
    ]
    for window in (500, 5000):
        net = _contracts(data.get(f"delta_last_{window}_contracts"))
        elapsed = _duration(data.get(f"delta_last_{window}_elapsed_seconds"))
        readings.append((f"Delta last {window:,} trades · net flow", f"{net} over {elapsed}"))

    ticker_labels = {
        "rolling_24h_last_price": "spot price",
        "rolling_24h_change_percent": "24h change",
        "rolling_24h_quote_volume": "24h spot volume",
        "rolling_24h_high": "24h high",
        "rolling_24h_low": "24h low",
    }
    macro_rows = []
    coverage: dict[str, set[str]] = {}
    for row in assessment.source_coverage:
        coverage.setdefault(row.provider, set()).add(row.evidence_state.lower().replace("_", " "))
        if row.provider in {"Delta Exchange India", "Marketaux"} or row.value is None:
            continue
        if row.evidence_state not in {"FRESH", "CARRIED_FORWARD"}:
            continue
        metric = ticker_labels.get(row.metric, row.metric.replace("_", " "))
        label = f"{row.provider} {row.instrument} · {metric}"
        if row.effective_at_utc:
            label += f" · {_short_ist(row.effective_at_utc)}"
        if row.unit in {"USD per BTC", "USD/BTC", "USD"}:
            value = _money(row.value)
        elif row.unit in {"USDT per BTC", "USDT"}:
            value = _money(row.value, "USDT")
        elif row.unit in {"percent", "%"}:
            value = _signed(row.value, places=4, suffix="%")
        else:
            value = f"{row.value} {row.unit}"
        target = macro_rows if row.provider == "FRED" else readings
        target.append((label, value))

    blocks.extend(
        [
            _heading("Latest market data"),
            _table("Market snapshot", ("Indicator", "Latest available"), readings),
        ]
    )
    blocks.append(_heading("Changes in the last 10 minutes"))
    if baseline is None:
        blocks.append(_paragraph("Previous ten-minute baseline unavailable."))
    else:
        rows = [
            ("4–24-hour bias", baseline.slow_bias, current.slow_bias),
            ("1–4-hour bias", baseline.medium_bias, current.medium_bias),
            ("5-minute bias", baseline.short_bias, current.short_bias),
            *_comparison_rows(current, baseline),
        ]
        blocks.append(
            _table(
                "Since " + _short_ist(baseline.scheduled_close_utc),
                ("Indicator", "Previous", "Current"),
                rows,
            )
        )
        old_close = _decimal(baseline.indicators.get("close"))
        new_close = _decimal(current.indicators.get("close"))
        if new_close is not None and old_close is not None:
            move = _signed(str(new_close - old_close), places=2, suffix=" USD/BTC")
            blocks.append(_paragraph(f"Delta price change: {move}."))
        if intermediate:
            blocks.append(_paragraph(f"Halfway through the interval: {intermediate.short_bias}."))
        else:
            blocks.append(_paragraph("Intermediate five-minute observation unavailable."))

    blocks.append(_heading("Market interpretation"))
    # Distinguish newly available readings from a comparable change in direction.
    # The immutable audit retains the rule engine's original classification.
    if assessment.events:
        for event in assessment.events:
            if (
                baseline is not None
                and event.event_type == "STRUCTURE_RULE_TRANSITION"
                and {"4h": baseline.slow_bias, "1h": baseline.medium_bias}.get(event.timeframe)
                == "UNAVAILABLE"
            ):
                blocks.append(
                    _paragraph(
                        f"The {event.timeframe} reading is available again: {event.direction}. "
                        "The previous reading was unavailable."
                    )
                )
            else:
                blocks.append(_paragraph(event.detail))
    else:
        blocks.append(_paragraph(assessment.what_changed))
    if baseline and baseline.slow_bias != "UNAVAILABLE" and assessment.events:
        blocks.append(_paragraph(assessment.broader_bias_answer))
    if assessment.narration.interpretation:
        blocks.append(_paragraph(assessment.narration.interpretation))

    blocks.append(_heading("Key monitoring levels"))
    levels = [
        (label, _money(current.levels.get(key)))
        for key, label in (
            ("session_open", "Session open"),
            ("session_high", "Session high"),
            ("session_low", "Session low"),
            ("swing_high_20", "20-bar swing high"),
            ("swing_low_20", "20-bar swing low"),
        )
    ]
    blocks.append(_table("Delta BTCUSD", ("Level", "Price"), levels))
    blocks.append(_paragraph(_reassessment_trigger(current)))
    blocks.append(_heading("Macro, ETF flows and news"))
    if macro_rows:
        blocks.append(_table("Macro observations", ("Series", "Reading"), macro_rows))
    else:
        blocks.append(_paragraph("Macro readings unavailable."))
    blocks.append(_paragraph("Verified ETF flows unavailable."))
    news = _news_items(current, limit=None)
    for item, story in news:
        title = _url(story["title"], story["url"]) if story["url"] else story["title"]
        blocks.append(
            _paragraph([title, f" — {story['source']}, {_short_ist(item.effective_at_utc)}"])
        )
    if not news:
        blocks.append(_paragraph("Verified news unavailable for this report."))

    details = [
        _paragraph(f"{provider}: {', '.join(sorted(states))}.")
        for provider, states in sorted(coverage.items())
    ]
    details.extend(_paragraph(note) for note in assessment.limitations)
    if details:
        blocks.append(
            {
                "type": "details",
                "summary": "Sources and limitations",
                "blocks": details,
            }
        )
    return TelegramDeliveryPayload(
        format_version="btc-10m-rich-v1",
        payload_type=TelegramPayloadType.RICH_BLOCKS_V1,
        content=json.dumps(
            {"blocks": blocks, "skip_entity_detection": True},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ),
    )
