# BTC five-minute assessment report

This feature publishes a deterministic observation after each UTC five-minute close. It is not a
candidate, AI confirmation, order instruction, calibrated forecast or profitability claim. It does
not change the six engines, Gold processing, dual-review gates, Slack alerts or risk authorization.
`TRADING_ENABLED=true` remains rejected.

## Point-in-time contract

- Scheduled closes are UTC-aligned at `:00`, `:05`, `:10`, and so on. The initial publication
  grace is five seconds. Display time is fixed IST (`UTC+05:30`).
- The market cutoff is the scheduled close. The publication cutoff is close plus grace. A candle
  must be closed by the market cutoff and factually available by the publication cutoff. Trade and
  book events are bounded by exchange/event time and local receipt time.
- The report stores schema/rule versions, both cutoffs, generation time, the evidence digest and
  source provenance. The report table is append-only. One `ORIGINAL_LIVE` row is allowed per BTC,
  five-minute cadence and close. Replay, backfill and revision modes remain separately identified.
- The report and every multipart delivery intent commit in one SQLite transaction. Restarted and
  concurrent workers converge on the same original. An outage creates explicit `MISSED` schedule
  rows; it does not send reconstructed reports as live.
- The immediately preceding scheduled report is the comparison baseline. A first report and a
  missing prior slot are different states. A late observation cannot rewrite an issued report.
- The live market worker, not this publisher, owns BTC one-hour collection. It repairs a 12-day
  default UTC-hour grid at startup, fetches only missing ranges, and refreshes completed hours with
  bounded retry/backoff. Run both processes against the same `DATABASE_PATH` for live operation.

Migration `0008_btc_five_minute_reports` adds the immutable reports and context journal, schedule
status, durable delivery records and per-part acknowledgment state. Additive migration
`0010_btc_readable_telegram_delivery` records each Telegram payload's format version and type;
existing queued rows migrate as legacy plain text and remain sendable.

## Phone-readable Telegram projection

The report's plain-text `rendered_text`, authenticated API and history contract remain unchanged.
Telegram delivery is a separate deterministic projection over the typed current report and the
typed immediately preceding scheduled report. It does not parse the plain-text rendering.

- `AUTO_RICH` (default) persists one native `sendRichMessage` payload plus dormant HTML
  compatibility parts in the same transaction as the report. The rich payload uses Telegram
  headings, tables, ordered lists, details and footer blocks. Values have human labels, explicit
  windows/venues/units, proper signs and small-funding precision.
- Dormant HTML parts activate only when Telegram definitively rejects the rich method or schema.
  Proven connect/pool failures before dispatch can retry. A read/write/protocol failure or malformed
  success response remains `RECEIPT_UNKNOWN` and never activates a second representation.
- `HTML_COMPATIBILITY` selects the pre-rendered HTML path up front for a known-incompatible
  destination. Parts stay within the configured post-parse Telegram limit, split between semantic
  sections/rows, use valid HTML escaping, and reserve space for numbered part headings.
- The exact selected content is immutable. Transient retry and restart resend the same bytes.
  Receipts, ordering, stop/start suppression and legacy queued plain messages retain their prior
  behavior.
- Delivery status returns contiguous active-part ordinals and `total_parts`; dormant or rejected
  representations remain available separately as `audit_alternatives`.
- Story links are included only when they are public HTTPS URLs. Missing or failed optional sources
  appear as coverage states rather than fabricated zeroes or claims that no event occurred.

## Start and stop BTC Telegram alerts

On **BTC Reports**, select **Stop alerts** to suppress queued messages, retries and
remaining multipart sections. A request already admitted to Telegram can still arrive.
Five-minute observations continue to be recorded. The delivery preference is shared
by the API and worker through SQLite and survives restarts. **Start alerts** permits
delivery beginning with the next scheduled close. Suppressed reports stay in history.
The worker still requires its Telegram settings, credentials and running scheduler.

## Local calculations

