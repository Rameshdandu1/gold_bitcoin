# Local operator HTTP API

The service is read-only and contains no order, account, leverage, or execution route. Bind it to
`127.0.0.1`. HTTP Basic authentication protects the dashboard, API, Swagger UI and OpenAPI. Only
`GET /healthz` is intentionally unauthenticated and returns non-sensitive process liveness. If
operator credentials are absent, protected routes return 503 rather than opening access. Use Basic
authentication only over a trusted loopback connection, VPN, or an HTTPS reverse proxy.

| Route | Response / purpose |
|---|---|
| `GET /healthz` | minimal unauthenticated process liveness |
| `GET /readyz` | authenticated configuration, migration, heartbeat, source, queue and budget gates; makes no provider call |
| `GET /api/health` | UTC response time, flags, source transitions/heartbeats, queue and spend state |
| `GET /api/engines` | six engine descriptors and last durable state |
| `GET /api/market/overview` | bounded local last-trade prices, discovery, book, reconciliation, recorded FAST features, six engines, source diagnostics, configuration booleans and budget/queue summary; no external calls |
| `GET /api/candidates?asset=GOLD&horizon_minutes=60&limit=50&offset=0` | optional asset (GOLD/BTC) and horizon (30/60/240) filters applied before pagination; active revisions and historical review metadata |
| `GET /api/candidates/{id}/lifecycle?limit=100&offset=0` | append-only state events |
| `GET /api/candidates/{id}/revisions?limit=100&offset=0` | immutable revisions |
| `GET /api/candidates/{id}/assessments` | legacy Phase 2 records, never an authorization source |
| `GET /api/snapshots/{snapshot_id}` | exact quantitative feature snapshot or `null` |
| `GET /api/budget` | current UTC-day provider reservations and reported costs |
| `GET /api/queue` | review-job and alert-outbox counts plus stale lease counts |
| `GET /api/research/summary` | isolated experiment/paper counts and explicit evidence classification; no external call |
| `GET /api/research/experiments?limit=50&offset=0` | bounded experiment identities, canonical hashes, data mode and source coverage |
| `GET /api/research/experiments/{id}` | partition-projected counts, `NO_HOLDOUT`/`HOLDOUT_PROTECTED`/`HOLDOUT_OPENED`, authoritative manifest/configuration, engine matrix and reports |
| `GET /api/research/experiments/{id}/engines` | six-engine evaluation/candidate counts for the selected experiment |
| `GET /api/research/experiments/{id}/opportunities?limit=50&offset=0` | bounded four-arm records; protected/crossing outcomes are withheld until recorded final access |
| `GET /api/research/paper/transitions?experiment_id={id}&limit=100&offset=0` | experiment/partition-scoped append-only paper transitions; protected rows remain hidden until durable final access; no raw provider payloads |
| `GET /docs`, `/openapi.json` | authenticated FastAPI schema and documentation |

Candidate responses keep `current_lifecycle_*` separate from historical consensus. Provider cards
use each attempt's `provider`, `status`, requested/returned model and completion time; consensus
presence is not evidence both providers are currently available. Prices are quote-price units for
the verified Delta instrument. Gold qualification remains tokenized XAUT/PAXG, not spot gold.

Allowed CORS origins are an exact operator list. No wildcard origin or client-supplied identity
header is trusted. Provider keys, Slack tokens, Telegram bot tokens and budget pricing are never
returned.

## External integrations

Delta public REST/WS, OpenAI Responses structured parsing, Anthropic Messages structured parsing,
CoinGlass V4, Slack Web API and Telegram Bot API are behind environment configuration. AI,
CoinGlass, live ingestion, Slack candidate delivery and Telegram BTC-report delivery are disabled
by default. Configuring credentials does not authorize tests to make paid calls or send messages.
Current model/account entitlement and actual Slack or Telegram delivery require separate bounded,
operator-approved smoke tests.

The research summary uses the same operator authentication as every non-liveness route. Ordinary
detail, opportunity, count and report inputs share the frozen holdout projection. The deliberate
`final-holdout` CLI action records the experiment/config identity before protected results become
readable, and later reads display `HOLDOUT_OPENED`. Action
counters carry an explicit experiment scope; an unmeasured counter is `null`, never a fabricated
zero. Dataset mode, hashes and counts come from the selected immutable experiment. Licensed raw
records and raw provider payloads are not returned.
`NOT_STARTED`, `EXPLORATORY` and insufficient-evidence labels are evidence states, not zero return
or a failed-strategy result. It returns counts and classifications, not secrets or dataset rows.
## BTC five-minute report reads

All routes below use the existing single-operator authentication middleware:

- `GET /api/reports/btc/latest` returns the latest immutable report or `404`.
- `GET /api/reports/btc/history?limit=100&offset=0` returns bounded newest-first history.
- `GET /api/reports/btc/{report_id}/delivery` returns destination-safe delivery state. `parts`
  contains only the active representation with contiguous `part_index` values and matching
  `total_parts`; dormant or rejected representations remain under `audit_alternatives`. It never
  returns a bot token or message content.
- `GET /api/reports/btc/status?limit=100` returns generated/degraded/missed slot counts, delivery
  counts, queue depth, latest generation lag and acknowledged latency when available.

Reports are observations, not candidates, trade confirmations or orders.

## BTC ten-minute report reads

The additive authenticated routes preserve all five-minute defaults:

- `GET /api/reports/btc/10m/latest` returns the latest immutable derived report or `404`.
- `GET /api/reports/btc/10m/history?limit=100&offset=0` returns bounded newest-first history.
- `GET /api/reports/btc/10m/status?limit=100` returns separate slot/delivery counts, upstream
  baseline/intermediate gaps, the last expected slot/current original, narration provenance and
  generation lag.
- `GET /api/reports/btc/10m/{report_id}/delivery` returns durable delivery and part metadata without
  exposing the persisted message text.
- `GET /api/reports/btc/10m/alerts` reads the independent opt-in preference.
- `PUT /api/reports/btc/10m/alerts` accepts `{"enabled": true|false}` and never changes the
  five-minute preference.

Model text, when present, is an untrusted validated explanation over stored event IDs. Deterministic
biases, events, prices and levels remain server-rendered facts. No endpoint enables external flags,
makes a provider call or exposes a key.
