"""Optional public BTC context adapters with point-in-time provenance.

All adapters are disabled by default.  They use public market-data endpoints or
explicit read-only provider keys; this module contains no account or order API.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

from marketintel.btc_reports import binance_net_taker_quote_flow
from marketintel.coinglass import CoinGlassError, CoinGlassV4
from marketintel.config import Settings

if TYPE_CHECKING:
    from marketintel.storage import Store


class BTCContextObservation(BaseModel):
    model_config = ConfigDict(frozen=True)

    schema_version: Literal["1"] = "1"
    observation_id: str = Field(min_length=64, max_length=64)
    source: str
    venue: str
    instrument: str
    metric: str
    value: str
    unit: str
    window_start_utc: datetime | None = None
    window_end_utc: datetime | None = None
    effective_at_utc: datetime
    observed_at_utc: datetime | None = None
    received_at_utc: datetime
    freshness: Literal["FRESH", "STALE", "INCOMPLETE", "UNAVAILABLE"]
    coverage: str
    source_url: str

    @model_validator(mode="after")
    def validate_times(self) -> BTCContextObservation:
        values = (
            self.window_start_utc,
            self.window_end_utc,
            self.effective_at_utc,
            self.observed_at_utc,
            self.received_at_utc,
        )
        if any(value is not None and value.utcoffset() is None for value in values):
            raise ValueError("Context timestamps must be timezone aware")
        if self.observed_at_utc is not None and self.observed_at_utc > self.received_at_utc:
            raise ValueError("Context observation cannot be received before it was observed")
        return self


def _decimal(value: Any, name: str) -> Decimal:
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{name} is not decimal-compatible") from exc
    if not parsed.is_finite():
        raise ValueError(f"{name} must be finite")
    return parsed


def _utc_millis(value: Any, name: str) -> datetime:
    try:
        return datetime.fromtimestamp(int(value) / 1000, tz=UTC)
    except (OSError, OverflowError, TypeError, ValueError) as exc:
        raise ValueError(f"{name} is not a valid millisecond timestamp") from exc


def observation(
    *,
    source: str,
    venue: str,
    instrument: str,
    metric: str,
    value: Decimal | str,
    unit: str,
    effective_at: datetime,
    received_at: datetime,
    coverage: str,
    source_url: str,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
    observed_at: datetime | None = None,
    freshness: str = "FRESH",
) -> BTCContextObservation:
    facts = {
        "source": source,
        "venue": venue,
        "instrument": instrument,
        "metric": metric,
        "value": str(value),
        "unit": unit,
        "window_start_utc": window_start.astimezone(UTC).isoformat() if window_start else None,
        "window_end_utc": window_end.astimezone(UTC).isoformat() if window_end else None,
        "effective_at_utc": effective_at.astimezone(UTC).isoformat(),
        "observed_at_utc": observed_at.astimezone(UTC).isoformat() if observed_at else None,
        "received_at_utc": received_at.astimezone(UTC).isoformat(),
        "freshness": freshness,
        "coverage": coverage,
        "source_url": source_url,
    }
    digest = hashlib.sha256(
        json.dumps(facts, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return BTCContextObservation(observation_id=digest, **facts)


def parse_binance_spot_klines(
    rows: list[Any],
    *,
    cutoff: datetime,
    received_at: datetime,
    source: str = "binance_spot_rest_klines",
    venue: str = "Binance spot",
    instrument: str = "BTCUSDT",
    metric_prefix: str = "spot",
) -> list[BTCContextObservation]:
    """Parse closed 5m BTCUSDT rows; timestamps are milliseconds per Binance docs."""
    valid: list[tuple[datetime, datetime, Decimal, Decimal, Decimal, Decimal]] = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 11:
            raise ValueError("Unexpected Binance spot kline schema")
        start = _utc_millis(row[0], "open time")
        end = _utc_millis(row[6], "close time") + timedelta(milliseconds=1)
        if end > cutoff:
            continue
        total_quote = _decimal(row[7], "quote volume")
        taker_buy_quote = _decimal(row[10], "taker buy quote volume")
        valid.append(
            (
                start,
                end,
                _decimal(row[4], "close"),
                total_quote,
                taker_buy_quote,
                binance_net_taker_quote_flow(total_quote, taker_buy_quote),
            )
        )
    valid.sort(key=lambda item: item[0])
    output: list[BTCContextObservation] = []
    for label, count in (("5m", 1), ("1h", 12), ("24h", 288)):
        window = valid[-count:]
        contiguous = len(window) == count and all(
            current[0] - previous[0] == timedelta(minutes=5)
            for previous, current in zip(window, window[1:], strict=False)
        )
        if not contiguous:
            continue
        start, end = window[0][0], window[-1][1]
        total_quote = sum((item[3] for item in window), Decimal("0"))
        taker_buy_quote = sum((item[4] for item in window), Decimal("0"))
        output.extend(
            (
                observation(
                    source=source,
                    venue=venue,
                    instrument=instrument,
                    metric=f"{metric_prefix}_net_taker_quote_flow_{label}",
                    value=sum((item[5] for item in window), Decimal("0")),
                    unit="USDT",
                    effective_at=end,
                    observed_at=end,
                    received_at=received_at,
                    window_start=start,
                    window_end=end,
                    coverage=f"{count}/{count} complete 5m klines",
                    source_url="https://data-api.binance.vision/api/v3/klines",
                ),
                observation(
                    source=source,
                    venue=venue,
                    instrument=instrument,
                    metric=f"{metric_prefix}_quote_volume_{label}",
                    value=total_quote,
                    unit="USDT",
                    effective_at=end,
                    observed_at=end,
                    received_at=received_at,
                    window_start=start,
                    window_end=end,
                    coverage=f"{count}/{count} complete 5m klines",
                    source_url="https://data-api.binance.vision/api/v3/klines",
                ),
                observation(
                    source=source,
                    venue=venue,
                    instrument=instrument,
                    metric=f"{metric_prefix}_taker_buy_quote_ratio_{label}",
                    value=(taker_buy_quote / total_quote if total_quote else "unavailable"),
                    unit="ratio",
                    effective_at=end,
                    observed_at=end,
                    received_at=received_at,
                    window_start=start,
                    window_end=end,
                    coverage=f"{count}/{count} complete 5m klines",
                    source_url="https://data-api.binance.vision/api/v3/klines",
                    freshness=("FRESH" if total_quote else "UNAVAILABLE"),
                ),
            )
        )
    if valid:
        latest = valid[-1]
        output.append(
            observation(
                source=source,
                venue=venue,
                instrument=instrument,
                metric=f"{metric_prefix}_close",
                value=latest[2],
                unit="USDT per BTC",
                effective_at=latest[1],
                observed_at=latest[1],
                received_at=received_at,
                window_start=latest[0],
                window_end=latest[1],
                coverage="1/1 complete 5m kline",
                source_url="https://data-api.binance.vision/api/v3/klines",
            )
        )
    return output


def parse_coinbase_candles(
    rows: list[Any], *, cutoff: datetime, received_at: datetime
) -> list[BTCContextObservation]:
    """Parse Coinbase Exchange candles [time, low, high, open, close, volume]."""
    parsed: list[tuple[datetime, Decimal]] = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            raise ValueError("Unexpected Coinbase candle schema")
        start = datetime.fromtimestamp(int(row[0]), tz=UTC)
        end = start + timedelta(minutes=5)
        if end <= cutoff:
            parsed.append((start, _decimal(row[4], "Coinbase close")))
    parsed.sort(key=lambda item: item[0])
    if not parsed:
        return []
    latest = parsed[-1]
    end = latest[0] + timedelta(minutes=5)
    return [
        observation(
            source="coinbase_exchange_rest_candles",
            venue="Coinbase Exchange spot",
            instrument="BTC-USD",
            metric="spot_close",
            value=latest[1],
            unit="USD per BTC",
            effective_at=end,
            observed_at=end,
            received_at=received_at,
            window_start=latest[0],
            window_end=end,
            coverage="latest complete 5m candle; REST OHLC does not restore tick flow",
            source_url="https://api.exchange.coinbase.com/products/BTC-USD/candles",
        )
    ]


class BTCContextCollector:
    """Bounded REST warm-up/gap-repair collector for optional public context."""

    def __init__(
        self,
        store: Store,
        settings: Settings,
        *,
        client: httpx.AsyncClient | None = None,
    ):
        self.store = store
        self.settings = settings
        self.client = client

    async def collect_once(self, *, cutoff: datetime) -> list[BTCContextObservation]:
        if cutoff.utcoffset() is None:
            raise ValueError("cutoff must be timezone aware")
        output: list[BTCContextObservation] = []
        owned = self.client is None
        client = self.client or httpx.AsyncClient(timeout=self.settings.btc_context_timeout_seconds)
        try:
            adapters = (
                ("binance_spot", self.settings.binance_context_enabled, self._binance),
                (
                    "binance_futures",
                    self.settings.binance_futures_context_enabled,
                    self._binance_futures,
                ),
                ("coinbase_spot", self.settings.coinbase_context_enabled, self._coinbase),
                (
                    "alternative_me",
                    self.settings.alternative_me_context_enabled,
                    self._fear_greed,
                ),
                ("marketaux", self.settings.marketaux_context_enabled, self._marketaux),
                ("fred", self.settings.fred_context_enabled, self._fred),
                ("coinglass", self.settings.coinglass_enabled, self._coinglass),
            )
            for source, enabled, adapter in adapters:
                if not enabled:
                    continue
                try:
                    rows = await adapter(client, cutoff=cutoff)
                except (httpx.HTTPError, CoinGlassError, ValueError, KeyError) as exc:
                    denied = isinstance(
                        exc, httpx.HTTPStatusError
                    ) and exc.response.status_code in {401, 403}
                    self.store.record_source_status(
                        f"btc_context:{source}",
                        "ACCESS_DENIED" if denied else "UNAVAILABLE",
                        (
                            "Provider access denied"
                            if denied
                            else f"Bounded public context poll failed: {type(exc).__name__}"
                        ),
                    )
                    continue
                output.extend(rows)
                self.store.record_source_status(
                    f"btc_context:{source}",
                    "AVAILABLE" if rows else "INCOMPLETE",
                    f"Validated {len(rows)} point-in-time context observations",
                )
        finally:
            if owned:
                await client.aclose()
        self.store.append_btc_context_observations(output)
        return output

    async def run_forever(self) -> None:
        """Continuously warm context before closes; the publisher never waits on providers."""
        while True:
            await self.collect_once(cutoff=datetime.now(UTC))
            await asyncio.sleep(self.settings.btc_context_poll_seconds)

    async def _binance(
        self, client: httpx.AsyncClient, *, cutoff: datetime
    ) -> list[BTCContextObservation]:
        base = self.settings.binance_spot_rest_url.rstrip("/")
        response, ticker_response = await asyncio.gather(
            client.get(
                base + "/api/v3/klines",
                params={"symbol": "BTCUSDT", "interval": "5m", "limit": 288},
            ),
            client.get(base + "/api/v3/ticker/24hr", params={"symbol": "BTCUSDT"}),
        )
        response.raise_for_status()
        ticker_response.raise_for_status()
        received = datetime.now(UTC)
        rows = response.json()
        if not isinstance(rows, list):
            raise ValueError("Unexpected Binance kline response")
        output = parse_binance_spot_klines(rows, cutoff=cutoff, received_at=received)
        ticker = ticker_response.json()
        if not isinstance(ticker, dict):
            raise ValueError("Unexpected Binance ticker response")
        start = _utc_millis(ticker.get("openTime"), "ticker open time")
        end = _utc_millis(ticker.get("closeTime"), "ticker close time")
        if end <= cutoff:
            for metric, field, unit in (
                ("rolling_24h_high", "highPrice", "USDT per BTC"),
                ("rolling_24h_low", "lowPrice", "USDT per BTC"),
                ("rolling_24h_quote_volume", "quoteVolume", "USDT"),
                ("rolling_24h_last_price", "lastPrice", "USDT per BTC"),
                ("rolling_24h_change_percent", "priceChangePercent", "percent"),
            ):
                output.append(
                    observation(
                        source="binance_spot_24h_ticker",
                        venue="Binance spot",
                        instrument="BTCUSDT",
                        metric=metric,
                        value=_decimal(ticker.get(field), field),
                        unit=unit,
                        effective_at=end,
                        observed_at=end,
                        received_at=received,
                        window_start=start,
                        window_end=end,
                        coverage="Provider rolling 24h window; not a UTC session",
                        source_url=base + "/api/v3/ticker/24hr",
                    )
                )
        return output

    async def _binance_futures(
        self, client: httpx.AsyncClient, *, cutoff: datetime
    ) -> list[BTCContextObservation]:
        base = self.settings.binance_futures_rest_url.rstrip("/")
        klines, open_interest, premium, settled, funding_info = await asyncio.gather(
            client.get(
                base + "/fapi/v1/klines",
                params={"symbol": "BTCUSDT", "interval": "5m", "limit": 288},
            ),
            client.get(base + "/fapi/v1/openInterest", params={"symbol": "BTCUSDT"}),
            client.get(base + "/fapi/v1/premiumIndex", params={"symbol": "BTCUSDT"}),
            client.get(base + "/fapi/v1/fundingRate", params={"symbol": "BTCUSDT", "limit": 1}),
            client.get(base + "/fapi/v1/fundingInfo"),
        )
        for response in (klines, open_interest, premium, settled, funding_info):
            response.raise_for_status()
        received = datetime.now(UTC)
        rows = klines.json()
        if not isinstance(rows, list):
            raise ValueError("Unexpected Binance futures kline response")
        output = parse_binance_spot_klines(
            rows,
            cutoff=cutoff,
            received_at=received,
            source="binance_usdm_rest_klines",
            venue="Binance USD-M perpetual",
            instrument="BTCUSDT perpetual",
            metric_prefix="futures",
        )
        oi = open_interest.json()
        oi_time = _utc_millis(oi.get("time"), "open-interest time")
        if oi_time <= cutoff:
            output.append(
                observation(
                    source="binance_usdm_open_interest",
                    venue="Binance USD-M perpetual",
                    instrument="BTCUSDT perpetual",
                    metric="open_interest",
                    value=_decimal(oi.get("openInterest"), "open interest"),
                    unit="provider contract quantity",
                    effective_at=oi_time,
                    observed_at=oi_time,
                    received_at=received,
                    coverage="Point-in-time venue snapshot",
                    source_url=base + "/fapi/v1/openInterest",
                )
            )
        premium_row = premium.json()
        premium_time = _utc_millis(premium_row.get("time"), "premium time")
        if premium_time <= cutoff:
            output.append(
                observation(
                    source="binance_usdm_premium_index",
                    venue="Binance USD-M perpetual",
                    instrument="BTCUSDT perpetual",
                    metric="funding_rate_current_estimate",
                    value=_decimal(premium_row.get("lastFundingRate"), "funding estimate"),
                    unit="fraction per funding interval",
                    effective_at=premium_time,
                    observed_at=premium_time,
                    received_at=received,
                    coverage="Current estimate; not a settled funding payment",
                    source_url=base + "/fapi/v1/premiumIndex",
                )
            )
            if premium_row.get("markPrice") is not None:
                output.append(
                    observation(
                        source="binance_usdm_premium_index",
                        venue="Binance USD-M perpetual",
                        instrument="BTCUSDT perpetual",
                        metric="mark_price",
                        value=_decimal(premium_row.get("markPrice"), "mark price"),
                        unit="USDT per BTC",
                        effective_at=premium_time,
                        observed_at=premium_time,
                        received_at=received,
                        coverage="Point-in-time venue mark; distinct from last trade",
                        source_url=base + "/fapi/v1/premiumIndex",
                    )
                )
        settled_rows = settled.json()
        if isinstance(settled_rows, list) and settled_rows:
            latest = settled_rows[-1]
            settled_time = _utc_millis(latest.get("fundingTime"), "settled funding time")
            if settled_time <= cutoff:
                output.append(
                    observation(
                        source="binance_usdm_funding_history",
                        venue="Binance USD-M perpetual",
                        instrument="BTCUSDT perpetual",
                        metric="funding_rate_latest_settled",
                        value=_decimal(latest.get("fundingRate"), "settled funding rate"),
                        unit="fraction per funding interval",
                        effective_at=settled_time,
                        observed_at=settled_time,
                        received_at=received,
                        coverage="Latest settled funding observation",
                        source_url=base + "/fapi/v1/fundingRate",
                    )
                )
        funding_rows = funding_info.json()
        funding_row = (
            next(
                (
                    row
                    for row in funding_rows
                    if isinstance(row, dict) and row.get("symbol") == "BTCUSDT"
                ),
                None,
            )
            if isinstance(funding_rows, list)
            else None
        )
        if funding_row is not None and funding_row.get("fundingIntervalHours") is not None:
            output.append(
                observation(
                    source="binance_usdm_funding_info",
                    venue="Binance USD-M perpetual",
                    instrument="BTCUSDT perpetual",
                    metric="funding_interval_hours",
                    value=_decimal(funding_row["fundingIntervalHours"], "funding interval hours"),
                    unit="hours",
                    effective_at=received,
                    observed_at=received,
                    received_at=received,
                    coverage="Current venue funding configuration snapshot",
                    source_url=base + "/fapi/v1/fundingInfo",
                )
            )
        return output

    async def _coinbase(
        self, client: httpx.AsyncClient, *, cutoff: datetime
    ) -> list[BTCContextObservation]:
        response = await client.get(
            self.settings.coinbase_exchange_rest_url.rstrip("/") + "/products/BTC-USD/candles",
            params={"granularity": 300},
            headers={"User-Agent": "gold-bitcoin-research/1"},
        )
        response.raise_for_status()
        received = datetime.now(UTC)
        rows = response.json()
        if not isinstance(rows, list):
            raise ValueError("Unexpected Coinbase candle response")
        return parse_coinbase_candles(rows, cutoff=cutoff, received_at=received)

    async def _fear_greed(
        self, client: httpx.AsyncClient, *, cutoff: datetime
    ) -> list[BTCContextObservation]:
        response = await client.get(
            self.settings.alternative_me_url.rstrip("/") + "/fng/", params={"limit": 1}
        )
        response.raise_for_status()
        received = datetime.now(UTC)
        payload = response.json()
        rows = payload.get("data", []) if isinstance(payload, dict) else []
        if not rows:
            raise ValueError("Alternative.me response omitted data")
        row = rows[0]
        effective = datetime.fromtimestamp(int(row["timestamp"]), tz=UTC)
        if effective > cutoff:
            return []
        return [
            observation(
                source="alternative_me_fng",
                venue="Alternative.me",
                instrument="Crypto market",
                metric="fear_and_greed",
                value=f"{row['value']} ({row.get('value_classification', 'unclassified')})",
                unit="index 0-100",
                effective_at=effective,
                observed_at=effective,
                received_at=received,
                coverage="Latest daily reading; carried forward until a new effective date",
                source_url="https://api.alternative.me/fng/",
            )
        ]

    async def _marketaux(
        self, client: httpx.AsyncClient, *, cutoff: datetime
    ) -> list[BTCContextObservation]:
        key = self.settings.marketaux_api_key.get_secret_value()
        if not key:
            raise ValueError("Marketaux key is not configured")
        base = self.settings.marketaux_url.rstrip("/")
        response = await client.get(
            base + "/news/all",
            params={
                "api_token": key,
                "symbols": "BTC",
                "language": "en",
                "limit": 10,
            },
        )
        response.raise_for_status()
        received = datetime.now(UTC)
        payload = response.json()
        rows = payload.get("data", []) if isinstance(payload, dict) else []
        output: list[BTCContextObservation] = []
        for row in rows:
            identity = str(row.get("uuid", "")).strip()
            published = str(row.get("published_at", "")).replace("Z", "+00:00")
            if not identity or not published:
                continue
            effective = datetime.fromisoformat(published)
            if effective.tzinfo is None:
                continue
            if effective > cutoff:
                continue
            value = json.dumps(
                {
                    "uuid": identity,
                    "title": str(row.get("title", "")),
                    "url": str(row.get("url", "")),
                    "source": str(row.get("source", "")),
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            item = observation(
                source="marketaux_news",
                venue="Marketaux",
                instrument="BTC-tagged news",
                metric=f"story:{identity}",
                value=value,
                unit="story metadata",
                effective_at=effective,
                observed_at=effective,
                received_at=received,
                coverage="Latest entitled poll; a failed poll means coverage is unknown",
                source_url=base + "/news/all",
            )
            # Stable provider identity deduplicates the story across later polls.
            output.append(
                item.model_copy(
                    update={
                        "observation_id": hashlib.sha256(
                            f"marketaux|{identity}".encode()
                        ).hexdigest()
                    }
                )
            )
        return output

    async def _fred(
        self, client: httpx.AsyncClient, *, cutoff: datetime
    ) -> list[BTCContextObservation]:
        key = self.settings.fred_api_key.get_secret_value()
        if not key:
            raise ValueError("FRED key is not configured")
        base = self.settings.fred_url.rstrip("/")
        output: list[BTCContextObservation] = []
        received = datetime.now(UTC)
        for series_id in ("DGS2", "DGS10", "SP500", "NASDAQCOM"):
            response = await client.get(
                base + "/series/observations",
                params={
                    "api_key": key,
                    "file_type": "json",
                    "series_id": series_id,
                    "sort_order": "desc",
                    "limit": 10,
                },
            )
            response.raise_for_status()
            payload = response.json()
            rows = payload.get("observations", []) if isinstance(payload, dict) else []
            applicable = next(
                (
                    row
                    for row in rows
                    if row.get("value") not in {None, "."}
                    and datetime.fromisoformat(row["date"]).date() <= cutoff.date()
                ),
                None,
            )
            if applicable is None:
                continue
            effective = datetime.combine(
                datetime.fromisoformat(applicable["date"]).date(),
                datetime.min.time(),
                tzinfo=UTC,
            )
            output.append(
                observation(
                    source="fred_series_observations",
                    venue="Federal Reserve Bank of St. Louis",
                    instrument=series_id,
                    metric=f"fred:{series_id}",
                    value=_decimal(applicable["value"], series_id),
                    unit="percent" if series_id.startswith("DGS") else "index level",
                    effective_at=effective,
                    received_at=received,
                    coverage=(
                        "Latest applicable released session; carried forward by effective date"
                    ),
                    source_url=base + "/series/observations",
                )
            )
        return output

    async def _coinglass(
        self, client: httpx.AsyncClient, *, cutoff: datetime
    ) -> list[BTCContextObservation]:
        context = await CoinGlassV4(
            self.settings.coinglass_api_key,
            self.settings.coinglass_base_url,
            plan=self.settings.coinglass_plan,
            client=client,
        ).btc_context(as_of=cutoff)
        output: list[BTCContextObservation] = []
        for metric in context.metrics:
            received = metric.received_at_utc or metric.observed_at_utc
            output.append(
                observation(
                    source="coinglass_v4",
                    venue=metric.source_scope,
                    instrument=metric.symbol,
                    metric=metric.metric,
                    value=metric.value,
                    unit=metric.unit,
                    effective_at=metric.observed_at_utc,
                    observed_at=metric.observed_at_utc,
                    received_at=received,
                    coverage=(
                        f"entitlement={metric.entitlement}; status={context.status}; "
                        f"delta_covered={context.delta_exchange_covered}"
                    ),
                    source_url=self.settings.coinglass_base_url,
                    freshness="FRESH" if context.status == "AVAILABLE" else "INCOMPLETE",
                )
            )
        return output
