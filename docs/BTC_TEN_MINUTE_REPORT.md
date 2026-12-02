# BTC ten-minute bias and structural-change report

This is an observation-only report built from immutable five-minute originals. It does not collect
Delta data, create or confirm a candidate, place an order, or modify an earlier report. The new
worker is independent of the market worker and five-minute publisher. All new flags are off by
default.

## Point-in-time contract

- Slots close at UTC minutes `00`, `10`, `20`, `30`, `40`, and `50`. The default upstream wait is
  30 seconds.
- The current input must be the `ORIGINAL_LIVE` five-minute report at T. T−10 is the comparison
  baseline and T−5 is the optional intermediate path. The preceding ten-minute publication is a
  separate reference.
- A missing T at the deadline records a `MISSED` slot and is never reconstructed or delivered as
  live. Missing T−10 and T−5 are distinct degraded states. A usable degraded current original may
  still produce a degraded report.
- Original identity is unique by asset, cadence and close. Schema, rules and prompt versions,
  referenced original IDs, evidence cutoffs and digest are immutable. Replay, revision and
  synthetic-preview modes cannot create live delivery.
- The original five-minute publication cutoff remains the evidence-availability cutoff. Optional
  narration has a separate bounded deadline and cannot admit later market evidence.

## Change and materiality rules

The report compares the same 1–4h and 4–24h horizons across slots. It classifies each interval as
`UNCHANGED`, `DEVELOPING`, `CONFIRMED_STRUCTURE_CHANGE`, or `MATERIAL_BIAS_TRANSITION`. A material
directional transition requires two deduplicated evidence categories. Multiple venues reporting
price remain one price/structure category; syndicated copies of one story remain one catalyst.

An eligible closed 15-minute candle may record a support test/recovery or resistance rejection.
A closed break becomes confirmed only with aligned executed-flow participation and RVOL at least
1.1 under rules version `btc-10m-bias-v2`. Closes at `:15` and `:45` are first eligible in the
following `:20` and `:50` report rather than being skipped. Event IDs bind the instrument, eligible candle, level
origin and supporting originals, so the same candle is not new again. A 15-minute event does not
silently become a 1h or 4h transition.

The report always states that forecast confidence is uncalibrated. It has no order or candidate
side effect.

## Provider coverage

Every report stores field-group coverage, effective/receipt times when present, access method,
entitlement, machine-use/display-right status and a specific unavailable reason.

| Provider | Implemented path | Remaining operational/licensing gate |
|---|---|---|
| Delta Exchange India | Existing public REST/WebSocket journal through the immutable 5m original | Destination continuity and freshness soak |
| Binance | Existing spot and USD-M REST context fields | Deployment access/WebSocket continuity and provider terms |
| Coinbase Exchange | Existing BTC/USD closed-candle context | Deployment access/continuity |
| CoinGlass | Existing allow-listed OI/funding adapter only | Key, plan and each additional field entitlement; liquidation/ETF access is not assumed |
| Alternative.me | Existing Fear & Greed adapter | Deployment access and attribution check |
| FRED | Existing key-gated daily series adapter | Key/quota and series timeliness |
| Marketaux | Existing key-gated news metadata adapter | Key/quota and headline/link display rights |
| ClosedCandle / BeforePump | No verified permitted interface | Endpoint, entitlement, machine-use and display rights |
| Farside Investors | No verified machine interface | ETF field/date/revision interface and display rights |
| Reuters / MarketWatch / FT / WSJ | No licensed machine feed | Distribution license; paywalls are never bypassed |
| CoinDesk / BeInCrypto | No verified machine interface | Endpoint, syndication identity and display rights |
| Release calendar | No configured identified publisher | Explicit publisher, timezone, precision and license |

An unavailable check is not evidence that no event occurred. A provider homepage is not evidence
of an observation.

## Optional reporting-only OpenAI narration

The deterministic six-section report is always produced. `BTC_TEN_MINUTE_NARRATION_ENABLED=true`
allows one strict OpenAI Responses narration attempt per eligible original only when all of these
are configured:

- a dedicated `BTC_TEN_MINUTE_OPENAI_MODEL` and server-side `OPENAI_API_KEY`;
- verified integer OpenAI input/output rates;
- non-zero dedicated daily and rolling 30-day call allowances;
- the existing shared daily call and micro-USD spend caps.

The dedicated limits cannot exceed 144 calls/day or 4,320 calls/30 days. One durable dispatch claim
prevents overlapping workers from paying twice. The model receives compact typed facts and event
IDs, has no tools, and cannot change deterministic biases or confirmation. Unknown IDs, wrong model,
refusal, truncation, late result, timeout, semantic mismatch, missing key or budget denial selects
the factual template. Provider-authored prose is not published as factual text; successful output
is labeled `OPENAI_VALIDATED_EXPLANATION`; every returned explanation must exactly match an
allow-listed deterministic statement and every event ID must be validated. The request includes
the previous publication's state, and the report
separately exposes conservative estimated and actual micro-USD cost. Dispatch timeout is capped to
the remaining immutable deadline. Ambiguous dispatch is not retried. Actual returned model, latency,
tokens, cost and failure reason are retained. This
exception is reporting-only and does not enable candidate AI review.

## Dashboard, API and Telegram

BTC Reports has separate 5m and 10m views. These authenticated routes are additive:

- `GET /api/reports/btc/10m/latest`
- `GET /api/reports/btc/10m/history?limit=20`
- `GET /api/reports/btc/10m/status?limit=20`
- `GET /api/reports/btc/10m/{report_id}/delivery`
- `GET|PUT /api/reports/btc/10m/alerts`

Ten-minute Telegram preference is a separate, default-disabled migration row. Existing five-minute
preferences are unchanged. Each new report persists one native Telegram rich message. Its IST
headline, horizon summary,
market and comparison tables, interpretation, levels, news and expandable coverage appear in
one chat bubble. The dashboard retains the detailed audit fields. The worker services delivery
retries between closes using the original payload. On upgrade, queued parts of older multipart
reports are suppressed; previously acknowledged parts and receipts remain in history. A definitive
rich-format rejection records a failed delivery without sending a multipart alternative. A delivery with an
unknown receipt remains terminal. Disabling 10m alerts suppresses its pending/retry leases without stopping either report
worker.

## Windows commands

Offline two-state preview (synthetic, no provider or Telegram call):

```powershell
.\.venv\Scripts\python.exe -m marketintel.btc_ten_minute_reports --fixture-preview
```

Dashboard/history only:

```powershell
$env:BTC_TEN_MINUTE_REPORTS_ENABLED = "true"
$env:BTC_TEN_MINUTE_TELEGRAM_ENABLED = "false"
$env:BTC_TEN_MINUTE_NARRATION_ENABLED = "false"
.\.venv\Scripts\python.exe -m marketintel.btc_ten_minute_reports
```

Stop only this worker with `Ctrl+C`; the market worker and five-minute publisher continue. Roll
back by setting `BTC_TEN_MINUTE_REPORTS_ENABLED=false` and stopping this process. The additive
tables remain audit history.

Before any separately authorized paid or delivery validation, configure the dedicated allowances,
review the shared spend cap, enable the relevant single flag, and use `--once`. This implementation
made no paid request, live provider request or real Telegram send. Live source parity, destination
rendering, licensing and long-running recovery remain operational gates.
