# BTC report hourly evidence and quality verification

Date: 2026-11-29 (Asia/Kolkata)
Starting code: `dea13663f546a80f462956fff6065f31c0ddab91`
Implementation branch: `fix/btc-report-hourly-data-quality`
Rules version: `btc-5m-v2`

This is offline software evidence. It does not establish live Delta availability, Telegram
delivery, signal accuracy or profitability. No exchange, optional-provider or Telegram request was
made during this implementation or its automated tests.

## Reproduced defects

Before application edits, the new regression file produced `7 failed`:

- 515 eligible five-minute candles and zero hourly candles had no structured 1h/4h coverage facts;
- complete current core evidence could not become `FRESH` because advisory/optional messages were
  mixed into the warning test;
- stale, gapped and incomplete four-hour cases lacked explicit eligibility states;
- no continuous BTC hourly owner existed in `marketintel.worker`;
- restart/deduplication and bounded retry behavior were absent.

The observed 2026-11-29 00:25 IST counts are treated only as an operator symptom. This change does
not claim to have replayed the original live exchange responses or Windows process state.

## Implemented correction

- `marketintel.worker` now starts one independent BTC hourly maintainer when live ingestion and a
  verified BTC instrument are available. It repairs the configured 12-day grid, coalesces missing
  ranges, respects the 2,000-row page bound, journals immutable observations, retries 1/2/... with
  a bounded attempt count and sleeps until the next completed UTC hour when current.
- Current history causes no REST request. Restart and repeated retry converge through open-time
  deduplication. Fetch status is separate from the hourly coverage heartbeat, so a no-op current
  check is not falsely labelled as an HTTP attempt.
- Reports use only bars closed by market cutoff and observations available by publication cutoff.
  The hourly rule requires a current contiguous 50-bar suffix. Four-hour bars require four complete
  UTC-aligned one-hour rows and a current contiguous 50-bar suffix. Gaps are never bridged.
- A later observation can be diagnosed as `AFTER_CUTOFF` in a separate replay/revision and can
  support a later report. The existing original report payload remains unchanged.
- `required_failures`, `advisories` and `optional_coverage` are independent. Required Delta candle,
  trade and validated-book facts alone control core quality. A complete core fixture reaches
  `FRESH` with Binance, Coinbase, Alternative.me, CoinGlass, Marketaux and FRED disabled.
- Persisted/API/UI coverage includes actual/required counts, latest eligible close, factual fetch
  attempt/success and safe missing, warming, stale, gap, failure and late-arrival reasons. Optional
  state distinguishes disabled, missing credentials, access denied, failure, stale and no eligible
  observation when supported. Secrets and raw provider errors are not rendered.
- Exchange-event and receipt cutoffs are independent for book replay: a pre-close book event may be
  received during publication grace, but a post-close event cannot enter the saved slot. A later
  optional-provider failure also suppresses its old values instead of leaving them `AVAILABLE`.
- Telegram renders both horizon clocks and reasons, bounds optional context within a section, and
  cannot fail report persistence merely because valid headlines or provenance text are long.
- Existing report JSON remains readable because new fields have defaults. Generation state,
  Telegram delivery state and market-data quality are displayed separately.

No database migration is required: report JSON is already immutable/versioned, source events are
append-only, and `btc-5m-v2` changes derived semantics without rewriting prior rows.

## Red/green and controls

The regression cases cover:

- 515 five-minute / zero hourly evidence while preserving the five-minute reading;
- complete fresh continuous 1h/4h evidence and current trade/book evidence;
- internal hourly gap, stale tail and an unclosed UTC four-hour bucket;
- late backfill, old-report immutability, after-cutoff diagnosis and next-slot eligibility;
- startup backfill, completed-hour refresh, fresh-process restart and no duplicate counting;
- three failed hourly attempts with 1s/2s bounded fixture backoff;
- stopped Telegram alerts remaining suppressed with no fake transport send;
- optional disabled, missing-credential, access-denied and failed states;
- distinct fetch-attempt/success clocks, post-close book exclusion and stale optional-value removal;
- bounded long-context Telegram rendering and 1h/4h evidence on every operator surface;
- old saved-report payload validation and the authenticated/browser projections.

