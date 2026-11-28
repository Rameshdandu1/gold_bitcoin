# BTC five-minute report verification

Verification date: 2026-11-28 (Asia/Kolkata). Application evidence boundaries are UTC; operator
display timestamps are fixed IST (UTC+05:30). All market values in automated tests and the sample
preview are labelled synthetic fixtures. They are not live observations or performance evidence.

## Scope and identities

- Starting `origin/main`: `1a17557f9f85d229195ec7b990031e4baef8ae20`.
- Implementation commit: `77aa3e7`.
- Branch: `feature/btc-five-minute-report`.
- Database migration: `0008_btc_five_minute_reports`.
- External provider calls during verification: zero.
- Telegram messages, paid AI calls, orders and deployments: zero.

The implementation adds a distinct observational publication workflow. It does not create a signal
candidate, confirm a trade or enable execution. Reports and every optional external source remain
disabled by default. `TRADING_ENABLED=true` continues to be rejected by the existing settings
contract.

## Implemented contracts

- A clock-aligned five-minute scheduler uses an explicit UTC market cutoff and a publication cutoff
  after the configured grace interval. Operator output includes a fixed, Windows-safe IST timestamp.
- An original slot is immutable. Identical retries return the existing report, while conflicting
  content is rejected. `BACKFILL`, `REVISION` and `REPLAY` are separate modes and cannot overwrite
  an original publication.
- Candle, trade, book and optional-context reads are bounded by event/effective time and receipt
  time. A late observation cannot rewrite an earlier report. The evidence digest records the exact
  factual boundary and selected row identities.
- The latest factual Delta candles drive EMA, RSI, ATR, MACD histogram, Bollinger bands, relative
  volume, returns, levels and structure-based timeframe rules. Delta executed-trade flow uses both
  the last 500 and last 5,000 trades with elapsed-window disclosure. Point-in-time order-book facts
  are rebuilt from the immutable journal rather than a mutable latest checkpoint.
- Binance spot and USD-M, Coinbase Exchange, Alternative.me, Marketaux, FRED and the existing
  CoinGlass adapter are independent optional context collectors. A failed provider records explicit
  source health and does not block a healthy provider. Binance net taker quote flow uses
  `2 * taker_buy_quote_volume - total_quote_volume`; equal complete 5m windows are used for the
  5m, 1h and 24h calculations.
- Seven deterministic report sections always disclose unavailable data, coverage, disagreements,
  quality and the uncalibrated nature of posture. No confidence or profitability is invented.
- Report, delivery intent, ordered message parts and schedule status are committed atomically.
  Telegram parts are acknowledged durably in order. Transient failures respect retry timing;
  receipt-unknown timeouts are quarantined rather than blindly resent.
- Restart recovery generates only the current due slot. Intermediate downtime slots become
  explicit `MISSED` rows and do not create a phone flood. The seven-day regression accounts for
  exactly 2,016 unique slots.
- Authenticated operator APIs expose latest/history/status/destination-safe delivery state. The
  dashboard displays the immutable report and unavailable states without returning credentials.
- `python -m marketintel.btc_reports --fixture-preview` is an explicit offline preview. It creates an
  isolated temporary database, labels every source `OFFLINE_FIXTURE_NOT_LIVE`, uses no network and
  does not enqueue a real Telegram message.

## Red and green evidence

The initial focused baseline found one time-sensitive failure: the operator daily summary used the
host's current calendar date instead of the session date of the latest factual candle. The corrected
read model derives the session from the latest stored candle; existing empty/stale behavior remains
fail-closed.

Added regressions cover:

- grace-boundary and timezone-aware slot alignment, including midnight UTC -> 05:30 IST;
- complete-window Binance flow math, zero denominators and exclusion of an unclosed candle;
- late observation exclusion and immutable exact-slot comparison;
- independent optional-provider failure handling;
- atomic persistence, immutable conflict rejection and concurrent original generation;
- fresh-store delivery recovery, multipart ordering, transient retry, Telegram 429 `retry_after`
  and ambiguous-receipt quarantine;
- section-boundary message splitting;
- the complete 2,016-slot seven-day schedule with 2,014 missed slots and only two suppressed
  fixture deliveries;
- authenticated latest/history/status/delivery APIs and non-disclosure of provider/Telegram keys;
- operator browser navigation to the BTC Reports page and explicit unavailable-data rendering.

## Verification results

| Command/check | Result |
|---|---|
| Full Python suite using a fresh explicit pytest base directory | 302 passed; one non-failing Starlette/httpx deprecation warning; 484.81s |
| Focused BTC report and operator suite after final text correction | 20 passed; same warning; 6.75s |
| `python -m ruff check .` | Passed |
| `python -m ruff format --check .` | 113 files already formatted |
| `python -m compileall -q src tests` | Passed |
| `git diff --check` | Passed |
| `npm ci` | 72 packages installed; 0 vulnerabilities reported |
| `npm run typecheck` | Passed |
| `npm run build` | Passed; 33 modules transformed |
| `npm run test:browser` | 2 passed |
| Offline fixture preview | Returned 0 and rendered all seven sections |

On this managed Windows host, sandbox-created pytest and SQLite temporary directories lost their ACL
between commands. The first unqualified full-suite attempt therefore produced setup errors, not
assertion failures. The authoritative full run used a fresh explicit `--basetemp`, disabled pytest's
cache and ran outside that sandbox; it passed all 302 tests. `pytest-of-*/` is now ignored as test
output. The Vite build and Playwright run likewise required the normal unsandboxed child-process
permission on Windows.

## Source and operational disposition

| Source | Code status | Live verification in this change |
|---|---|---|
| Delta India candles, trades, book journal | Reused existing REST/WebSocket ingestion and point-in-time storage | Not started or called |
| Binance spot REST | Optional collector implemented, default off | Endpoint/account-region access not verified |
| Binance USD-M REST | Optional klines, OI, premium/funding history and interval collector implemented, default off | Endpoint/account-region access not verified |
| Coinbase Exchange REST | Optional candle collector implemented, default off | Endpoint access not verified |
| CoinGlass | Existing entitlement-aware V4 adapter mapped into report context, default off | Key, plan and endpoint access not verified |
| Alternative.me | Optional daily sentiment collector implemented, default off | Live access not verified |
| Marketaux | Optional deduplicated news collector implemented, credential-gated and default off | Credential/coverage not verified |
| FRED | Optional DGS2/DGS10/SP500/NASDAQCOM collector implemented, credential-gated and default off | Credential/session coverage not verified |
| Telegram Bot API | Durable adapter/worker implemented, credential-gated and default off | Bot, chat and handset receipt not verified |

The cross-venue Binance/Coinbase context slice uses REST warm-up/polling, not new WebSocket
adapters. Licensed liquidation and ETF-flow feeds remain explicitly unavailable until their exact
provider endpoints, units, timestamp semantics and entitlements are verified. DXY and FedWatch are
also not inferred from substitute data.

Before enabling the original-live report or Telegram flags, the destination Windows host still
needs: UTC/NTP confirmation, service identity and database ACL validation, current Delta instrument
and unit verification, provider-specific access checks, a controlled restart test, a sustained
slot/data-quality soak, and one separately authorized Telegram acceptance message. These are live
operational gates, not offline software failures.