The renderer calculates RSI(14), EMA(20/50), MACD(12,26,9) histogram, ATR(14),
Bollinger(20,2), 20-bar levels and RVOL(20). RVOL divides the current complete bar by the mean of
the preceding 20 equal-length bars; the current bar is excluded from its denominator. Four-hour
bars are complete UTC-aligned resamples of factually available one-hour bars. The mirrored slow
rule requires EMA order plus confirmed HH/HL or LH/LL structure. Missing required data is
`UNAVAILABLE`; mixed verified evidence is `NEUTRAL`.

The 1–4h rule requires at least 50 current, continuous eligible one-hour bars. The 4–24h rule
requires at least 50 current, continuous four-hour bars, each built from four complete UTC-aligned
one-hour bars. The report stores actual/required counts, latest eligible close, factual last fetch
attempt/success and the supported state: missing, warming, stale, gapped, failed or after-cutoff.
Core `source_quality` uses only required Delta candles, executed-trade evidence and the validated
book. The uncalibrated notice is an advisory; optional providers have an independent coverage map.

Delta execution flow shows the exact five-minute interval plus last-500 and last-5,000 execution
windows and their actual elapsed seconds. Binance kline flow is:

`net taker quote flow = 2 * taker-buy quote volume - total quote volume`

It is a fixed-window value, not an unbounded CVD. The taker ratio uses inferred taker-buy divided
by taker-sell quote volume and is unavailable when the sell denominator is zero. Long liquidation
share is implemented as `long / (long + short)` when positive, but is not rendered without an
entitled, timestamped liquidation feed.

## Sources and enablement

All optional sources are off by default and are independent. A failed poll records an unavailable
source without stopping other sources or the scheduled Delta-based report.

| Source | Implemented offline contract | Live verification in this change |
|---|---|---|
| Delta India | Persisted REST 5m/1h candles, raw trades, deterministic book replay, 500/5,000 windows, source reasons | Not called |
| Binance spot | Public REST 5m warm-up/gap data and rolling 24h ticker; equal 5m/1h/24h flow coverage | Not called; WebSocket soak pending |
| Binance USD-M | Public REST kline flow, OI, current funding estimate, settled funding and interval | Not called; WebSocket soak pending |
| Coinbase Exchange | Public REST closed BTC-USD candles; USD remains distinct from USDT | Not called; heartbeat/WebSocket soak pending |
| CoinGlass | Existing allow-listed, entitlement-aware basic OI/funding adapter persisted as report context | Credentials/plan not verified |
| Alternative.me | Daily Fear & Greed with effective and receipt times | Not called |
| Marketaux | Key-gated BTC news, stable story deduplication and failed-check state | Credentials/quota not verified |
| FRED | Key-gated DGS2, DGS10, SP500 and NASDAQCOM effective-session observations | Credentials/quota not verified |
| Telegram | Native rich Bot API plus bounded HTML compatibility, immutable payloads, per-part receipts, 429 retry-after, uncertain timeout state | Fake transport only; no real message or phone-device check |

No DXY or FedWatch value is inferred. CoinGlass liquidation/ETF capability remains unavailable
unless an allowed endpoint and the configured plan are verified. REST OHLC repair never claims to
restore tick flow or book history.

## Windows PowerShell commands

Install once in an isolated environment:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
Copy-Item .env.example .env
```

Offline labelled fixture preview (no network, no Telegram):

```powershell
.\.venv\Scripts\python.exe -m marketintel.btc_reports --fixture-preview
```

Exact healthy/degraded Telegram rich JSON and HTML compatibility preview (no network, no send):

```powershell
.\.venv\Scripts\python.exe -m marketintel.btc_reports --fixture-preview --telegram-preview
```

Preview a stored historical boundary without delivery:

```powershell
.\.venv\Scripts\python.exe -m marketintel.btc_reports --preview `
  --scheduled-close 2026-11-28T10:00:00+00:00 --mode REPLAY
```

Start the clock-aligned worker after reviewing `.env`:

```powershell
# Reporting can run with AI_ENABLED=false and ALERTS_ENABLED=false.
$env:BTC_FIVE_MINUTE_REPORTS_ENABLED = "true"
$env:TELEGRAM_REPORTS_ENABLED = "false"  # dashboard/history only first
.\.venv\Scripts\python.exe -m marketintel.btc_reports
```