## Commands and results

```powershell
# New tests before the fix
.\.venv\Scripts\python.exe -m pytest -q tests/test_btc_report_data_quality.py
# Result: 7 failed (expected red state)

# Initial focused replay/renderer/storage/scheduler/worker checks
.\.venv\Scripts\python.exe -m pytest -q `
  tests/test_btc_report_data_quality.py `
  tests/test_btc_five_minute_reports.py `
  tests/test_worker_market_data.py `
  tests/test_market_event_storage.py
# Result: 45 passed, 1 third-party deprecation warning

# Final focused point-in-time/report/storage checks after ship review corrections
.\.venv\Scripts\python.exe -m pytest -q `
  tests/test_btc_report_data_quality.py `
  tests/test_btc_five_minute_reports.py `
  tests/test_market_event_storage.py
# Result: 35 passed, 1 third-party deprecation warning

# Complete backend suite (PYTHONPATH explicitly bound to this worktree)
$env:PYTHONPATH=(Resolve-Path 'src').Path
.\.venv\Scripts\python.exe -m pytest -q
# Result: 320 passed, 1 third-party deprecation warning in 462.95s

.\.venv\Scripts\python.exe -m ruff check .
# Result: All checks passed
.\.venv\Scripts\python.exe -m ruff format --check .
# Result: 116 files already formatted
.\.venv\Scripts\python.exe -m compileall -q src tests
git diff --check
# Result: passed with no output

cd frontend
npm ci
# Result: 72 packages installed; no lockfile change
npm run typecheck
# Result: passed
npm run build
# Result: passed; 33 modules transformed
npm run test:browser
# Result: 2 passed
```

The managed Windows sandbox denied pytest access to its standard account temp directory during
intermediate reruns. The final suite used a newly authorized task-specific temp directory and
passed all 320 tests without changing application assertions. This was an execution-environment
permission issue, not an application failure.

## Fixture-rendered evidence

`python -m marketintel.btc_reports --fixture-preview` uses an isolated temporary database, no
network and no Telegram. The first slot reports:

```text
4-24h=UNAVAILABLE unavailable · 0/50 complete four-hour candles · missing hourly history;
1-4h=UNAVAILABLE unavailable · 0/50 closed hourly candles · missing history;
quality=INCOMPLETE; 4h ATR(14)=unavailable.
```

After a fixture backfill received two minutes later, the original is unchanged and the following
slot reports:

```text
4-24h=NEUTRAL; 1-4h=NEUTRAL; quality=INCOMPLETE;
4h ATR(14)=16.00; 240 closed 1h candles; 59 complete 4h candles.
```

Quality remains incomplete in the second excerpt because that fixture deliberately has no
executed-trade or validated-book event. It demonstrates higher-horizon recovery, not complete core
quality. A separate test supplies those required facts and verifies `FRESH`.

## Windows operation and unverified gates

Run the market worker and report worker against the same protected `.env` and `DATABASE_PATH`:

```powershell
$env:LIVE_INGESTION_ENABLED = "true"
.\.venv\Scripts\python.exe -m marketintel.worker

# Separate PowerShell window
$env:BTC_FIVE_MINUTE_REPORTS_ENABLED = "true"
$env:TELEGRAM_REPORTS_ENABLED = "false"
.\.venv\Scripts\python.exe -m marketintel.btc_reports
```

Still unverified here: the destination Windows Task Scheduler setup, a real Delta completed-hour
publication delay/restart soak, live 12-day data completeness, optional-provider credentials and
entitlements, and real Telegram delivery. Automated tests use fake/recorded transports only.
Trading, paid AI and real notifications remain outside this correction.
