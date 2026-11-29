# BTC phone-readable Telegram verification

Date: 2026-11-29  
Branch: `feature/btc-telegram-readable-report`  
Starting revision: `021ba5eb7f4934fe8bd993822724807199960024`

## Implemented contract

- Preserved the immutable `btc-5m-v2` report, seven-section plain-text API/history payload and all
  existing factual calculations.
- Added a typed native rich projection using the current report and preceding scheduled report.
  It distinguishes prior/current 4–24h, 1–4h and 5m views and does not parse `rendered_text`.
- Added native headings, tables, ordered interpretation, monitoring-level origins, source coverage,
  feed ages, explicit units, signed changes and six-decimal-place funding percentages.
- Added public-HTTPS validation and HTML-safe story rendering. Unknown, stale and failed inputs are
  explicit; zero remains a factual zero.
- Added migration `0010_btc_readable_telegram_delivery`. Exact payload type, version and content are
  stored before dispatch. Legacy rows default to `PLAIN_TEXT_V1`.
- Added deterministic HTML compatibility parts bounded by Telegram's post-parse length. Fallback is
  permitted only after definitive rich rejection or explicit `HTML_COMPATIBILITY`. Ambiguous
  timeout remains quarantined and is not retried through another representation.
- Classified transport errors by dispatch certainty: connect/pool failures may retry, while
  read/write/protocol ambiguity and malformed success responses remain `RECEIPT_UNKNOWN`.
- Kept active delivery progress (`total_parts`, contiguous `part_index`) separate from immutable
  dormant or rejected representation rows exposed as `audit_alternatives`.
- Preserved ordered leasing, stop/start fencing, receipts, bounded retry, provider `retry_after`,
  restart behavior and dashboard/API delivery metadata.

## Offline evidence

Focused red/green regressions cover healthy and degraded reports, missing and exact opposite
horizon rows, positive/negative/zero flow, small positive/negative funding, a missing funding
interval, special characters, public/private links, long multipart output, valid HTML, exact rich
retry bytes, a true pre-0010 queued-text migration, definitive/unrelated rejection, dispatch-phase
network failures, restart/Stop fallback behavior and ambiguous timeout. All transports are fake or
recorded.

The deterministic Windows preview command is:

```powershell
.\.venv\Scripts\python.exe -m marketintel.btc_reports --fixture-preview --telegram-preview
```

It creates a temporary SQLite database, renders one degraded and one core-data-healthy synthetic
fixture, prints exact rich JSON and every HTML compatibility part, and performs no network request.

## Verification results

All commands ran from the isolated feature worktree with `PYTHONPATH` resolving to that worktree's
`src` directory. The existing application processes, local `.env`, credentials and market database
were not changed or restarted.

| Check | Result |
|---|---|
| Focused renderer, transport, report and data-quality suites | 47 passed in 20.27s on the final tree |
| Complete Python suite | 335 passed in 551.67s; one pre-existing Starlette/httpx deprecation warning |
| `python -m ruff check .` | Passed |
| `python -m ruff format --check .` | Passed; 119 files formatted |
| `python -m compileall -q src tests` | Passed |
| `git diff --check` | Passed |
| `npm ci` | 72 packages installed from lockfile; audit reported zero vulnerabilities |
| `npm run typecheck` | Passed |
| `npm run build` | Passed; Vite 6.4.6, 33 modules transformed |
| `--fixture-preview --telegram-preview` | Passed; printed degraded and core-data-healthy rich JSON and HTML parts; also covered by subprocess regression |

The focused suite includes both positive and negative transport behavior. A definitive rich-method
rejection activates the pre-persisted fallback, while unrelated HTTP 400/404 responses do not.
Post-dispatch ambiguity retains `RECEIPT_UNKNOWN`; proven pre-dispatch connection failure retries;
and a restart uses the exact persisted primary or activated fallback payload.

Files changed for the implementation are the renderer and report/transport/store/config/API code,
additive environment example, report regressions, and README/DESIGN/implementation-plan/report
runbook/verification documentation. The frontend source was not changed; its typecheck and build
were rerun to detect integration regressions.

## External limitations

- No Bot API request or real notification was sent.
- Native rich capability for the configured destination is not verified.
- No iPhone or other physical-device rendering check was performed.
- Synthetic fixtures establish software behavior only; they do not establish live-data quality,
  delivery latency, trading accuracy, probability or profitability.