In a separate PowerShell window, start the one-hour owner. It also runs all six quantitative
engines and public WebSocket ingestion:

```powershell
$env:LIVE_INGESTION_ENABLED = "true"
$env:BTC_HOURLY_LOOKBACK_DAYS = "12"
$env:BTC_HOURLY_RETRY_ATTEMPTS = "3"
$env:BTC_HOURLY_RETRY_BASE_SECONDS = "1"
$env:BTC_HOURLY_REFRESH_DELAY_SECONDS = "10"
.\.venv\Scripts\python.exe -m marketintel.worker
```

Enable real Telegram only after a separately authorized destination check:

```powershell
$env:TELEGRAM_BOT_TOKEN = "<server-side secret>"
$env:TELEGRAM_CHAT_ID = "<authorized destination>"
$env:TELEGRAM_REPORT_DELIVERY_FORMAT = "AUTO_RICH" # or explicit HTML_COMPATIBILITY
$env:TELEGRAM_REPORTS_ENABLED = "true"
.\.venv\Scripts\python.exe -m marketintel.btc_reports --once
```

The token is sent only in the Bot API URL and is never returned by operator APIs. Do not paste it
into source control or command transcripts. A `RECEIPT_UNKNOWN` part is not blindly retried because
the remote send may have succeeded before the response was durably recorded.

Authenticated checks:

```powershell
$pair = "${env:OPERATOR_USERNAME}:${env:OPERATOR_PASSWORD}"
$auth = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($pair))
$headers = @{ Authorization = "Basic $auth" }
Invoke-RestMethod http://127.0.0.1:8000/api/reports/btc/latest -Headers $headers
Invoke-RestMethod "http://127.0.0.1:8000/api/reports/btc/history?limit=20" -Headers $headers
Invoke-RestMethod http://127.0.0.1:8000/api/reports/btc/status -Headers $headers
```

After a restart, inspect `slots.MISSED`, queue depth and any `RECEIPT_UNKNOWN` part before taking
manual action. Do not reset an uncertain receipt to pending without checking the destination.

## Labelled fixture-rendered before/after excerpts

The `--fixture-preview` command renders two immutable synthetic slots. Every number comes from
`OFFLINE_FIXTURE_NOT_LIVE`, not a live exchange. Before hourly backfill:

```text
=== OFFLINE FIXTURE BEFORE HOURLY BACKFILL ===
1. ASSESSMENT
2026-11-28 15:30:00 IST | no prior -> NEUTRAL | UNAVAILABLE.
4-24h=UNAVAILABLE unavailable · 0/50 complete four-hour candles · missing hourly history;
1-4h=UNAVAILABLE unavailable · 0/50 closed hourly candles · missing history;
quality=INCOMPLETE.

2. LATEST DATA
Delta India BTCUSD close=60959.00 USD/BTC; returns 1h/4h/24h=0.059/0.237/1.438%;
ATR(14)=7.00; 4h ATR(14)=unavailable; RVOL=1.001.
```

After the late hourly backfill, only the following five-minute slot uses it:

```text
=== OFFLINE FIXTURE AFTER HOURLY BACKFILL ===
1. ASSESSMENT
2026-11-28 15:35:00 IST | NEUTRAL -> BEARISH | WAIT.
4-24h=NEUTRAL; 1-4h=NEUTRAL; quality=FRESH.

2. LATEST DATA
4h ATR(14)=16.00; hourly evidence=240 closed 1h candles; 59 complete 4h candles.
```

Both slots include a stored current Delta trade and a fresh, validated book. The first remains
`INCOMPLETE` because its required 1h/4h horizon evidence is absent. The following slot uses the
hourly backfill and has every required Delta input, so its core quality is `FRESH`. Optional-source
coverage remains explicit and does not downgrade that core result. The command prints both complete
messages and every unavailable-source reason.
Synthetic fixtures do not demonstrate live delivery, latency, forecast accuracy or profitability.
